"""Connect Celery to the workspace's fenced workflow operations."""

from functools import lru_cache

from .background import next_schedule
from .celery_app import create_app, send_recovery, workspace_queue
from .core import Diagnostic
from .reminders import next_reminder_due
from .triggers import Scheduler


@lru_cache(maxsize=1)
def configured_service():
    # Import lazily so loading the Celery app never reads workspace secrets.
    from .cli import local_service

    return local_service()


def workflow_next_due(storage):
    """Wake for either a workflow occurrence or a private reminder."""
    deadlines = (next_schedule(storage), next_reminder_due(storage))
    return min((due for due in deadlines if due is not None), default=None)


def workflow_schedule_handler(storage, now):
    """Use the same lock and firing keys as the former API scheduler."""
    service = configured_service()
    if service.workspace != storage.workspace:
        raise ValueError("Workspace mismatch")
    scheduler = Scheduler(service, clock=lambda: now)
    try:
        return scheduler.tick()
    finally:
        scheduler.close()


def workflow_cleanup_handler(storage):
    """Prune expired history using the workspace's ordinary history fence."""
    service = configured_service()
    if service.workspace != storage.workspace:
        raise ValueError("Workspace mismatch")
    service.expire_payloads()


# Beat imports this application. Execution is enabled only by the supervised
# worker command, which supplies a handler while holding the workspace slot.
app = create_app(
    schedule_handler=workflow_schedule_handler, next_due=workflow_next_due,
    cleanup_handler=workflow_cleanup_handler,
)


def serve_worker(service, *, synthetic=False, once=False):
    from .worker import Worker

    worker = Worker(service, synthetic=synthetic)
    if once:
        # A bounded operator probe used by the execution-slot recovery drill.
        return worker.serve(once=True)

    def handle(workspace, run_id):
        if workspace != service.workspace:
            raise ValueError("Workspace mismatch")
        try:
            if worker.prepare():
                worker.run_once(run_id)
        except Diagnostic as exc:
            if exc.data["code"] == "WORKSPACE_PAUSED":
                return
            # A lost session cannot be replaced in this process. Let the
            # supervisor clean up the entire execution group before restart.
            raise SystemExit(1) from None
        except Exception:
            # Do not let Celery log connection errors or continue after a
            # failed fenced transaction.
            raise SystemExit(1) from None

    def recover(workspace):
        if workspace != service.workspace:
            raise ValueError("Workspace mismatch")
        return worker.prepare()

    celery = create_app(run_handler=handle, recovery_handler=recover)
    # A solo consumer keeps the slot, DB session and all tool descendants in
    # the systemd execution group. No independent Celery child can outlive it.
    with worker.ownership():
        if not worker.recovered:
            # A paused startup has no run delivery to wake it on resume.
            # Publish one control task, which retries at a bounded interval.
            try:
                send_recovery(celery, service.workspace)
            except Exception:
                raise SystemExit(1) from None
        celery.worker_main([
            "worker", "--pool=solo", "--concurrency=1", "--loglevel=WARNING",
            "--queues=" + workspace_queue(service.workspace),
            "--without-gossip", "--without-mingle", "--without-heartbeat",
        ])


def serve_beat():
    app.start(["beat", "--loglevel=WARNING", "--pidfile="])
