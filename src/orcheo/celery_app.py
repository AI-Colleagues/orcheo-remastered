"""Celery transport and Beat adapters. Importing never connects to services."""

from __future__ import annotations

import logging
import os
import ssl
import time
from hashlib import sha256
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

from celery import Celery
from celery.beat import Scheduler

from .background import Publications, ScheduleSignal, WORKSPACE_ID, next_schedule, task_ids

TASK = "orcheo.run.dispatch"
RECOVER_TASK = "orcheo.worker.recover"
QUEUE = "orcheo.runs"
RECOVERY_RETRY_SECONDS = 30
RETENTION_SECONDS = 3600
RETENTION_RETRY_SECONDS = 30
log = logging.getLogger(__name__)


def workspace_queue(workspace):
    """Use a bounded, deterministic queue name for each workspace."""
    if not isinstance(workspace, str) or not WORKSPACE_ID.fullmatch(workspace):
        raise ValueError("Invalid workspace ID")
    return f"{QUEUE}.{sha256(workspace.encode('utf-8')).hexdigest()}"


def route_task(name, args, kwargs, options, **_):
    if name == TASK:
        workspace, _ = task_ids(*args, **kwargs)
        return {"queue": workspace_queue(workspace)}
    return None


@dataclass(frozen=True)
class BrokerSettings:
    url: str = field(repr=False)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        url = env.get("ORCHEO_BROKER_URL", "redis://127.0.0.1:6379/0")
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme in ("redis", "rediss")
                and parsed.hostname is not None
                and parsed.port != 0
                and not parsed.query and not parsed.fragment
                and (not parsed.path or parsed.path[1:].isdigit())
            )
        except (ValueError, TypeError):
            valid = False
        if not valid:
            # Do not echo a URL that may contain a password.
            raise ValueError("ORCHEO_BROKER_URL must be a Redis or TLS Redis URL")
        return cls(url)


def create_app(settings=None, *, run_handler=None, schedule_handler=None, next_due=None,
               cleanup_handler=None, recovery_handler=None):
    """Build the transport. A handler must own supervision and atomic ID claims.

    The default handler fails closed. It never invokes a workflow. Duplicate
    deliveries must be harmless in any installed handler.
    """
    settings = settings or BrokerSettings.from_env()
    app = Celery("orcheo", broker=settings.url)
    tls = urlsplit(settings.url).scheme == "rediss"
    app.conf.update(
        broker_use_ssl={"ssl_cert_reqs": ssl.CERT_REQUIRED} if tls else False,
        broker_connection_timeout=5,
        broker_connection_retry_on_startup=True,
        broker_pool_limit=2,
        broker_transport_options={
            "socket_connect_timeout": 5,
            "socket_timeout": 5,
            "visibility_timeout": 7200,
        },
        task_routes=(route_task,),
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        task_ignore_result=True,
        task_store_errors_even_if_ignored=False,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        task_acks_on_failure_or_timeout=True,
        task_publish_retry=False,
        worker_prefetch_multiplier=1,
        worker_enable_remote_control=False,
        worker_send_task_events=False,
        task_send_sent_event=False,
        beat_scheduler="orcheo.celery_app:OrcheoBeat",
        enable_utc=True,
        timezone="UTC",
    )

    if schedule_handler is not None:
        app.orcheo_schedule_handler = schedule_handler
    if next_due is not None:
        app.orcheo_next_due = next_due
    if cleanup_handler is not None:
        app.orcheo_cleanup_handler = cleanup_handler

    @app.task(name=TASK, ignore_result=True, shared=False, lazy=False)
    def dispatch(workspace, run_id):
        workspace, run_id = task_ids(workspace, run_id)
        if run_handler is None:
            raise RuntimeError("Run execution is not enabled")
        try:
            run_handler(workspace, run_id)
        except Exception:
            # Celery logs task failures. Keep provider errors and secrets out
            # of its traceback and never return a workflow result to Celery.
            raise RuntimeError("Run dispatch failed") from None
        return None

    @app.task(name=RECOVER_TASK, ignore_result=True, shared=False, lazy=False)
    def recover(workspace):
        # This control task runs in the same solo consumer as dispatch. It
        # cannot overlap a workflow or replace the worker's ownership slot.
        workspace_queue(workspace)
        if recovery_handler is None:
            raise RuntimeError("Worker recovery is not enabled")
        try:
            if not recovery_handler(workspace):
                send_recovery(app, workspace, countdown=RECOVERY_RETRY_SECONDS)
        except Exception:
            # A failed retry publication could strand recovery. Exit so the
            # supervisor starts a new owner and schedules it again.
            raise SystemExit(1) from None
        return None

    return app


def send_run(app, workspace, run_id):
    """Send only validated IDs. Broker I/O must happen outside storage locks."""
    workspace, run_id = task_ids(workspace, run_id)
    app.send_task(TASK, args=[workspace, run_id], queue=workspace_queue(workspace), retry=False)


def send_recovery(app, workspace, *, countdown=0):
    """Schedule an idempotent recovery check on the owner's solo queue."""
    app.send_task(RECOVER_TASK, args=[workspace], queue=workspace_queue(workspace),
                  countdown=countdown, retry=False)


class OrcheoBeat(Scheduler):
    """Wake on PostgreSQL changes, next due time, or a bounded fallback.

    Install app.orcheo_schedule_handler(storage, now) and optionally
    app.orcheo_next_due(storage) when schedule ownership is migrated. The
    handler must acquire the existing scheduler ownership lock and be
    idempotent. Without a handler Beat never fires schedules.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .storage import Storage

        self.storage = Storage(
            os.environ["ORCHEO_DSN"],
            os.environ.get("ORCHEO_WORKSPACE", "default"),
            os.environ["ORCHEO_STATE_DIR"],
        )
        self.signal = ScheduleSignal(self.storage)
        self.publications = Publications(self.storage)
        self.next_cleanup = 0

    def tick(self, *args, **kwargs):
        try:
            # LISTEN first. Every iteration scans after listening, including
            # after reconnect, so a change before LISTEN cannot be missed.
            self.signal.listen()
            now = datetime.now(timezone.utc)
            handler = getattr(self.app, "orcheo_schedule_handler", None)
            due_provider = getattr(self.app, "orcheo_next_due", next_schedule)
            due = due_provider(self.storage)
            if handler is not None and due is not None and due <= now:
                handler(self.storage, now)
                due = due_provider(self.storage)
            self.publications.reconcile()
            for _ in range(100):
                if not self.publications.publish_one(
                    lambda workspace, run_id: send_run(self.app, workspace, run_id)
                ):
                    break
            cleanup = getattr(self.app, "orcheo_cleanup_handler", None)
            if cleanup is not None and time.monotonic() >= self.next_cleanup:
                try:
                    cleanup(self.storage)
                except Exception:
                    # Cleanup is idempotent and fenced by storage transactions.
                    # Retry after an outage without delaying dispatch for an hour.
                    log.warning("Orcheo retention cleanup unavailable")
                    self.next_cleanup = time.monotonic() + RETENTION_RETRY_SECONDS
                else:
                    self.next_cleanup = time.monotonic() + RETENTION_SECONDS
            # Two seconds also bounds the time queued work waits for a retry.
            # Ignore an overdue schedule when no handler owns scheduling.
            wake = due if handler is not None and due is not None and due > now else None
            self.signal.wait(wake, limit=2)
        except Exception:
            # Never log connection errors, which may contain credentials.
            log.warning("Orcheo background scan unavailable")
            self.signal.close()
            time.sleep(2)
        return 0

    def close(self):
        if hasattr(self, "signal"):
            self.signal.close()
        super().close()


app = create_app()
