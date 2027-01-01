"""Connect Celery to the workspace's fenced workflow operations."""

from functools import lru_cache
import logging

from .background import next_schedule
from .celery_app import (
    MAINTENANCE_SECONDS, OAUTH_REFRESH_SECONDS, MAIL_POLL_SCAN_SECONDS, configure_service_logging, create_app,
    send_recovery, workspace_queue, SHARED_QUEUE,
)
from .core import Diagnostic
from .reminders import next_reminder_due
from .triggers import ScheduleOwner

log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def configured_service():
    # Import lazily so loading the Celery app never reads workspace secrets.
    from .cli import local_service

    return local_service()


@lru_cache(maxsize=128)
def configured_workspace(workspace):
    from .workspaces import service_for

    return service_for(workspace)


def workflow_next_due(storage):
    """Wake for either a workflow occurrence or a private reminder."""
    deadlines = (next_schedule(storage), next_reminder_due(storage))
    return min((due for due in deadlines if due is not None), default=None)


def workflow_schedule_handler(storage, now):
    """Fire workflow schedules and private reminders under the workspace lock."""
    service = (configured_workspace(storage.workspace) if configured_service().shared_workspaces
               else configured_service())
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
    if service.shared_workspaces:
        celery = shared_worker_app(service, synthetic=synthetic)
        configure_service_logging()
        celery.worker_main([
            "--quiet", "worker", "--pool=solo", "--concurrency=1", "--loglevel=WARNING",
            "--queues=" + SHARED_QUEUE,
            "--without-gossip", "--without-mingle", "--without-heartbeat",
        ])
        return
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


def shared_worker_app(base, *, synthetic=False):
    """Own the execution slot for the workspace of each delivered task."""
    from functools import lru_cache
    from .workspaces import exists, service_for, valid_id
    from .worker import Worker, cgroup_clear, current_cgroup
    from .core import conflict

    if not (synthetic or base.development):
        group = current_cgroup()
        if group is None or not cgroup_clear(group, allow_self=True):
            raise conflict("WORKER_CLEANUP_UNCONFIRMED")

    @lru_cache(maxsize=128)
    def service(workspace):
        if not valid_id(workspace):
            raise ValueError("Invalid workspace")
        selected = service_for(workspace, development=base.development)
        if not exists(selected.storage):
            raise ValueError("Unknown workspace")
        return selected

    def perform(workspace, operation, run_id=None):
        selected = service(workspace)
        worker = Worker(selected, synthetic=synthetic)
        try:
            with worker.ownership():
                if operation == "run":
                    if worker.recovered:
                        worker.run_once(run_id)
                elif operation == "maintenance":
                    selected.expire_payloads(session=worker.session)
                elif operation == "oauth":
                    selected.remotes.refresh_background()
                elif operation == "mail":
                    selected.mail_arrivals.poll()
                elif operation == "recover":
                    # Taking ownership already recovered what it could. Beat
                    # asks again while a run stays interrupted, so reporting
                    # failure here would queue a second, endless retry.
                    return True
        except Diagnostic as exc:
            if exc.data["code"] == "HISTORY_STATE_UNREADABLE":
                log.warning("Orcheo can't read the history state of workspace %s", workspace)
            if exc.data["code"] in (
                "WORKER_SLOT_HELD", "WORKER_SESSION_HELD", "HISTORY_UNVERIFIED",
                "HISTORY_STATE_UNREADABLE", "WORKER_CLEANUP_UNCONFIRMED", "WORKSPACE_PAUSED",
            ):
                # Isolate an unavailable or paused workspace. Its publication
                # remains eligible for retry while other workspaces continue.
                return True
            if operation in ("oauth", "mail", "maintenance"):
                log.warning("Workspace background operation failed (%s)", operation)
                return False
            raise SystemExit(1) from None
        except Exception:
            if operation in ("oauth", "mail", "maintenance"):
                log.warning("Workspace background operation failed (%s)", operation)
                return False
            raise SystemExit(1) from None
        return True

    return create_app(
        run_handler=lambda workspace, run_id: perform(workspace, "run", run_id),
        maintenance_handler=lambda workspace: perform(workspace, "maintenance"),
        recovery_handler=lambda workspace: perform(workspace, "recover"),
        oauth_refresh_handler=lambda workspace: perform(workspace, "oauth"),
        mail_poll_handler=lambda workspace: perform(workspace, "mail"),
    )
