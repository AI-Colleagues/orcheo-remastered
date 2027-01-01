"""Celery transport and Beat adapters. Importing never connects to services."""

from __future__ import annotations

import logging
import os
import re
import ssl
import time
from copy import copy
from hashlib import sha256
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit

from celery import Celery
from celery.beat import Scheduler

from .background import (
    RESCAN_SECONDS, WORKSPACE_ID, Publications, ScheduleSignal, next_schedule, task_ids,
)
from .broker import BrokerSettings

TASK = "orcheo.run.dispatch"
RECOVER_TASK = "orcheo.worker.recover"
RECOVERY_RETRY_SECONDS = 30
MAINTENANCE_TASK = "orcheo.maintenance.expire"
MAINTENANCE_SECONDS = 3600
OAUTH_REFRESH_TASK = "orcheo.remote.refresh"
OAUTH_REFRESH_SECONDS = 15
MAIL_POLL_TASK = "orcheo.mail.poll"
MAIL_POLL_SCAN_SECONDS = 60
QUEUE = "orcheo.runs"
SHARED_QUEUE = "orcheo.shared"
log = logging.getLogger(__name__)


def shared_workspaces():
    return os.environ.get("ORCHEO_SHARED_WORKSPACES") == "1"


def delivery_queue(workspace):
    queue = workspace_queue(workspace)
    return SHARED_QUEUE if shared_workspaces() else queue


def workspace_queue(workspace):
    """Use a bounded, deterministic queue name for each workspace."""
    if not isinstance(workspace, str) or not WORKSPACE_ID.fullmatch(workspace):
        raise ValueError("Invalid workspace ID")
    return f"{QUEUE}.{sha256(workspace.encode('utf-8')).hexdigest()}"


def route_task(name, args, kwargs, options, **_):
    if name == TASK:
        workspace, _ = task_ids(*args, **kwargs)
        return {"queue": delivery_queue(workspace)}
    if name in (MAINTENANCE_TASK, RECOVER_TASK, OAUTH_REFRESH_TASK, MAIL_POLL_TASK):
        workspace, = args
        return {"queue": delivery_queue(workspace)}
    return None


class BrokerLogFormatter(logging.Formatter):
    """Keep broker credentials and exception details out of service logs."""

    def __init__(self, settings):
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")
        parsed = urlsplit(settings.url)
        self.credentials = tuple(
            unquote(value) for value in (parsed.password, parsed.username) if value
        )

    def format(self, record):
        record = copy(record)
        message = record.getMessage()
        message = re.sub(r"rediss?://[^/\s]+", "redis://[redacted]", message)
        for value in self.credentials:
            message = message.replace(value, "[redacted]")
        record.msg, record.args = message, ()
        record.exc_info = record.exc_text = record.stack_info = None
        return super().format(record)


def configure_service_logging():
    """Use a credential-safe formatter when Celery initializes logging."""
    from celery.signals import setup_logging

    formatter = BrokerLogFormatter(BrokerSettings.from_env())

    def configure(**_):
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        root = logging.getLogger()
        root.handlers[:] = [handler]
        root.setLevel(logging.WARNING)

    setup_logging.connect(configure, weak=False)


def create_app(settings=None, *, run_handler=None, maintenance_handler=None,
               schedule_handler=None, next_due=None, maintenance_interval=None,
               recovery_handler=None, oauth_refresh_handler=None, oauth_refresh_interval=None,
               mail_poll_handler=None, mail_poll_interval=None):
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
        beat_scheduler=("orcheo.shared_beat:SharedBeat" if shared_workspaces()
                        else "orcheo.celery_app:OrcheoBeat"),
        enable_utc=True,
        timezone="UTC",
    )

    if schedule_handler is not None:
        app.orcheo_schedule_handler = schedule_handler
    if next_due is not None:
        app.orcheo_next_due = next_due
    app.orcheo_maintenance_interval = maintenance_interval
    app.orcheo_oauth_refresh_interval = oauth_refresh_interval
    app.orcheo_mail_poll_interval = mail_poll_interval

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

    @app.task(name=MAINTENANCE_TASK, ignore_result=True, shared=False, lazy=False)
    def expire(workspace):
        if not isinstance(workspace, str) or not WORKSPACE_ID.fullmatch(workspace):
            raise ValueError("Invalid workspace ID")
        if maintenance_handler is None:
            raise RuntimeError("Maintenance is not enabled")
        try:
            maintenance_handler(workspace)
        except Exception:
            raise RuntimeError("Maintenance failed") from None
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

    @app.task(name=OAUTH_REFRESH_TASK, ignore_result=True, shared=False, lazy=False)
    def refresh_oauth(workspace):
        workspace_queue(workspace)
        if oauth_refresh_handler is None:
            raise RuntimeError("OAuth refresh is not enabled")
        try:
            oauth_refresh_handler(workspace)
        except Exception:
            raise RuntimeError("OAuth refresh failed") from None
        return None

    @app.task(name=MAIL_POLL_TASK, ignore_result=True, shared=False, lazy=False)
    def poll_mail(workspace):
        workspace_queue(workspace)
        if mail_poll_handler is None:
            raise RuntimeError("Mail polling is not enabled")
        try:
            mail_poll_handler(workspace)
        except Exception:
            raise RuntimeError("Mail polling failed") from None
        return None

    return app


def send_run(app, workspace, run_id):
    """Send only validated IDs. Broker I/O must happen outside storage locks."""
    workspace, run_id = task_ids(workspace, run_id)
    app.send_task(TASK, args=[workspace, run_id], queue=delivery_queue(workspace), retry=False)


def send_maintenance(app, workspace):
    """Queue an idempotent maintenance pass without carrying data."""
    if not isinstance(workspace, str) or not WORKSPACE_ID.fullmatch(workspace):
        raise ValueError("Invalid workspace ID")
    app.send_task(MAINTENANCE_TASK, args=[workspace], queue=delivery_queue(workspace), retry=False)


def send_oauth_refresh(app, workspace):
    """Queue a scan using only the workspace ID."""
    app.send_task(OAUTH_REFRESH_TASK, args=[workspace], queue=delivery_queue(workspace),
                  expires=OAUTH_REFRESH_SECONDS, retry=False)


def send_mail_poll(app, workspace):
    """Queue an idempotent scan using only the workspace ID."""
    app.send_task(MAIL_POLL_TASK, args=[workspace], queue=delivery_queue(workspace),
                  expires=MAIL_POLL_SCAN_SECONDS, retry=False)


def send_recovery(app, workspace, *, countdown=0):
    """Schedule an idempotent recovery check on the owner's solo queue."""
    app.send_task(RECOVER_TASK, args=[workspace], queue=delivery_queue(workspace),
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
        self.reconcile_at = 0
        self.maintenance_at = 0
        self.oauth_refresh_at = 0
        self.mail_poll_at = 0

    def tick(self, *args, **kwargs):
        try:
            # LISTEN first. Every iteration scans after listening, including
            # after reconnect, so a change before LISTEN cannot be missed.
            reconnecting = self.signal.conn is None
            self.signal.listen()
            if reconnecting:
                self.reconcile_at = 0
            now = datetime.now(timezone.utc)
            handler = getattr(self.app, "orcheo_schedule_handler", None)
            due_provider = getattr(self.app, "orcheo_next_due", next_schedule)
            due = due_provider(self.storage)
            if handler is not None and due is not None and due <= now:
                handler(self.storage, now)
                due = due_provider(self.storage)
            monotonic = time.monotonic()
            if monotonic >= self.reconcile_at:
                # Backfill work from older builds or a missed notification in
                # bounded batches. Continue immediately if the batch was full.
                count = self.publications.reconcile()
                self.reconcile_at = monotonic + (0 if count >= 100 else RESCAN_SECONDS)
            publication = self.publications.next_due()
            if publication is not None and publication <= now:
                for _ in range(100):
                    if not self.publications.publish_one(
                        lambda workspace, run_id: send_run(self.app, workspace, run_id)
                    ):
                        break
                publication = self.publications.next_due()
            interval = getattr(self.app, "orcheo_maintenance_interval", None)
            if interval and monotonic >= self.maintenance_at:
                try:
                    send_maintenance(self.app, self.storage.workspace)
                except Exception:
                    # A broker outage must not force a database reconnect on
                    # every retry or expose the broker's error message.
                    log.warning("Orcheo maintenance publication unavailable")
                    self.maintenance_at = monotonic + min(60, interval)
                else:
                    self.maintenance_at = monotonic + interval
            refresh_interval = getattr(self.app, "orcheo_oauth_refresh_interval", None)
            if refresh_interval and monotonic >= self.oauth_refresh_at:
                try:
                    send_oauth_refresh(self.app, self.storage.workspace)
                except Exception:
                    log.warning("Orcheo OAuth refresh publication unavailable")
                self.oauth_refresh_at = monotonic + refresh_interval
            mail_interval = getattr(self.app, "orcheo_mail_poll_interval", None)
            if mail_interval and monotonic >= self.mail_poll_at:
                try:
                    send_mail_poll(self.app, self.storage.workspace)
                except Exception:
                    log.warning("Orcheo mail polling publication unavailable")
                self.mail_poll_at = monotonic + mail_interval
            deadlines = [now + timedelta(seconds=max(0, self.reconcile_at - monotonic))]
            if interval:
                deadlines.append(now + timedelta(seconds=max(0, self.maintenance_at - monotonic)))
            if refresh_interval:
                deadlines.append(now + timedelta(seconds=max(0, self.oauth_refresh_at - monotonic)))
            if mail_interval:
                deadlines.append(now + timedelta(seconds=max(0, self.mail_poll_at - monotonic)))
            if handler is not None and due is not None:
                # A busy leader or unverified history must not cause a hot loop.
                deadlines.append(due if due > now else now + timedelta(seconds=2))
            if publication is not None:
                deadlines.append(publication if publication > now else now + timedelta(seconds=2))
            self.signal.wait(min(deadlines))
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
