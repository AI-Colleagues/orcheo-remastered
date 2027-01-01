"""Publish work for all workspaces in a shared deployment."""

import logging
import os
import time
from datetime import datetime, timezone

from celery.beat import Scheduler

from .background import Publications, RESCAN_SECONDS
from .celery_app import (
    MAIL_POLL_SCAN_SECONDS, MAINTENANCE_SECONDS, OAUTH_REFRESH_SECONDS,
    send_mail_poll, send_maintenance, send_oauth_refresh, send_recovery, send_run,
)
from .storage import Storage

log = logging.getLogger(__name__)


class SharedBeat(Scheduler):
    """Scan global hints, then use each workspace's existing history fence.

    The bounded rescan also discovers newly created workspaces. SQL hints
    never authorize execution; the workspace operations recheck their state.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.storage = Storage(os.environ["ORCHEO_DSN"], "default", os.environ["ORCHEO_STATE_DIR"])
        self.reconcile_at = self.maintenance_at = self.oauth_at = self.mail_at = 0

    def tick(self, *args, **kwargs):
        try:
            now = datetime.now(timezone.utc)
            clock = time.monotonic()
            with self.storage.connect() as conn:
                workspaces = [r["workspace_id"] for r in conn.execute(
                    "SELECT workspace_id FROM workspaces"
                )]
                due = {r["workspace_id"] for r in conn.execute(
                    """SELECT workspace_id FROM triggers
                       WHERE record->>'kind'='schedule' AND record->>'state'='active'
                         AND (record->'schedule'->>'next')::timestamptz <= %s
                       UNION SELECT workspace_id FROM reminders
                         WHERE state='active' AND next_due <= %s""", (now, now)
                )}
                publications = {r["workspace_id"] for r in conn.execute(
                    """SELECT DISTINCT workspace_id FROM run_publications
                       WHERE next_attempt <= %s AND (lease_until IS NULL OR lease_until <= %s)""",
                    (now, now),
                )}
                if clock >= self.reconcile_at:
                    missing = {r["workspace_id"] for r in conn.execute(
                        """SELECT DISTINCT r.workspace_id FROM runs r LEFT JOIN run_publications p
                           ON p.workspace_id=r.workspace_id AND p.run_id=r.id
                           WHERE r.record->>'state'='queued' AND p.run_id IS NULL"""
                    )}
                    interrupted = {r["workspace_id"] for r in conn.execute(
                        "SELECT DISTINCT workspace_id FROM runs WHERE record->>'state'='running'"
                    )}
                else:
                    missing = set()
                    interrupted = set()
            handler = getattr(self.app, "orcheo_schedule_handler", None)
            for workspace in due | publications | missing:
                storage = Storage(self.storage.dsn, workspace, self.storage.directory)
                try:
                    if workspace in due and handler:
                        handler(storage, now)
                    pending = Publications(storage)
                    if workspace in missing:
                        pending.reconcile()
                    if workspace in publications and (next_due := pending.next_due()) and next_due <= now:
                        for _ in range(100):
                            if not pending.publish_one(lambda w, r: send_run(self.app, w, r)):
                                break
                except Exception:
                    log.warning("Orcheo workspace background scan unavailable")
            if clock >= self.reconcile_at:
                for workspace in interrupted:
                    self.publish(send_recovery, workspace)
                self.reconcile_at = clock + RESCAN_SECONDS
            for attr, interval, send in (
                ("maintenance_at", MAINTENANCE_SECONDS, send_maintenance),
                ("oauth_at", OAUTH_REFRESH_SECONDS, send_oauth_refresh),
                ("mail_at", MAIL_POLL_SCAN_SECONDS, send_mail_poll),
            ):
                if clock >= getattr(self, attr):
                    for workspace in workspaces:
                        self.publish(send, workspace)
                    setattr(self, attr, clock + interval)
        except Exception:
            log.warning("Orcheo shared background scan unavailable")
        return 2

    def publish(self, send, workspace):
        try:
            send(self.app, workspace)
        except Exception:
            log.warning("Orcheo background publication unavailable")
