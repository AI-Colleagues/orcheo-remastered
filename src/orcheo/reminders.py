"""Private, durable reminders. Firings record a snapshot in the same transaction
that advances the schedule. No client or network connection is needed to fire.
"""

from psycopg.types.json import Jsonb

from .background import CHANNEL as SCHEDULE_CHANNEL
from .calendar import CalendarError, CalendarSchedule
from .core import Diagnostic, conflict, new_id
from .events import CHANNEL
from .triggers import iso, now_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    workspace_id text REFERENCES workspaces, id text, owner text NOT NULL,
    message text NOT NULL, schedule jsonb NOT NULL, next_due timestamptz,
    state text NOT NULL, created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id,id)
);
CREATE INDEX IF NOT EXISTS reminders_due ON reminders(workspace_id,next_due)
    WHERE state='active';
CREATE TABLE IF NOT EXISTS reminder_deliveries (
    workspace_id text REFERENCES workspaces, sequence bigserial,
    reminder_id text NOT NULL, owner text NOT NULL, message text NOT NULL,
    due timestamptz NOT NULL, fired timestamptz NOT NULL,
    PRIMARY KEY(workspace_id,sequence),
    FOREIGN KEY(workspace_id,reminder_id) REFERENCES reminders(workspace_id,id)
);
CREATE INDEX IF NOT EXISTS reminder_deliveries_owner
    ON reminder_deliveries(workspace_id,owner,sequence);
"""


def invalid():
    return Diagnostic("INVALID_REMINDER")


def schedule(value, after):
    """Validate a calendar schedule and find its next future occurrence."""
    try:
        calendar = CalendarSchedule.from_config(value)
        due = calendar.next_after(after)
    except (CalendarError, OverflowError):
        raise invalid() from None
    if due is None:
        raise invalid()
    return calendar.config, due


def signal_schedule_change(conn):
    """Wake the scheduler after the enclosing transaction commits."""
    conn.execute("SELECT pg_notify(%s, '')", (SCHEDULE_CHANNEL,))


def next_reminder_due(storage):
    """Earliest active reminder, for the shared scheduler's wake deadline."""
    with storage.transaction() as (conn, _, _):
        return conn.execute(
            "SELECT min(next_due) AS due FROM reminders WHERE workspace_id=%s AND state='active'",
            (storage.workspace,),
        ).fetchone()["due"]


def message(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000:
        raise invalid()
    return value


def public(service, row):
    return {
        "id": row["id"],
        "owner": row["owner"],
        "message": service.decrypt(row["message"]),
        "schedule": row["schedule"],
        "state": row["state"],
        "next_due": iso(row["next_due"]) if row["next_due"] else None,
        "created": iso(row["created"]),
    }


class Reminders:
    def __init__(self, service, clock=None):
        self.service = service
        self.storage = service.storage
        self.workspace = service.workspace
        self.clock = clock or now_utc

    def owner(self, conn, token, permission):
        # Mutations return the current private record, so they also need read.
        if permission == "execute":
            self.service.authorize(conn, token, "read")
        return self.service.authorize(conn, token, permission)

    def row(self, conn, owner, id, lock=False):
        if not isinstance(id, str) or len(id) != 36 or not id.startswith("rem_"):
            raise conflict("REMINDER_NOT_FOUND")
        row = conn.execute(
            "SELECT * FROM reminders WHERE workspace_id=%s AND owner=%s AND id=%s"
            + (" FOR UPDATE" if lock else ""),
            (self.workspace, owner, id),
        ).fetchone()
        if not row:
            raise conflict("REMINDER_NOT_FOUND")
        return row

    def create(self, token, body):
        if not isinstance(body, dict) or set(body) != {"message", "schedule"}:
            raise invalid()
        msg = message(body["message"])
        config, due = schedule(body["schedule"], self.clock())
        with self.storage.transaction(write=True) as (conn, _, _):
            owner = self.owner(conn, token, "execute")
            id = "rem_" + new_id()
            row = conn.execute(
                """INSERT INTO reminders(workspace_id,id,owner,message,schedule,next_due,state)
                   VALUES (%s,%s,%s,%s,%s,%s,'active') RETURNING *""",
                (
                    self.workspace,
                    id,
                    owner,
                    self.service.encrypt(msg),
                    Jsonb(config),
                    due,
                ),
            ).fetchone()
            signal_schedule_change(conn)
            return public(self.service, row)

    def get(self, token, id):
        with self.storage.transaction() as (conn, _, _):
            owner = self.owner(conn, token, "read")
            return public(self.service, self.row(conn, owner, id))

    def list(self, token):
        with self.storage.transaction() as (conn, _, _):
            owner = self.owner(conn, token, "read")
            rows = conn.execute(
                "SELECT * FROM reminders WHERE workspace_id=%s AND owner=%s ORDER BY created,id",
                (self.workspace, owner),
            ).fetchall()
            return {"reminders": [public(self.service, row) for row in rows]}

    def update(self, token, id, body):
        if (
            not isinstance(body, dict)
            or not body
            or set(body) - {"message", "schedule"}
        ):
            raise invalid()
        msg = message(body["message"]) if "message" in body else None
        config = (
            schedule(body["schedule"], self.clock()) if "schedule" in body else None
        )
        with self.storage.transaction(write=True) as (conn, _, _):
            owner = self.owner(conn, token, "execute")
            row = self.row(conn, owner, id, lock=True)
            if row["state"] != "active" and not (row["state"] == "invalid" and config):
                raise conflict("REMINDER_INACTIVE")
            conn.execute(
                """UPDATE reminders SET message=%s,schedule=%s,next_due=%s,state='active'
                   WHERE workspace_id=%s AND id=%s""",
                (
                    self.service.encrypt(msg) if msg is not None else row["message"],
                    Jsonb(config[0] if config else row["schedule"]),
                    config[1] if config else row["next_due"],
                    self.workspace,
                    id,
                ),
            )
            signal_schedule_change(conn)
            return public(self.service, self.row(conn, owner, id))

    def cancel(self, token, id):
        with self.storage.transaction(write=True) as (conn, _, _):
            owner = self.owner(conn, token, "execute")
            self.row(conn, owner, id, lock=True)
            conn.execute(
                """UPDATE reminders SET state='cancelled',next_due=NULL
                   WHERE workspace_id=%s AND id=%s AND state IN ('active','invalid')""",
                (self.workspace, id),
            )
            signal_schedule_change(conn)
            return public(self.service, self.row(conn, owner, id))

    def due(self, token, limit=50, before=None):
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= 200
        ):
            raise invalid()
        if before is not None and (
            not isinstance(before, int) or isinstance(before, bool) or before < 1
        ):
            raise invalid()
        with self.storage.transaction() as (conn, _, _):
            owner = self.owner(conn, token, "read")
            # Deliveries are append-only. Rank within this owner and workspace
            # so public cursors never reveal the database-wide sequence.
            rows = conn.execute(
                """WITH own AS (
                     SELECT reminder_id,message,due,fired,
                            row_number() OVER (ORDER BY sequence) AS sequence
                     FROM reminder_deliveries WHERE workspace_id=%s AND owner=%s
                   )
                   SELECT * FROM own
                   WHERE (%s::bigint IS NULL OR sequence < %s)
                   ORDER BY sequence DESC LIMIT %s""",
                (self.workspace, owner, before, before, limit + 1),
            ).fetchall()
            return {
                "deliveries": [
                    {
                        "sequence": r["sequence"],
                        "reminder_id": r["reminder_id"],
                        "message": self.service.decrypt(r["message"]),
                        "due": iso(r["due"]),
                        "fired": iso(r["fired"]),
                    }
                    for r in rows[:limit]
                ],
                "next_before": rows[limit - 1]["sequence"]
                if len(rows) > limit
                else None,
            }

    def marker(self, token):
        with self.storage.transaction() as (conn, _, _):
            owner = self.owner(conn, token, "read")
            return conn.execute(
                """SELECT count(*) AS n FROM reminder_deliveries
                   WHERE workspace_id=%s AND owner=%s""",
                (self.workspace, owner),
            ).fetchone()["n"]

    def fire_due(self, moment=None):
        moment = moment or self.clock()
        with self.storage.connect() as conn:
            ids = conn.execute(
                """SELECT id FROM reminders WHERE workspace_id=%s AND state='active'
                   AND next_due <= %s ORDER BY next_due,id""",
                (self.workspace, moment),
            ).fetchall()
        fired = []
        for item in ids:
            with self.storage.transaction(write=True) as (conn, _, _):
                row = conn.execute(
                    """SELECT * FROM reminders WHERE workspace_id=%s AND id=%s
                       AND state='active' AND next_due <= %s FOR UPDATE""",
                    (self.workspace, item["id"], moment),
                ).fetchone()
                if not row:
                    continue
                config = row["schedule"]
                next_due = None
                state = "completed"
                if "rrule" in config:
                    try:
                        next_due = CalendarSchedule.from_config(config).next_after(moment)
                        if next_due is not None:
                            state = "active"
                    except (CalendarError, OverflowError):
                        # A host timezone database can change after creation.
                        # Keep this delivery and let other reminders proceed.
                        state = "invalid"
                conn.execute(
                    """INSERT INTO reminder_deliveries(workspace_id,reminder_id,owner,message,due,fired)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (
                        self.workspace,
                        row["id"],
                        row["owner"],
                        row["message"],
                        row["next_due"],
                        moment,
                    ),
                )
                conn.execute(
                    """UPDATE reminders SET next_due=%s,state=%s
                       WHERE workspace_id=%s AND id=%s""",
                    (
                        next_due,
                        state,
                        self.workspace,
                        row["id"],
                    ),
                )
                signal_schedule_change(conn)
                conn.execute("SELECT pg_notify(%s,%s)", (CHANNEL, self.workspace))
                fired.append(row["id"])
        return fired
