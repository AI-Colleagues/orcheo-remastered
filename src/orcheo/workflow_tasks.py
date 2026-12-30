"""Connect Celery to the workspace's fenced workflow operations."""

from functools import lru_cache

from .background import next_schedule
from .celery_app import (
    MAINTENANCE_SECONDS, OAUTH_REFRESH_SECONDS, MAIL_POLL_SCAN_SECONDS, configure_service_logging, create_app,
    send_recovery, workspace_queue,
)
from .core import Diagnostic
from .reminders import next_reminder_due
from .triggers import ScheduleOwner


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
    """Fire workflow schedules and private reminders under the workspace lock."""
    service = configured_service()
    if service.workspace != storage.workspace:
        raise ValueError("Workspace mismatch")
    scheduler = ScheduleOwner(service, clock=lambda: now)
    try:
        return scheduler.tick()
    finally:
        scheduler.close()


# Beat imports this application. Execution is enabled only by the supervised
# worker command, which supplies a handler while holding the workspace slot.
app = create_app(
    schedule_handler=workflow_schedule_handler, next_due=workflow_next_due,
    maintenance_interval=MAINTENANCE_SECONDS,
    oauth_refresh_interval=OAUTH_REFRESH_SECONDS, mail_poll_interval=MAIL_POLL_SCAN_SECONDS,
)


def worker_app(service, worker):
    """Create handlers bound to the worker holding the execution slot."""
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

    def maintain(workspace):
        if workspace != service.workspace:
            raise ValueError("Workspace mismatch")
        try:
            # Retention is safe while execution is paused. Use the owned
            # session so a lost database connection stops this worker.
            service.expire_payloads(session=worker.session)
        except Exception:
            raise SystemExit(1) from None

    def recover(workspace):
        if workspace != service.workspace:
            raise ValueError("Workspace mismatch")
        return worker.prepare()

    def refresh_oauth(workspace):
        if workspace != service.workspace:
            raise ValueError("Workspace mismatch")
        service.remotes.refresh_background()

    def poll_mail(workspace):
        if workspace != service.workspace:
            raise ValueError("Workspace mismatch")
        service.mail_arrivals.poll()

    return create_app(run_handler=handle, maintenance_handler=maintain, recovery_handler=recover,
                      oauth_refresh_handler=refresh_oauth, mail_poll_handler=poll_mail)


def serve_worker(service, *, synthetic=False, once=False):
    from .worker import Worker

    worker = Worker(service, synthetic=synthetic)
    if once:
        # A bounded operator probe used by the execution-slot recovery drill.
        return worker.probe()
    celery = worker_app(service, worker)
    configure_service_logging()
    # A solo consumer keeps the slot, DB session and all tool descendants in
    # the systemd execution group. No independent Celery child can outlive it.
    with worker.ownership():
        if not worker.recovered:
            # A paused startup has no run delivery to wake it on resume.
            try:
                send_recovery(celery, service.workspace)
            except Exception:
                raise SystemExit(1) from None
        celery.worker_main([
            "--quiet", "worker", "--pool=solo", "--concurrency=1", "--loglevel=WARNING",
            "--queues=" + workspace_queue(service.workspace),
            "--without-gossip", "--without-mingle", "--without-heartbeat",
        ])


def serve_beat():
    configure_service_logging()
    app.start(["--quiet", "beat", "--loglevel=WARNING", "--pidfile="])
