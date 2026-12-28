"""PostgreSQL publication intents and schedule wakeups under the history fence."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import psycopg

from .core import Diagnostic, new_id

CHANNEL = "orcheo_schedule_changed"
RESCAN_SECONDS = 30
DELIVERY_SECONDS = 60
LEASE_SECONDS = 30
RUN_ID = re.compile(r"run_[0-9a-f]{32}\Z")
WORKSPACE_ID = re.compile(r"[A-Za-z0-9_-]+\Z")

# Both publication and claiming use the same eligibility rule. A schedule
# paused by the evaluation bound may drain its one already accepted firing.
# An explicit pause revokes that exception.
TRIGGER_ELIGIBLE = """(r.record->>'trigger' IS NULL OR EXISTS (
    SELECT 1 FROM triggers t WHERE t.workspace_id=r.workspace_id
      AND t.id=r.record->>'trigger' AND (t.record->>'state'='active'
        OR (t.record->>'state'='paused' AND t.record->>'pausedReason'='INVALID_SCHEDULE'
            AND t.record->>'drainRun'=r.id))))"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_publications (
    workspace_id text NOT NULL, run_id text NOT NULL,
    next_attempt timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_id text, lease_until timestamptz, attempts integer NOT NULL DEFAULT 0,
    PRIMARY KEY(workspace_id, run_id),
    FOREIGN KEY(workspace_id, run_id) REFERENCES runs(workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS run_publications_due
    ON run_publications(workspace_id, next_attempt);
-- NOTIFY is delivered only at commit. A constant payload carries no inputs.
CREATE OR REPLACE FUNCTION orcheo_notify_schedule() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.record->>'kind' = 'schedule' THEN
            PERFORM pg_notify('orcheo_schedule_changed', '');
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        IF OLD.record->>'kind' = 'schedule' THEN
            PERFORM pg_notify('orcheo_schedule_changed', '');
        END IF;
    ELSIF OLD.record->>'state' IS DISTINCT FROM NEW.record->>'state'
      OR ((OLD.record->>'kind' = 'schedule' OR NEW.record->>'kind' = 'schedule')
        AND (OLD.record->'schedule' IS DISTINCT FROM NEW.record->'schedule'
          OR OLD.record->>'kind' IS DISTINCT FROM NEW.record->>'kind')) THEN
        PERFORM pg_notify('orcheo_schedule_changed', '');
    END IF;
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS orcheo_schedule_changed ON triggers;
CREATE TRIGGER orcheo_schedule_changed AFTER INSERT OR UPDATE OR DELETE ON triggers
    FOR EACH ROW EXECUTE FUNCTION orcheo_notify_schedule();
"""


def task_ids(workspace, run_id):
    """Validate the entire broker payload before handing it to a runner."""
    if not isinstance(workspace, str) or not WORKSPACE_ID.fullmatch(workspace):
        raise ValueError("Invalid workspace ID")
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid run ID")
    return workspace, run_id


def enqueue(conn, workspace, run_id):
    """Call in the same fenced transaction that creates the queued run."""
    task_ids(workspace, run_id)
    conn.execute(
        "INSERT INTO run_publications(workspace_id, run_id) VALUES (%s,%s) "
        "ON CONFLICT DO NOTHING", (workspace, run_id),
    )
    conn.execute("SELECT pg_notify(%s, '')", (CHANNEL,))


def retire(conn, workspace, run_id):
    """Remove an intent in the transaction that takes a run out of queued."""
    conn.execute(
        "DELETE FROM run_publications WHERE workspace_id=%s AND run_id=%s",
        (workspace, run_id),
    )


class Publications:
    """At-least-once delivery of IDs. A queued run is republished until claimed.

    The lease is committed before the broker is contacted. A lost broker
    acknowledgment or a publisher crash can cause duplicates. Consumers must
    atomically claim the specific queued run under the existing execution fence.
    """

    def __init__(self, storage):
        self.storage = storage
        self.workspace = storage.workspace

    def next_due(self):
        """Return the next eligible publication time, including outstanding leases."""
        with self.storage.transaction() as (conn, state, _):
            if state["paused"]:
                return None
            return conn.execute(
                """SELECT min(greatest(p.next_attempt, coalesce(p.lease_until, p.next_attempt))) AS due
                   FROM run_publications p JOIN runs r
                     ON r.workspace_id=p.workspace_id AND r.id=p.run_id
                   WHERE p.workspace_id=%s AND r.record->>'state'='queued'
                     AND (r.record->>'trigger' IS NULL OR EXISTS (
                       SELECT 1 FROM triggers t WHERE t.workspace_id=r.workspace_id
                         AND t.id=r.record->>'trigger' AND t.record->>'state'='active'))""",
                (self.workspace,),
            ).fetchone()["due"]

    def reconcile(self, limit=100):
        """Backfill pre-upgrade queued runs in bounded, fenced batches."""
        with self.storage.transaction() as (conn, _, _):
            missing = conn.execute(
                """SELECT r.id FROM runs r LEFT JOIN run_publications p
                   ON p.workspace_id=r.workspace_id AND p.run_id=r.id
                   WHERE r.workspace_id=%s AND r.record->>'state'='queued'
                     AND p.run_id IS NULL ORDER BY r.created, r.id LIMIT %s""",
                (self.workspace, limit),
            ).fetchall()
        if not missing:
            return 0
        count = 0
        with self.storage.transaction(write=True) as (conn, _, _):
            for row in missing:
                inserted = conn.execute(
                    """INSERT INTO run_publications(workspace_id, run_id)
                       SELECT workspace_id, id FROM runs
                       WHERE workspace_id=%s AND id=%s AND record->>'state'='queued'
                       ON CONFLICT DO NOTHING""",
                    (self.workspace, row["id"]),
                )
                count += inserted.rowcount
        return count

    def lease(self):
        """Reserve one eligible intent, returning (run ID, lease ID, attempt)."""
        with self.storage.transaction(execution=True) as (conn, _, _):
            found = self._candidate(conn)
        if not found:
            return None
        with self.storage.transaction(write=True, execution=True) as (conn, _, _):
            row = self._candidate(conn)
            if not row:
                return None
            lease_id = new_id()
            attempt = conn.execute(
                """UPDATE run_publications SET lease_id=%s,
                     lease_until=clock_timestamp() + %s * interval '1 second',
                     attempts=LEAST(attempts + 1, 1000000)
                   WHERE workspace_id=%s AND run_id=%s RETURNING attempts""",
                (lease_id, LEASE_SECONDS, self.workspace, row["run_id"]),
            ).fetchone()["attempts"]
            return row["run_id"], lease_id, attempt

    def _candidate(self, conn):
        # Paused triggers wait without filling the broker with messages.
        return conn.execute(
            f"""SELECT p.run_id FROM run_publications p JOIN runs r
                 ON r.workspace_id=p.workspace_id AND r.id=p.run_id
               WHERE p.workspace_id=%s AND r.record->>'state'='queued'
                 AND p.next_attempt <= clock_timestamp()
                 AND (p.lease_until IS NULL OR p.lease_until <= clock_timestamp())
                 AND {TRIGGER_ELIGIBLE}
               ORDER BY p.next_attempt, p.run_id LIMIT 1""", (self.workspace,),
        ).fetchone()

    def complete(self, lease, *, sent):
        run_id, lease_id, attempt = lease
        delay = DELIVERY_SECONDS if sent else min(2 ** min(attempt, 6), 60)
        with self.storage.transaction(write=True) as (conn, _, _):
            conn.execute(
                """UPDATE run_publications SET lease_id=NULL, lease_until=NULL,
                     next_attempt=clock_timestamp() + %s * interval '1 second'
                   WHERE workspace_id=%s AND run_id=%s AND lease_id=%s""",
                (delay, self.workspace, run_id, lease_id),
            )

    def publish_one(self, send):
        """Publish outside the transaction. Exceptions leave a retryable intent."""
        try:
            lease = self.lease()
        except Diagnostic as exc:
            # Paused execution leaves queued intents untouched. Beat must still
            # perform retention cleanup, which uses the ordinary history fence.
            if exc.data["code"] == "WORKSPACE_PAUSED":
                return False
            raise
        if lease is None:
            return False
        try:
            send(*task_ids(self.workspace, lease[0]))
        except Exception:
            # Broker errors can contain URLs or credentials. Never persist or
            # log the exception. A send may have succeeded before it failed.
            self.complete(lease, sent=False)
            return False
        self.complete(lease, sent=True)
        return True


def next_schedule(storage):
    """Read the earliest active schedule from authoritative PostgreSQL."""
    with storage.transaction() as (conn, _, _):
        return conn.execute(
            """SELECT min((record->'schedule'->>'next')::timestamptz) AS due
               FROM triggers WHERE workspace_id=%s AND record->>'kind'='schedule'
                 AND record->>'state'='active'""", (storage.workspace,),
        ).fetchone()["due"]


class ScheduleSignal:
    """LISTEN before each scan, then wait until a change, due time or rescan.

    A new connection always requires a full scan. Lost notifications are
    covered by the bounded rescan even when the connection appears healthy.
    """

    def __init__(self, storage, max_wait=RESCAN_SECONDS):
        self.storage = storage
        self.max_wait = max_wait
        self.conn = None

    def listen(self):
        if self.conn is not None:
            return
        conn = self.storage.connect()
        try:
            conn.autocommit = True
            conn.execute(f"LISTEN {CHANNEL}")
        except BaseException:
            conn.close()
            raise
        self.conn = conn

    def wait(self, due=None, *, now=None, limit=None):
        """Return on a notification, deadline or disconnect. Then rescan."""
        if self.conn is None:
            raise RuntimeError("Listen before scanning")
        now = now or datetime.now(timezone.utc)
        timeout = self.max_wait if limit is None else min(self.max_wait, limit)
        if due is not None:
            timeout = min(timeout, max(0, (due - now).total_seconds()))
        if timeout <= 0:
            return
        try:
            for _ in self.conn.notifies(timeout=timeout, stop_after=1):
                pass
        except (psycopg.Error, OSError):
            self.close()

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
