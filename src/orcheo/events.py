"""Workspace events: what agents are told when runs end and triggers pause.

An event is inserted in the same fenced transaction that records what it
reports, so it exists exactly when that change does. Write transactions are
serialized by the history lock, so sequence numbers commit in order and a
reader that has seen one has seen every earlier one. A cursor pairs the
restore epoch with a sequence number, because a restore can reissue numbers.

Events hold IDs, states and diagnostic codes, never inputs, outputs,
arguments, provider text or credentials. Their only author-chosen text is
the recipe ID and step name, which are lowercase identifiers.
"""

from __future__ import annotations

import asyncio
import math
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager

import psycopg
from psycopg.types.json import Jsonb

from .mail_scope import visible_reference
from .core import Diagnostic, conflict

CHANNEL = "orcheo_events"
RETENTION_DAYS = 30
FINAL_STATES = ("succeeded", "failed", "cancelled", "unknown")
NOTIFY_STATES = ("failed", "cancelled", "unknown")
# Only fixed, internal state names are interpolated into this SQL predicate.
NOTIFICATION_FILTER = """(record->>'type' = 'trigger.paused' OR
    (record->>'type' = 'run.finished' AND record->>'state' IN ({})))""".format(
    ", ".join(f"'{state}'" for state in NOTIFY_STATES)
)
MAX_WAIT = 60
MAX_PAGE = 200
CURSOR = re.compile(r"([0-9a-f]{32})-([0-9]{1,18})")
CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
STEP = re.compile(r"[a-z][a-z0-9_]{0,63}")
RECIPE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS events (
    workspace_id text REFERENCES workspaces, sequence bigserial,
    epoch text NOT NULL, recipe text NOT NULL, record jsonb NOT NULL,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, sequence)
);
CREATE INDEX IF NOT EXISTS events_epoch ON events(workspace_id, epoch, sequence);
CREATE INDEX IF NOT EXISTS events_created ON events(workspace_id, created);
CREATE INDEX IF NOT EXISTS events_notification ON events(workspace_id, epoch, sequence)
    WHERE {NOTIFICATION_FILTER};
"""


def record_event(conn, workspace, record):
    """Insert an event in the caller's write transaction and notify
    listeners when it commits."""
    conn.execute(
        """
        INSERT INTO events(workspace_id, epoch, recipe, record)
        SELECT workspace_id, head->>'epoch', %s, %s FROM workspaces
        WHERE workspace_id=%s
        """,
        (record["recipe"], Jsonb(record), workspace),
    )
    conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, workspace))


def safe_code(value):
    return value if isinstance(value, str) and CODE.fullmatch(value) else None


def run_finished(run, time_text):
    """The event for a run that reached a final state."""
    record = {
        "type": "run.finished",
        "time": time_text,
        "recipe": run["recipe"],
        "revision": run["revision"],
        "run": run["id"],
        "trigger": run.get("trigger"),
        "state": run["state"],
    }
    if run["state"] != "succeeded":
        diagnostic = run["diagnostics"][-1] if run.get("diagnostics") else {}
        code = safe_code(diagnostic.get("code"))
        step = diagnostic.get("step")
        if not (isinstance(step, str) and STEP.fullmatch(step)):
            step = next(
                (
                    name
                    for name in run.get("order", [])
                    if run["steps"].get(name, {}).get("state") in ("failed", "unknown")
                ),
                None,
            )
            if step is not None and not STEP.fullmatch(step):
                step = None
        if code is None and run["state"] != "cancelled":
            code = "OPERATIONAL_FAILURE"
        record.update(step=step, code=code)
    return record


def trigger_paused(trigger, reason, time_text, run=None):
    """The event for a trigger that paused itself."""
    return {
        "type": "trigger.paused",
        "time": time_text,
        "recipe": trigger["recipe"],
        "revision": trigger["revision"],
        "trigger": trigger["id"],
        "run": run,
        "code": safe_code(reason) or "OPERATIONAL_FAILURE",
    }


def cursor_text(epoch, sequence):
    return f"{epoch}-{sequence}"


def needs_notification(event):
    """Whether an event should interrupt an agent following the workspace."""
    return event.get("type") == "trigger.paused" or (
        event.get("type") == "run.finished" and event.get("state") in NOTIFY_STATES
    )


def notification_marker(conn, workspace, epoch, actor):
    """Latest visible actionable event in this epoch, independent of successes.

    Looking up the latest actionable sequence preserves an update when a burst
    ends with a successful run. Use the same visibility rule as read_events.
    """
    row = conn.execute(
        f"""SELECT max(sequence) AS last FROM events
           WHERE workspace_id=%s AND epoch=%s AND {NOTIFICATION_FILTER}
             AND """ + visible_reference("events.workspace_id", "events.record->>'trigger'"),
        (workspace, epoch, actor),
    ).fetchone()
    return (epoch, row["last"]) if row["last"] is not None else None


def check_query(after, recipe, limit, wait):
    if after is not None and after != "latest" and not (
        isinstance(after, str) and CURSOR.fullmatch(after)
    ):
        raise Diagnostic("INVALID_EVENT_CURSOR")
    if recipe is not None and not (
        isinstance(recipe, str) and RECIPE.fullmatch(recipe)
    ):
        raise Diagnostic("INVALID_REQUEST")
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise Diagnostic("INVALID_REQUEST")
    if type(wait) not in (int, float) or not 0 <= wait <= MAX_WAIT:
        raise Diagnostic("INVALID_REQUEST")


def read_events(conn, workspace, epoch, after, recipe, limit, *, actor):
    """One page of events after a cursor in the current epoch, oldest first.
    Without a cursor, the most recent page."""
    if after is None:
        start = None
    elif after == "latest":
        row = conn.execute(
            "SELECT max(sequence) AS last FROM events WHERE workspace_id=%s AND epoch=%s",
            (workspace, epoch),
        ).fetchone()
        start = row["last"] or 0
    else:
        cursor_epoch, sequence = CURSOR.fullmatch(after).groups()
        if cursor_epoch != epoch:
            # The workspace was restored since this cursor was issued. The
            # caller rereads the current epoch from its start.
            raise conflict("EVENT_CURSOR_STALE", cursor=cursor_text(epoch, 0))
        start = int(sequence)
    conditions = ["workspace_id=%s", "epoch=%s", "sequence > %s",
                  visible_reference("events.workspace_id", "events.record->>'trigger'")]
    params = [workspace, epoch, start or 0, actor]
    if recipe is not None:
        conditions.append("recipe=%s")
        params.append(recipe)
    order = "DESC" if start is None else ""
    rows = conn.execute(
        "SELECT sequence, record FROM events WHERE "
        + " AND ".join(conditions)
        + f" ORDER BY sequence {order} LIMIT %s",
        (*params, limit),
    ).fetchall()
    if start is None:
        rows.reverse()
        start = 0
    events = [
        {
            "cursor": cursor_text(epoch, row["sequence"]),
            "epoch": epoch,
            "sequence": row["sequence"],
            **row["record"],
        }
        for row in rows
    ]
    last = rows[-1]["sequence"] if rows else start
    return events, cursor_text(epoch, last)


def prune(conn, workspace):
    return conn.execute(
        "DELETE FROM events WHERE workspace_id=%s AND created < clock_timestamp() - %s * interval '1 day'",
        (workspace, RETENTION_DAYS),
    ).rowcount


def expired(conn, workspace):
    return bool(
        conn.execute(
            "SELECT 1 FROM events WHERE workspace_id=%s AND created < clock_timestamp() - %s * interval '1 day' LIMIT 1",
            (workspace, RETENTION_DAYS),
        ).fetchone()
    )


class Waits:
    """Bounds the requests that hold a thread while they wait, so that they
    can't take every thread the API serves requests with. Unbounded in a
    process that serves no requests."""

    def __init__(self, per_actor=math.inf, total=math.inf):
        self.per_actor = per_actor
        self.total = total
        self.held = Counter()
        self.lock = threading.Lock()

    @contextmanager
    def hold(self, actor):
        """Hold one of actor's waits, or refuse at either limit."""
        with self.lock:
            if self.held.total() >= self.total or self.held[actor] >= self.per_actor:
                raise Diagnostic("STREAM_LIMIT", exit_code=3)
            self.held[actor] += 1
        try:
            yield
        finally:
            with self.lock:
                self.held[actor] -= 1
                if not self.held[actor]:
                    del self.held[actor]


class Poller:
    """Waits by polling, for processes without a notifier."""

    generation = 0
    interval = 2

    def wait(self, generation, timeout):
        time.sleep(max(0, min(self.interval, timeout)))


class Notifier:
    """Learns of committed events and wakes waiters.

    It listens for NOTIFY on one dedicated connection and polls every two
    seconds as a backstop, because a notification can be missed while the
    connection is being re-established. Waiters compare generations, so a
    change between a waiter's read and its wait is never lost. Async waiters
    hold no thread or database connection.
    """

    def __init__(self, storage, poll_seconds=2):
        self.storage = storage
        self.poll_seconds = poll_seconds
        self.generation = 0
        self.latest = None
        self.condition = threading.Condition()
        self.loop = None
        self.changed = None
        self.connected = threading.Event()

    def signal(self):
        with self.condition:
            self.generation += 1
            self.condition.notify_all()
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.wake_async)

    def wake_async(self):
        changed, self.changed = self.changed, asyncio.Event()
        changed.set()

    def wait(self, generation, timeout):
        """Block a thread until the generation moves on or timeout passes."""
        with self.condition:
            self.condition.wait_for(lambda: self.generation != generation, timeout)

    async def wait_async(self, generation, timeout):
        """Return True when the generation moved on, False on timeout."""
        changed = self.changed
        if self.generation != generation:
            return True
        try:
            await asyncio.wait_for(changed.wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def check(self, conn):
        cursor = await conn.execute(
            """
            SELECT w.head->>'epoch' AS epoch,
                   (SELECT max(sequence) FROM events e
                    WHERE e.workspace_id=w.workspace_id) AS last,
                   (SELECT max(sequence) FROM reminder_deliveries d
                    WHERE d.workspace_id=w.workspace_id) AS reminders,
                   (SELECT max(sequence) FROM mail_arrivals a
                    WHERE a.workspace_id=w.workspace_id) AS mail_arrivals
            FROM workspaces w WHERE w.workspace_id=%s
            """,
            (self.storage.workspace,),
        )
        row = await cursor.fetchone()
        marker = tuple(row) if row else None
        if marker != self.latest:
            self.latest = marker
            self.signal()

    async def run(self):
        self.loop = asyncio.get_running_loop()
        self.changed = asyncio.Event()
        backoff = 1
        while True:
            try:
                conn = await psycopg.AsyncConnection.connect(
                    self.storage.dsn, autocommit=True, connect_timeout=5
                )
                async with conn:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    await conn.execute("LISTEN orcheo_mail_arrivals")
                    self.connected.set()
                    backoff = 1
                    await self.check(conn)
                    while True:
                        async for _ in conn.notifies(
                            timeout=self.poll_seconds, stop_after=1
                        ):
                            pass
                        await self.check(conn)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.connected.clear()
                # Let waiters read for themselves while disconnected.
                self.signal()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)


class SharedNotifier(Notifier):
    """A workspace waiter registered with the deployment's shared listener."""

    def __init__(self, storage, hub):
        super().__init__(storage)
        self.hub = hub

    async def run(self):
        self.loop = asyncio.get_running_loop()
        self.changed = asyncio.Event()
        self.hub.waiters.add(self)
        try:
            await asyncio.Future()
        finally:
            self.hub.waiters.discard(self)


class NotifierHub:
    """Listen once for all active workspaces, with periodic marker checks."""

    def __init__(self, dsn):
        self.dsn = dsn
        self.waiters = set()

    async def check(self, conn, workspace=None):
        for waiter in tuple(self.waiters):
            if workspace is None or waiter.storage.workspace == workspace:
                await waiter.check(conn)
                waiter.connected.set()

    async def run(self):
        backoff = 1
        while True:
            try:
                conn = await psycopg.AsyncConnection.connect(
                    self.dsn, autocommit=True, connect_timeout=5
                )
                async with conn:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    await conn.execute("LISTEN orcheo_mail_arrivals")
                    backoff = 1
                    await self.check(conn)
                    loop = asyncio.get_running_loop()
                    next_scan = loop.time() + 2
                    while True:
                        timeout = max(0, next_scan - loop.time())
                        async for notice in conn.notifies(timeout=timeout, stop_after=1):
                            await self.check(conn, notice.payload if notice.channel == CHANNEL else None)
                        if loop.time() >= next_scan:
                            # Recover notifications missed during startup or reconnect.
                            await self.check(conn)
                            next_scan = loop.time() + 2
            except asyncio.CancelledError:
                raise
            except Exception:
                for waiter in tuple(self.waiters):
                    waiter.connected.clear()
                    waiter.signal()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
