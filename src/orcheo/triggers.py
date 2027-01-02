"""Schedules and webhooks: triggers that start runs of one revision.

A trigger carries the write approval for exactly one revision, acts as its
owner and pauses itself instead of repeating a failure. Each firing goes
through the same acceptance path as POST /runs, inside one fenced
transaction that also records the firing, so a scheduler restart, a second
scheduler or a repeated delivery finds the existing run.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from datetime import time as wall_time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.types.json import Jsonb

from .calendar import CalendarError, CalendarLimitError, CalendarSchedule
from .compiler import approval as approval_for
from .compiler import effective_inputs, flat_steps, write_set
from .mail_scope import visible as mail_visible
from .core import (
    Diagnostic,
    PermissionDenied,
    canonical,
    conflict,
    new_id,
    parse_json,
)
from .events import record_event, run_finished, trigger_paused
from .schemas import caller_checks

SCHEMA = """
CREATE TABLE IF NOT EXISTS triggers (
    workspace_id text REFERENCES workspaces, id text, record jsonb NOT NULL,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, id)
);
CREATE TABLE IF NOT EXISTS firings (
    workspace_id text REFERENCES workspaces, trigger_id text NOT NULL,
    key text NOT NULL, record jsonb NOT NULL,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, trigger_id, key)
);
CREATE INDEX IF NOT EXISTS firings_created ON firings(workspace_id, trigger_id, created);
"""

QUEUE_LIMIT = 10
RETENTION_DAYS = 30
# A firing found this late, for example after the service was down, is
# recorded as missed rather than run.
GRACE = timedelta(seconds=60)
UNFINISHED = ("queued", "running")
TRIGGER_ID = re.compile(r"trg_[0-9a-f]{32}")
RECIPE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
DECLARATION_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
HEADER = re.compile(r"[A-Za-z0-9-]{1,64}")
PREFIX = re.compile(r"[ -~]{0,32}")
INPUT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
SECRET_ENV = re.compile(r"[ -~]{16,256}")
MAX_CONDITIONS = 16
# The Gregorian calendar, weekdays included, repeats after this many days, so
# a schedule with no due time within them has none at all.
CALENDAR_CYCLE = 146_097


def now_utc():
    return datetime.now(timezone.utc)


def iso(moment):
    return moment.astimezone(timezone.utc).isoformat()


# Schedules

MONTHS = {
    name: number
    for number, name in enumerate(
        "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1
    )
}
WEEKDAYS = {
    name: number for number, name in enumerate("sun mon tue wed thu fri sat".split())
}


def invalid_schedule(reason):
    return Diagnostic("INVALID_SCHEDULE", reason=reason)


class ScheduleLimit(Diagnostic):
    """The following calendar occurrence exceeds the evaluation limit."""

    def __init__(self, reason):
        super().__init__("INVALID_SCHEDULE", reason=reason)


class InvalidStoredSchedule(Diagnostic):
    """An invalid schedule observed while holding the workspace lock."""

    def __init__(self, trigger, diagnostic):
        super().__init__("INVALID_SCHEDULE", **{
            key: value for key, value in diagnostic.data.items() if key != "code"
        })
        self.schedule = trigger["schedule"].copy()
        self.updated = trigger.get("updated")


def parse_field(text, low, high, names):
    values = set()
    for item in text.split(","):
        base, _, step_text = item.partition("/")
        if step_text:
            if not step_text.isdigit() or int(step_text) < 1:
                raise invalid_schedule(f"Invalid step in {text!r}")
            step = int(step_text)
        else:
            step = 1

        def value(part):
            part = part.lower()
            if part in names:
                return names[part]
            if not part.isdigit():
                raise invalid_schedule(f"Invalid value {part!r}")
            number = int(part)
            if not low <= number <= high:
                raise invalid_schedule(f"{number} is outside {low}-{high}")
            return number

        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, last = base.split("-", 1)
            start, end = value(first), value(last)
            if start > end:
                raise invalid_schedule(f"Invalid range {base!r}")
        else:
            start = value(base)
            end = high if step_text else start
        values.update(range(start, end + 1, step))
    return values


class Cron:
    """A five-field cron expression: minute, hour, day of month, month and
    day of week. When both day fields are restricted, either may match, and
    otherwise both must, as in Vixie cron: a field that starts with `*`,
    such as `*/2`, isn't restricted."""

    def __init__(self, expression):
        if not isinstance(expression, str):
            raise invalid_schedule("The schedule must be a cron expression")
        parts = expression.split()
        if len(parts) != 5:
            raise invalid_schedule("A cron expression has five fields")
        self.expression = " ".join(parts)
        self.minutes = sorted(parse_field(parts[0], 0, 59, {}))
        self.hours = sorted(parse_field(parts[1], 0, 23, {}))
        self.days = parse_field(parts[2], 1, 31, {})
        self.months = parse_field(parts[3], 1, 12, MONTHS)
        self.weekdays = {day % 7 for day in parse_field(parts[4], 0, 7, WEEKDAYS)}
        self.either_day = not (parts[2].startswith("*") or parts[4].startswith("*"))

    def matches(self, day):
        if day.month not in self.months:
            return False
        in_month = day.day in self.days
        in_week = day.isoweekday() % 7 in self.weekdays
        if self.either_day:
            return in_month or in_week
        return in_month and in_week

    def next_after(self, after, tz):
        """The first due time strictly after `after`, in UTC.

        Due times are local wall times. One that the clock skips is not
        fired, and one that it repeats fires once, at its first occurrence.
        """
        local = after.astimezone(tz).replace(tzinfo=None, second=0, microsecond=0)
        day = local.date()
        # Due times can be years apart: a Monday 1 February is up to eleven.
        for _ in range(CALENDAR_CYCLE + 1):
            if self.matches(day):
                for hour in self.hours:
                    for minute in self.minutes:
                        wall = datetime.combine(day, wall_time(hour, minute))
                        if wall < local:
                            continue
                        moment = wall.replace(tzinfo=tz).astimezone(timezone.utc)
                        if moment.astimezone(tz).replace(tzinfo=None) != wall:
                            continue  # The clock skips this local time.
                        if moment > after:
                            return moment
            day += timedelta(days=1)
        raise invalid_schedule("The schedule never fires")


def zone(name):
    if not isinstance(name, str) or not name or len(name) > 64:
        raise invalid_schedule("Name an IANA timezone, such as Europe/Amsterdam")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise invalid_schedule(f"Unknown timezone {name!r}") from None


def migrate_cron(schedule):
    """Convert a stored cron schedule only when its wall-time semantics match.

    Preserve the pending UTC due time, including a due time awaiting dispatch.
    Other expressions remain on the legacy cron path.
    """
    if not isinstance(schedule, dict) or "cron" not in schedule:
        raise invalid_schedule("Only a cron schedule can be converted")
    cron = Cron(schedule["cron"])
    tz = zone(schedule["timezone"])
    minute, hour, day, month, weekday = cron.expression.split()
    if not minute.isdecimal() or not hour.isdecimal() or month != "*":
        raise invalid_schedule("This cron expression cannot be converted faithfully")
    if day == "*" and weekday == "*":
        rule = "FREQ=DAILY"
    elif day == "*":
        names = ("SU", "MO", "TU", "WE", "TH", "FR", "SA")
        rule = "FREQ=WEEKLY;BYDAY=" + ",".join(names[n] for n in sorted(cron.weekdays))
    elif day.isdecimal() and weekday == "*":
        rule = "FREQ=MONTHLY;BYMONTHDAY=" + day
    else:
        raise invalid_schedule("This cron expression cannot be converted faithfully")
    try:
        due = datetime.fromisoformat(schedule["next"])
        local = due.astimezone(tz).replace(tzinfo=None)
        if due.utcoffset() is None or local.second or local.microsecond or cron.next_after(due - timedelta(microseconds=1), tz) != due:
            raise ValueError
        calendar = CalendarSchedule.from_config({
            "dtstart": local.isoformat(), "timezone": tz.key, "rrule": rule
        })
        if calendar.next_after(due - timedelta(microseconds=1)) != due:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise invalid_schedule("The pending cron occurrence cannot be converted") from None
    return {**calendar.config, "next": iso(due)}


# Webhook deliveries


def resolve_pointer(document, pointer):
    """Resolve an RFC 6901 JSON pointer. Raises KeyError when absent."""
    if pointer == "":
        return document
    if not pointer.startswith("/"):
        raise KeyError(pointer)
    value = document
    for raw in pointer[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            value = value[part]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", part):
            value = value[int(part)]
        else:
            raise KeyError(pointer)
    return value


def valid_pointer(value):
    return isinstance(value, str) and (value == "" or value.startswith("/")) and len(
        value
    ) <= 256


def check_rate_limit(rate):
    if rate is None:
        return None
    if (not isinstance(rate, dict) or set(rate) != {"requests", "windowSeconds"}
            or type(rate["requests"]) is not int or not 1 <= rate["requests"] <= 100000
            or type(rate["windowSeconds"]) is not int
            or not 1 <= rate["windowSeconds"] <= 86400):
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook/rateLimit")
    return dict(rate)


def check_webhook(config):
    if not isinstance(config, dict):
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook")
    allowed = {
        "scheme",
        "signatureHeader",
        "signaturePrefix",
        "deliveryHeader",
        "inputs",
        "conditions",
        "queueLimit",
        "rateLimit",
    }
    if set(config) - allowed:
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook")
    scheme = config.get("scheme")
    if scheme not in ("hmac", "bearer", "workspace"):
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook/scheme")
    result = {"scheme": scheme}
    if scheme == "hmac":
        header = config.get("signatureHeader")
        if not isinstance(header, str) or not HEADER.fullmatch(header):
            raise Diagnostic("INVALID_WEBHOOK", path="/webhook/signatureHeader")
        prefix = config.get("signaturePrefix", "")
        if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
            raise Diagnostic("INVALID_WEBHOOK", path="/webhook/signaturePrefix")
        result.update(signatureHeader=header, signaturePrefix=prefix)
    elif "signatureHeader" in config or "signaturePrefix" in config:
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook/signatureHeader")
    delivery = config.get("deliveryHeader")
    if delivery is not None and (
        not isinstance(delivery, str) or not HEADER.fullmatch(delivery)
    ):
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook/deliveryHeader")
    result["deliveryHeader"] = delivery
    inputs = config.get("inputs", {})
    if not isinstance(inputs, dict) or not all(
        isinstance(name, str) and INPUT_NAME.fullmatch(name) and valid_pointer(value)
        for name, value in inputs.items()
    ):
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook/inputs")
    conditions = config.get("conditions", {})
    if (
        not isinstance(conditions, dict)
        or (scheme == "workspace" and conditions)
        or len(conditions) > MAX_CONDITIONS
        or not all(valid_pointer(pointer) for pointer in conditions)
    ):
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook/conditions")
    canonical(conditions)
    limit = config.get("queueLimit", QUEUE_LIMIT)
    if type(limit) is not int or not 1 <= limit <= QUEUE_LIMIT:
        raise Diagnostic("INVALID_WEBHOOK", path="/webhook/queueLimit")
    result.update(inputs=inputs, conditions=conditions, queueLimit=limit)
    rate = check_rate_limit(config.get("rateLimit"))
    if rate is not None:
        result["rateLimit"] = rate
    return result


def evaluate(webhook, fixed, delivery):
    """The condition results and inputs a delivery yields, without running.
    Returns (matched, conditions, inputs, problem)."""
    conditions = []
    for pointer, expected in webhook["conditions"].items():
        try:
            actual = resolve_pointer(delivery, pointer)
            present = True
        except (KeyError, IndexError, TypeError):
            actual, present = None, False
        conditions.append(
            {
                "pointer": pointer,
                "expected": expected,
                "present": present,
                "matched": present and canonical(actual) == canonical(expected),
            }
        )
    matched = all(item["matched"] for item in conditions)
    inputs = dict(fixed)
    problem = None
    for name, pointer in webhook["inputs"].items():
        try:
            inputs[name] = resolve_pointer(delivery, pointer)
        except (KeyError, IndexError, TypeError):
            problem = {"code": "DELIVERY_FIELD_MISSING", "input": name, "pointer": pointer}
            break
    return matched, conditions, inputs, problem


def header(headers, name):
    value = headers.get(name)
    return value if isinstance(value, str) else None


def verified(webhook, secret, headers, body):
    if webhook["scheme"] == "bearer":
        given = header(headers, "Authorization") or ""
        if not given.startswith("Bearer "):
            return False
        return hmac.compare_digest(given[7:].encode(), secret.encode())
    given = header(headers, webhook["signatureHeader"]) or ""
    prefix = webhook["signaturePrefix"]
    if not given.startswith(prefix):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(given[len(prefix) :].strip().lower().encode(), expected.encode())


def delivery_id(webhook, headers, body):
    if webhook["deliveryHeader"]:
        value = header(headers, webhook["deliveryHeader"])
        if value and len(value) <= 128 and value.isprintable():
            return value
    return hashlib.sha256(body).hexdigest()


# Pausing


def save(conn, workspace, trigger):
    trigger["updated"] = iso(now_utc())
    conn.execute(
        "UPDATE triggers SET record=%s WHERE workspace_id=%s AND id=%s",
        (Jsonb(trigger), workspace, trigger["id"]),
    )


def pause(conn, workspace, trigger, reason, run=None, event=True):
    """Pause a trigger in the caller's transaction. A pause the trigger
    makes itself records a trigger.paused event."""
    if trigger["state"] == "paused":
        # A caller or safety pause also stops an automatically draining run.
        if not trigger.pop("drainRun", None):
            return
    moment = iso(now_utc())
    trigger.update(state="paused", pausedReason=reason, pausedAt=moment)
    save(conn, workspace, trigger)
    if event:
        record_event(conn, workspace, trigger_paused(trigger, reason, moment, run))


def load(conn, workspace, trigger_id, lock=False):
    row = conn.execute(
        "SELECT record FROM triggers WHERE workspace_id=%s AND id=%s "
        "AND NOT (record ? 'deleted')"
        + (" FOR UPDATE" if lock else ""),
        (workspace, trigger_id),
    ).fetchone()
    return row["record"] if row else None


def clear_drain(conn, workspace, run):
    """Consume only this run's drain permission in the caller's transaction."""
    if not run.get("trigger"):
        return
    trigger = load(conn, workspace, run["trigger"], lock=True)
    if trigger and trigger.get("drainRun") == run["id"]:
        trigger.pop("drainRun")
        save(conn, workspace, trigger)


def pause_for_run(conn, workspace, run):
    """Called when a run reaches a final state. A triggered run that fails
    pauses its trigger, and one that ends unknown always does, so a write
    whose outcome is unknown isn't repeated. A cancelled run doesn't, and
    nor does a former owner's run that fails for that owner's lost access."""
    trigger_id = run.get("trigger")
    if not trigger_id or run["state"] not in ("failed", "unknown"):
        return
    trigger = load(conn, workspace, trigger_id, lock=True)
    if trigger is None or trigger["state"] != "active":
        return
    if run["state"] == "failed" and run["revision"] != trigger["revision"]:
        return
    code = run_finished(run, "")["code"] or "RUN_FAILED"
    # A run queued before the trigger changed hands acts as its former owner,
    # whose lost access says nothing about what the trigger runs now.
    if (
        run["state"] == "failed"
        and code == "ACCESS_REVOKED"
        and run["actor"] != trigger["owner"]
    ):
        return
    pause(conn, workspace, trigger, code, run=run["id"])


def pause_all(conn, workspace, reason):
    """Pause every active trigger, as acknowledging a loss does."""
    rows = conn.execute(
        "SELECT record FROM triggers WHERE workspace_id=%s AND "
        "(record->>'state'='active' OR record->>'drainRun' IS NOT NULL) ORDER BY id",
        (workspace,),
    ).fetchall()
    for row in rows:
        pause(conn, workspace, row["record"], reason)


def prune(conn, workspace):
    return conn.execute(
        "DELETE FROM firings WHERE workspace_id=%s AND created < clock_timestamp() - %s * interval '1 day'",
        (workspace, RETENTION_DAYS),
    ).rowcount


def expired(conn, workspace):
    return bool(
        conn.execute(
            "SELECT 1 FROM firings WHERE workspace_id=%s AND created < clock_timestamp() - %s * interval '1 day' LIMIT 1",
            (workspace, RETENTION_DAYS),
        ).fetchone()
    )


def view(trigger, workspace=None):
    """A trigger as callers see it: never its secret."""
    result = {
        key: trigger[key]
        for key in (
            "id",
            "recipe",
            "revision",
            "kind",
            "owner",
            "state",
            "pausedReason",
            "pausedAt",
            "inputs",
            "writes",
            "approval",
            "lastRun",
            "drainRun",
            "created",
            "updated",
            "declaration",
        )
        if key in trigger
    }
    if trigger["kind"] == "schedule":
        result["schedule"] = dict(trigger["schedule"])
    else:
        result["webhook"] = {
            key: value
            for key, value in trigger["webhook"].items()
            if key != "secret"
        }
        prefix = f"/w/{workspace}" if workspace else ""
        result["webhook"]["path"] = f"{prefix}/hooks/{trigger['id']}"
        if trigger.get("declaration"):
            result["webhook"]["namedPath"] = (
                f"{prefix}/hooks/{trigger['recipe']}/{trigger['declaration']}"
            )
    if "sealedInputs" in trigger:
        result["inputsProtected"] = True
    return result


def trigger_inputs(service, trigger):
    if "sealedInputs" in trigger:
        return service.decrypt(trigger["sealedInputs"])
    return trigger["inputs"]


def protect_inputs(service, trigger):
    if "inputs" in trigger:
        trigger["sealedInputs"] = service.encrypt(trigger.pop("inputs"))


def mailbox_plan(plan):
    return any({"mailbox", "directMailbox"} & step["pin"].keys() for step in flat_steps(plan).values())


class Triggers:
    """Trigger operations for one workspace's service."""

    def __init__(self, service, clock=now_utc):
        self.service = service
        self.clock = clock

    @property
    def workspace(self):
        return self.service.workspace

    def view(self, trigger):
        return view(trigger, self.workspace if self.service.shared_workspaces else None)

    @property
    def storage(self):
        return self.service.storage

    # Validation

    def target(self, conn, recipe, revision, reviewed):
        """The revision's record and write set, checking its approval as
        POST /runs does."""
        self.service.require_workflow(conn, recipe)
        record = self.service.revision(conn, recipe, revision)
        self.service.require_current_revision(conn, record)
        plan = record["lock"]["plan"]
        writes = write_set(plan)
        expected = approval_for(
            self.workspace, recipe, revision, record["lock"]["planDigest"]
        )
        if reviewed is not None and reviewed != expected:
            raise conflict("WRITE_APPROVAL_REQUIRED")
        if writes and reviewed is None:
            raise conflict("WRITE_APPROVAL_REQUIRED")
        return record, writes

    @staticmethod
    def check_inputs(plan, kind, inputs, webhook=None):
        if not isinstance(inputs, dict):
            raise Diagnostic("INVALID_INPUT", path="/inputs")
        if kind == "schedule":
            effective_inputs(plan, inputs)
            return
        properties = plan["inputs"].get("properties", {})
        for name in webhook["inputs"]:
            if name not in properties:
                raise Diagnostic("INVALID_INPUT", path=f"/webhook/inputs/{name}")
            if name in inputs:
                raise Diagnostic("INVALID_INPUT", path=f"/inputs/{name}")
        for name in inputs:
            if name not in properties:
                raise Diagnostic("INVALID_INPUT", path=f"/inputs/{name}")

    def schedule(self, config, after):
        if not isinstance(config, dict):
            raise invalid_schedule("A schedule has cron or dtstart and a timezone")
        if "cron" in config:
            if set(config) - {"cron", "timezone"}:
                raise invalid_schedule("A cron schedule cannot contain calendar fields")
            cron = Cron(config.get("cron"))
            tz = zone(config.get("timezone", "UTC"))
            return {
                "cron": cron.expression,
                "timezone": tz.key,
                "next": iso(cron.next_after(after, tz)),
            }
        try:
            calendar = CalendarSchedule.from_config(config)
            due = calendar.next_after(after - timedelta(microseconds=1))
        except CalendarError as exc:
            raise invalid_schedule(str(exc)) from None
        return {**calendar.config, "next": iso(due) if due else None}

    @staticmethod
    def schedule_config(schedule):
        return {key: value for key, value in schedule.items() if key != "next"}

    @staticmethod
    def next_due(schedule, after):
        if "cron" in schedule:
            return Cron(schedule["cron"]).next_after(after, zone(schedule["timezone"]))
        try:
            calendar = CalendarSchedule.from_config(Triggers.schedule_config(schedule))
            return calendar.next_after(after)
        except CalendarLimitError as exc:
            raise ScheduleLimit(str(exc)) from None
        except CalendarError as exc:
            raise invalid_schedule(str(exc)) from None

    @staticmethod
    def mcp_caller(token):
        from .service import MCPToken

        return isinstance(token, MCPToken)

    def readable(self, conn, token, verified):
        grant = self.service.caller(conn, token)
        if "read" not in grant["permissions"]:
            raise PermissionDenied
        if not verified and "administer" not in grant["permissions"]:
            raise conflict("HISTORY_UNVERIFIED")
        return grant

    # Operations

    def list(self, token):
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            grant = self.readable(conn, token, verified)
            rows = conn.execute(
                "SELECT record FROM triggers WHERE workspace_id=%s "
                "AND NOT (record ? 'deleted') ORDER BY created, id",
                (self.workspace,),
            ).fetchall()
            result = {"triggers": [self.view(row["record"]) for row in rows
                                   if mail_visible(row["record"], grant["actor"])]}
            if not verified:
                result["recoveryStatus"] = "unverified_snapshot"
            return result

    def get(self, token, trigger_id):
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            grant = self.readable(conn, token, verified)
            trigger = load(conn, self.workspace, trigger_id)
            if trigger is None or not mail_visible(trigger, grant["actor"]):
                raise conflict("TRIGGER_NOT_FOUND")
            return self.view(trigger)

    def unlocked(self, trigger_id):
        """The trigger as last committed, read without the workspace lock: only
        good for getting a check of its inputs done ahead of the lock."""
        with self.storage.connect() as conn:
            return load(conn, self.workspace, trigger_id)

    def declaration_body(self, token, recipe, revision, name):
        if not isinstance(name, str):
            raise Diagnostic("INVALID_TRIGGER")
        with self.storage.transaction(snapshot=True) as (conn, _, _):
            self.service.authorize(conn, token, "execute")
            record = self.service.revision(conn, recipe, revision)
            declaration = record["lock"]["plan"].get("triggers", {}).get(name)
        if not declaration:
            raise Diagnostic("INVALID_TRIGGER", path="/declaration")
        body = {"recipe": recipe, "revision": revision, "inputs": declaration["inputs"]}
        if declaration["kind"] == "schedule":
            body["schedule"] = declaration["schedule"]
        else:
            body["webhook"] = {"scheme": "workspace", "inputs": declaration["from_payload"]}
            if "delivery_header" in declaration:
                body["webhook"]["deliveryHeader"] = declaration["delivery_header"]
            if "rate_limit" in declaration:
                rate = declaration["rate_limit"]
                body["webhook"]["rateLimit"] = {
                    "requests": rate["requests"], "windowSeconds": rate["window_seconds"],
                }
        return body

    def create(self, token, body, *, mail_connection=None, _declaration=None):
        if not isinstance(body, dict):
            raise Diagnostic("INVALID_REQUEST")
        if "declaration" in body:
            if set(body) - {"recipe", "revision", "approval", "declaration"}:
                raise Diagnostic("INVALID_TRIGGER")
            name = body["declaration"]
            config = self.declaration_body(token, body.get("recipe"), body.get("revision"), name)
            config["approval"] = body.get("approval")
            return self.create(token, config, _declaration=name)
        kind = "webhook" if "webhook" in body else "schedule"
        allowed = {"recipe", "revision", "approval", "inputs", kind, "secret"}
        if set(body) - allowed or ("schedule" in body and "webhook" in body):
            raise Diagnostic("INVALID_TRIGGER")
        if (kind == "webhook" and self.mcp_caller(token)
                and (not isinstance(body["webhook"], dict)
                     or body["webhook"].get("scheme") != "workspace")):
            # A webhook's secret is shown once to a person; agents never see one.
            raise conflict("WEBHOOK_REQUIRES_CONSOLE")
        if "secret" in body and (
            kind != "webhook"
            or not isinstance(body["secret"], str)
            or not SECRET_ENV.fullmatch(body["secret"])
        ):
            raise Diagnostic("INVALID_WEBHOOK_SECRET")
        inputs = body.get("inputs", {})
        if kind == "schedule":
            self.service.check_ahead(
                body.get("recipe"), body.get("revision"), inputs, token
            )
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.service.authorize(conn, token, "execute")
            record, writes = self.target(
                conn, body.get("recipe"), body.get("revision"), body.get("approval")
            )
            plan = record["lock"]["plan"]
            trigger = {
                "id": "trg_" + new_id(),
                "recipe": body["recipe"],
                "revision": body["revision"],
                "kind": kind,
                "owner": actor,
                "state": "active",
                "inputs": inputs,
                "writes": writes,
                "approval": body.get("approval") if writes else None,
                "lastRun": None,
                "created": iso(self.clock()),
            }
            if _declaration is not None:
                duplicate = conn.execute(
                    "SELECT 1 FROM triggers WHERE workspace_id=%s AND record->>'recipe'=%s "
                    "AND record->>'declaration'=%s AND NOT (record ? 'deleted') LIMIT 1",
                    (self.workspace, body["recipe"], _declaration),
                ).fetchone()
                if duplicate:
                    raise conflict("INVALID_TRIGGER")
                trigger["declaration"] = _declaration
            if mail_connection is not None:
                trigger["mailConnection"] = mail_connection
            secret = None
            if kind == "schedule":
                self.check_inputs(plan, kind, inputs)
                trigger["schedule"] = self.schedule(body.get("schedule"), self.clock())
                if mail_connection is not None:
                    steps = list(flat_steps(plan).values())
                    if (len(steps) != 1 or steps[0]["tool"].split(".")[-1] != "send_email"
                            or steps[0]["pin"].get("connectionId") != mail_connection
                            or "directMailbox" not in steps[0]["pin"]):
                        raise conflict("MAIL_APPROVAL_INVALID")
                    self.service.check_pin(conn, steps[0])
                    trigger["mailAt"] = trigger["schedule"]["next"]
            else:
                webhook = check_webhook(body["webhook"])
                self.check_inputs(plan, kind, inputs, webhook)
                if webhook["scheme"] == "workspace":
                    if "secret" in body:
                        raise Diagnostic("INVALID_WEBHOOK", path="/secret")
                else:
                    secret = body.get("secret") or secrets.token_urlsafe(32)
                    webhook["secret"] = self.service.encrypt(secret)
                trigger["webhook"] = webhook
            if mailbox_plan(plan):
                protect_inputs(self.service, trigger)
            conn.execute(
                "INSERT INTO triggers(workspace_id,id,record) VALUES (%s,%s,%s)",
                (self.workspace, trigger["id"], Jsonb(trigger)),
            )
            self.storage.audit(
                conn, actor, "trigger-create", trigger=trigger["id"], kind=kind
            )
            result = self.view(trigger)
            if secret is not None and "secret" not in body:
                # Shown this once; only its encryption is stored.
                result["secret"] = secret
            return result

    def promote(self, token, trigger_id, body):
        if (not isinstance(body, dict) or set(body) - {"revision", "expectedRevision", "approval"}
                or not isinstance(body.get("revision"), str)
                or not isinstance(body.get("expectedRevision"), str)):
            raise Diagnostic("INVALID_REQUEST")
        current = self.unlocked(trigger_id)
        if current is None or not current.get("declaration"):
            raise conflict("TRIGGER_NOT_FOUND")
        config = self.declaration_body(token, current["recipe"], body["revision"], current["declaration"])
        config.pop("recipe")
        config["approval"] = body.get("approval")
        return self.update(token, trigger_id, config, _promotion=body["expectedRevision"])

    def update(self, token, trigger_id, body, *, _promotion=None):
        if not isinstance(body, dict) or not body or set(body) - {
            "paused",
            "revision",
            "approval",
            "inputs",
            "schedule",
            "webhook",
        }:
            raise Diagnostic("INVALID_REQUEST")
        if "paused" in body and not isinstance(body["paused"], bool):
            raise Diagnostic("INVALID_REQUEST")
        # A schedule's inputs are matched again only when they, or the revision
        # they are matched against, change: pausing one must not wait for that.
        rematches = bool({"inputs", "revision"} & body.keys())
        current = self.unlocked(trigger_id) if rematches else None
        if current is not None and "mailConnection" in current:
            with self.storage.transaction() as (conn, _, _):
                actor = self.service.authorize(conn, token, "execute")
            if not mail_visible(current, actor):
                raise conflict("TRIGGER_NOT_FOUND")
            raise conflict("ACCESS_DENIED")
        if current is not None and current["kind"] == "schedule":
            self.service.check_ahead(
                current["recipe"],
                body.get("revision", current["revision"]),
                body["inputs"] if "inputs" in body else trigger_inputs(self.service, current),
                token,
            )
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.service.authorize(conn, token, "execute")
            trigger = load(conn, self.workspace, trigger_id, lock=True)
            if trigger is None or not mail_visible(trigger, actor):
                raise conflict("TRIGGER_NOT_FOUND")
            if "mailConnection" in trigger:
                raise conflict("ACCESS_DENIED")
            if trigger.get("declaration") and {"revision", "inputs", "schedule", "webhook"} & body.keys():
                if _promotion is None or trigger["revision"] != _promotion:
                    raise conflict("INVALID_TRIGGER")
            if body.get("paused") is False:
                self.service.require_workflow(conn, trigger["recipe"])
            if "revision" in body and "sealedInputs" in trigger and "inputs" not in body:
                # A new revision could expose protected values through its outputs.
                raise Diagnostic("INVALID_INPUT", path="/inputs")
            changes = sorted(body)
            repoint = "revision" in body
            if "approval" in body and not repoint:
                raise Diagnostic("INVALID_REQUEST")
            revision = body.get("revision", trigger["revision"])
            if repoint:
                # Another revision needs its own approval, and the caller who
                # obtained it becomes the owner.
                record, writes = self.target(
                    conn, trigger["recipe"], revision, body.get("approval")
                )
                trigger.update(
                    revision=revision,
                    writes=writes,
                    approval=body.get("approval") if writes else None,
                    owner=actor,
                )
            else:
                record = self.service.revision(conn, trigger["recipe"], revision)
            plan = record["lock"]["plan"]
            if "webhook" in body:
                if trigger["kind"] != "webhook" or not isinstance(body["webhook"], dict):
                    raise Diagnostic("INVALID_TRIGGER")
                if ((trigger["webhook"]["scheme"] == "workspace")
                        != (body["webhook"].get("scheme") == "workspace")):
                    raise Diagnostic("INVALID_TRIGGER")
                secret = trigger["webhook"].get("secret")
                trigger["webhook"] = check_webhook(body["webhook"])
                if secret is not None:
                    trigger["webhook"]["secret"] = secret
            if "schedule" in body:
                if trigger["kind"] != "schedule":
                    raise Diagnostic("INVALID_TRIGGER")
                if body["schedule"] == {"migrateCron": True}:
                    trigger["schedule"] = migrate_cron(trigger["schedule"])
                else:
                    updated = self.schedule(body["schedule"], self.clock())
                    if self.schedule_config(updated) != self.schedule_config(trigger["schedule"]):
                        trigger["schedule"] = updated
            fixed_inputs = body["inputs"] if "inputs" in body else trigger_inputs(self.service, trigger)
            protected = "sealedInputs" in trigger or mailbox_plan(plan)
            if protected:
                trigger.pop("inputs", None)
                trigger["sealedInputs"] = self.service.encrypt(fixed_inputs)
            else:
                trigger["inputs"] = fixed_inputs
            if {"inputs", "schedule", "webhook"} & body.keys():
                # Each firing acts as the owner, so whoever changes what or
                # when it runs becomes the owner, as a re-point does.
                trigger["owner"] = actor
            if trigger["kind"] == "webhook" or rematches:
                try:
                    self.check_inputs(
                        plan, trigger["kind"], fixed_inputs, trigger.get("webhook")
                    )
                except Diagnostic as exc:
                    if protected and "inputs" not in body:
                        raise Diagnostic(exc.data["code"], exit_code=exc.exit_code) from None
                    raise
            resume = (repoint and _promotion is None) or body.get("paused") is False
            if body.get("paused") is True:
                pause(conn, self.workspace, trigger, "PAUSED_BY_CALLER", event=False)
            elif resume and trigger["state"] == "paused":
                trigger["state"] = "active"
                trigger.pop("pausedReason", None)
                trigger.pop("pausedAt", None)
                trigger.pop("drainRun", None)
                if trigger["kind"] == "schedule":
                    # Firings missed while paused are not made up.
                    trigger["schedule"] = self.schedule(
                        self.schedule_config(trigger["schedule"]),
                        self.clock(),
                    )
            save(conn, self.workspace, trigger)
            self.storage.audit(
                conn, actor, "trigger-update", trigger=trigger_id, changes=changes
            )
            return self.view(trigger)

    def delete(self, token, trigger_id):
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.service.authorize(conn, token, "execute")
            existing = load(conn, self.workspace, trigger_id)
            if existing is None or not mail_visible(existing, actor):
                raise conflict("TRIGGER_NOT_FOUND")
            if "mailConnection" in existing:
                raise conflict("ACCESS_DENIED")
            self.delete_record(conn, actor, trigger_id)
            return {"deleted": trigger_id}

    def delete_record(self, conn, actor, trigger_id):
        """Remove an authorized ordinary trigger under the workspace write lock."""
        # Nothing could resume a deleted trigger, or hold these runs back.
        queued = conn.execute(
            "SELECT record FROM runs WHERE workspace_id=%s AND record->>'trigger'=%s AND record->>'state'='queued' ORDER BY created",
            (self.workspace, trigger_id),
        ).fetchall()
        for row in queued:
            run = row["record"]
            self.service.finish_run(run, "cancelled", {"code": "TRIGGER_DELETED"})
            self.service.update_run(conn, run)
        conn.execute(
            "DELETE FROM firings WHERE workspace_id=%s AND trigger_id=%s",
            (self.workspace, trigger_id),
        )
        conn.execute(
            "DELETE FROM triggers WHERE workspace_id=%s AND id=%s",
            (self.workspace, trigger_id),
        )
        self.storage.audit(conn, actor, "trigger-delete", trigger=trigger_id)

    def delete_managed_record(self, conn, actor, trigger):
        """Remove a closed owned schedule, retaining the scope of its history."""
        if not mail_visible(trigger, actor) or not trigger.get("mailClosed"):
            raise conflict("WORKFLOW_IN_USE")
        tombstone = {key: trigger[key] for key in ("id", "owner", "mailConnection")}
        tombstone["deleted"] = True
        conn.execute("DELETE FROM firings WHERE workspace_id=%s AND trigger_id=%s",
                     (self.workspace, trigger["id"]))
        conn.execute("UPDATE triggers SET record=%s WHERE workspace_id=%s AND id=%s",
                     (Jsonb(tombstone), self.workspace, trigger["id"]))
        self.storage.audit(conn, actor, "trigger-delete", trigger=trigger["id"])

    def rotate_secret(self, token, trigger_id, secret=None):
        if self.mcp_caller(token):
            raise conflict("WEBHOOK_REQUIRES_CONSOLE")
        if secret is not None and (
            not isinstance(secret, str) or not SECRET_ENV.fullmatch(secret)
        ):
            raise Diagnostic("INVALID_WEBHOOK_SECRET")
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.service.authorize(conn, token, "execute")
            trigger = load(conn, self.workspace, trigger_id, lock=True)
            if trigger is None or not mail_visible(trigger, actor):
                raise conflict("TRIGGER_NOT_FOUND")
            if trigger["kind"] != "webhook" or trigger["webhook"]["scheme"] == "workspace":
                raise Diagnostic("INVALID_TRIGGER")
            chosen = secret or secrets.token_urlsafe(32)
            trigger["webhook"]["secret"] = self.service.encrypt(chosen)
            # Whoever knows the secret can start runs, which act as the owner.
            trigger["owner"] = actor
            save(conn, self.workspace, trigger)
            self.storage.audit(conn, actor, "trigger-secret", trigger=trigger_id)
            return {"trigger": trigger_id, **({} if secret else {"secret": chosen})}

    def map(self, token, trigger_id, body):
        """What a sample delivery would do, without starting a run."""
        if not isinstance(body, dict) or "delivery" not in body:
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            grant = self.readable(conn, token, verified)
            trigger = load(conn, self.workspace, trigger_id)
            if trigger is None or not mail_visible(trigger, grant["actor"]):
                raise conflict("TRIGGER_NOT_FOUND")
            if trigger["kind"] != "webhook":
                raise Diagnostic("INVALID_TRIGGER")
            record = self.service.revision(conn, trigger["recipe"], trigger["revision"])
        headers = body.get("headers") or {}
        if not isinstance(headers, dict):
            raise Diagnostic("INVALID_REQUEST")
        webhook = trigger["webhook"]
        matched, conditions, inputs, problem = evaluate(
            webhook, trigger_inputs(self.service, trigger), body["delivery"]
        )
        if problem is None:
            try:
                with caller_checks():
                    inputs = effective_inputs(record["lock"]["plan"], inputs)
            except Diagnostic as exc:
                if exc.data["code"] == "SERVICE_BUSY":
                    raise
                # Validation paths may contain keys from protected inputs.
                problem = {"code": exc.data["code"]} if "sealedInputs" in trigger else exc.data
        lowered = {key.lower(): value for key, value in headers.items()}
        named = webhook["deliveryHeader"]
        return {
            "matched": matched,
            "conditions": conditions,
            "inputs": inputs if problem is None and "sealedInputs" not in trigger else None,
            "diagnostics": [problem] if problem else [],
            "outcome": "not-matching"
            if not matched
            else "rejected"
            if problem
            else "started",
            # Without the named header, a delivery is identified by the
            # digest of its raw body, which a parsed sample doesn't have.
            "deliveryId": lowered.get(named.lower()) if named else None,
        }

    def firings(self, token, trigger_id, limit=50, before=None):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            grant = self.readable(conn, token, verified)
            trigger = load(conn, self.workspace, trigger_id)
            if trigger is None or not mail_visible(trigger, grant["actor"]):
                raise conflict("TRIGGER_NOT_FOUND")
            conditions = ["workspace_id=%s", "trigger_id=%s"]
            params = [self.workspace, trigger_id]
            if before is not None:
                anchor = conn.execute(
                    "SELECT created FROM firings WHERE workspace_id=%s AND trigger_id=%s AND key=%s",
                    (self.workspace, trigger_id, before),
                ).fetchone()
                if not anchor:
                    raise conflict("FIRING_NOT_FOUND")
                conditions.append("(created, key) < (%s, %s)")
                params.extend([anchor["created"], before])
            rows = conn.execute(
                "SELECT record FROM firings WHERE "
                + " AND ".join(conditions)
                + " ORDER BY created DESC, key DESC LIMIT %s",
                (*params, limit + 1),
            ).fetchall()
            return {
                "firings": [row["record"] for row in rows[:limit]],
                "next": rows[limit - 1]["record"]["key"] if len(rows) > limit else None,
            }

    # Firing

    def record(self, conn, trigger, key, outcome, code=None, run=None, **details):
        """Record a firing's outcome. A firing that started a run is final:
        a repeat returns it unchanged."""
        row = conn.execute(
            "SELECT record FROM firings WHERE workspace_id=%s AND trigger_id=%s AND key=%s FOR UPDATE",
            (self.workspace, trigger["id"], key),
        ).fetchone()
        if row and row["record"].get("run"):
            return row["record"]
        record = {
            "trigger": trigger["id"],
            "key": key,
            "kind": trigger["kind"],
            "received": iso(self.clock()),
            "revision": trigger["revision"],
            "outcome": outcome,
            "code": code,
            "run": run,
            "attempts": (row["record"].get("attempts", 1) + 1) if row else 1,
            **details,
        }
        conn.execute(
            """
            INSERT INTO firings(workspace_id,trigger_id,key,record) VALUES (%s,%s,%s,%s)
            ON CONFLICT (workspace_id,trigger_id,key)
            DO UPDATE SET record=excluded.record, created=clock_timestamp()
            """,
            (self.workspace, trigger["id"], key, Jsonb(record)),
        )
        return record

    def existing(self, conn, trigger, key):
        row = conn.execute(
            "SELECT record FROM firings WHERE workspace_id=%s AND trigger_id=%s AND key=%s",
            (self.workspace, trigger["id"], key),
        ).fetchone()
        return row["record"] if row and row["record"].get("run") else None

    def request_key(self, state, trigger, key):
        derived = hashlib.sha256(f"{trigger['id']}\n{key}".encode()).hexdigest()[:32]
        return state["committed"]["epoch"] + ":" + derived

    def start(self, conn, state, trigger, key, inputs, details):
        """Start the firing's run as the owner. Returns the firing record."""
        service = self.service
        if not service.grant_valid(conn, trigger["owner"]):
            pause(conn, self.workspace, trigger, "ACCESS_REVOKED")
            return self.record(
                conn, trigger, key, "refused", "ACCESS_REVOKED", **details
            )
        record = service.revision(conn, trigger["recipe"], trigger["revision"])
        try:
            service.executable(conn, record)
        except Diagnostic as exc:
            pause(conn, self.workspace, trigger, exc.data["code"])
            return self.record(conn, trigger, key, "refused", exc.data["code"], **details)
        try:
            effective_inputs(record["lock"]["plan"], inputs)
        except Diagnostic as exc:
            if exc.data["code"] == "SERVICE_BUSY":
                # Nothing is known about the inputs: leave the firing to be
                # tried again.
                raise
            return self.record(
                conn,
                trigger,
                key,
                "rejected",
                exc.data["code"],
                **({} if "sealedInputs" in trigger else {"path": exc.data.get("path")}),
                **details,
            )
        run = service.queue_run(
            conn,
            state,
            trigger["owner"],
            trigger["recipe"],
            trigger["revision"],
            inputs,
            trigger["writes"],
            trigger["approval"],
            self.request_key(state, trigger, key),
            origin={"trigger": trigger["id"], "firing": key},
        )
        trigger["lastRun"] = run["id"]
        save(conn, self.workspace, trigger)
        return self.record(conn, trigger, key, "started", run=run["id"], **details)

    def unfinished(self, conn, trigger):
        return conn.execute(
            "SELECT count(*) AS n FROM runs WHERE workspace_id=%s AND record->>'trigger'=%s AND record->>'state' IN ('queued','running')",
            (self.workspace, trigger["id"]),
        ).fetchone()["n"]

    def rate_retry(self, conn, trigger):
        """Seconds until another run can start, or None if within the limit.

        Called under the workspace write lock, which also protects queue_run
        and the firing insert. Only firings that started a run consume slots.
        The database clock and persisted timestamps are shared by API instances.
        """
        rate = trigger["webhook"].get("rateLimit")
        if rate is None:
            return None
        row = conn.execute(
            """WITH moment AS MATERIALIZED (SELECT clock_timestamp() AS t)
               SELECT greatest(1, ceil(extract(epoch FROM
                   (created + %s * interval '1 second' - t))))::int AS retry
               FROM firings CROSS JOIN moment
               WHERE workspace_id=%s AND trigger_id=%s
                 AND record->>'run' IS NOT NULL
                 AND created > t - %s * interval '1 second'
               ORDER BY created DESC OFFSET %s LIMIT 1""",
            (rate["windowSeconds"], self.workspace, trigger["id"],
             rate["windowSeconds"], rate["requests"] - 1),
        ).fetchone()
        return row["retry"] if row else None

    def due(self, conn, moment):
        rows = conn.execute(
            """
            SELECT id FROM triggers WHERE workspace_id=%s
              AND record->>'kind'='schedule' AND record->>'state'='active'
              AND (record->'schedule'->>'next')::timestamptz <= %s
            ORDER BY (record->'schedule'->>'next')::timestamptz, id
            """,
            (self.workspace, moment),
        ).fetchall()
        return [row["id"] for row in rows]

    def fire_due(self, moment=None, conn=None):
        """Fire every schedule due at `moment`. Returns the firings."""
        moment = moment or self.clock()
        if conn is None:
            with self.storage.connect() as own:
                ids = self.due(own, moment)
        else:
            ids = self.due(conn, moment)
        fired = []
        for trigger_id in ids:
            try:
                firing = self.fire_schedule(trigger_id, moment)
            except Diagnostic as exc:
                code = exc.data["code"]
                if code == "HISTORY_UNVERIFIED":
                    # Nothing is recorded until history is recovered. The
                    # due time will then have passed and count as missed.
                    break
                if code == "SERVICE_BUSY":
                    # Still due, so the next tick tries it again.
                    continue
                if not isinstance(exc, InvalidStoredSchedule):
                    raise
                # This trigger's own fault, such as a time zone the host no
                # longer has: pause it, so that the others still fire.
                self.pause_unschedulable(trigger_id, code, exc, moment)
                continue
            if firing is not None:
                fired.append(firing)
        return fired

    def pause_unschedulable(self, trigger_id, code, failure, moment):
        with self.storage.transaction(write=True) as (conn, _, _):
            trigger = load(conn, self.workspace, trigger_id, lock=True)
            if (trigger is None or trigger["kind"] != "schedule"
                    or trigger["state"] != "active"
                    or trigger.get("updated") != failure.updated
                    or trigger["schedule"] != failure.schedule):
                return
            schedule = trigger["schedule"]
            if schedule["next"] is None:
                return
            due = datetime.fromisoformat(schedule["next"])
            if due > moment:
                return
            try:
                self.next_due(schedule, max(due, moment))
            except ScheduleLimit:
                # The current firing can still be handled by fire_schedule.
                return
            except Diagnostic as exc:
                if exc.data["code"] != "INVALID_SCHEDULE":
                    raise
                pause(conn, self.workspace, trigger, code)

    def fire_schedule(self, trigger_id, moment):
        current = self.unlocked(trigger_id)
        if current is not None and current["state"] == "active":
            self.service.check_ahead(
                current["recipe"], current["revision"], trigger_inputs(self.service, current)
            )
        with self.storage.transaction(write=True) as (conn, state, _):
            trigger = load(conn, self.workspace, trigger_id, lock=True)
            if trigger is None or trigger["state"] != "active":
                return None
            schedule = trigger["schedule"]
            if schedule["next"] is None:
                return None
            due = datetime.fromisoformat(schedule["next"])
            if due > moment:
                return None
            limited = False
            try:
                following = self.next_due(schedule, max(due, moment))
            except ScheduleLimit:
                # The stored due time remains valid even when we cannot find
                # its successor within the bounded calendar evaluation.
                following = None
                limited = True
            except Diagnostic as exc:
                if exc.data["code"] != "INVALID_SCHEDULE":
                    raise
                raise InvalidStoredSchedule(trigger, exc) from None
            schedule["next"] = iso(following) if following else None
            key = "at:" + iso(due)
            details = {"due": iso(due)}
            existing = self.existing(conn, trigger, key)
            if existing:
                firing = existing
            elif moment - due > GRACE:
                firing = self.record(conn, trigger, key, "skipped", "MISSED", **details)
            elif state["paused"]:
                firing = self.record(
                    conn, trigger, key, "skipped", "WORKSPACE_PAUSED", **details
                )
            elif self.unfinished(conn, trigger):
                firing = self.record(
                    conn, trigger, key, "skipped", "PREVIOUS_RUN_UNFINISHED", **details
                )
            else:
                firing = self.start(
                    conn, state, trigger, key, dict(trigger_inputs(self.service, trigger)), details
                )
            if limited and trigger["state"] == "active":
                pause(conn, self.workspace, trigger, "INVALID_SCHEDULE")
                if firing["outcome"] == "started":
                    # Permit precisely this accepted run to reach the worker.
                    # A subsequent explicit pause revokes the permission.
                    trigger["drainRun"] = firing["run"]
            save(conn, self.workspace, trigger)
            return firing

    def verify_delivery(self, conn, webhook, headers, body):
        if webhook["scheme"] != "workspace":
            return verified(webhook, self.service.decrypt(webhook["secret"]), headers, body)
        from .service import token_hash

        authorization = header(headers, "Authorization") or ""
        if not authorization.startswith("Bearer ") or not authorization[7:]:
            return False
        row = conn.execute(
            """SELECT g.permissions, k.permissions AS key_permissions
               FROM api_keys k JOIN grants g USING (workspace_id, actor)
               WHERE k.workspace_id=%s AND k.token_hash=%s AND k.revoked IS NULL""",
            (self.workspace, token_hash(authorization[7:])),
        ).fetchone()
        return bool(row and "execute" in self.service.key_permissions(row))

    def deliver_named(self, recipe, declaration, headers, body):
        """Resolve a declared webhook in this workspace, then use normal delivery."""
        if (not isinstance(recipe, str) or not RECIPE_NAME.fullmatch(recipe)
                or not isinstance(declaration, str)
                or not DECLARATION_NAME.fullmatch(declaration)):
            raise HookRefused(404)
        with self.storage.connect() as conn:
            rows = conn.execute(
                "SELECT id FROM triggers WHERE workspace_id=%s "
                "AND record->>'recipe'=%s AND record->>'declaration'=%s "
                "AND record->>'kind'='webhook' AND NOT (record ? 'deleted') LIMIT 2",
                (self.workspace, recipe, declaration),
            ).fetchall()
        # A concurrent deletion cannot redirect this delivery to a replacement:
        # deliver() checks the resolved ID again before accepting the request.
        if len(rows) != 1:
            raise HookRefused(404)
        return self.deliver(rows[0]["id"], headers, body)

    def deliver(self, trigger_id, headers, body):
        """Handle POST /hooks/{trigger_id}. Returns (status, data). Raises
        HookRefused when the delivery isn't verified."""
        if not isinstance(trigger_id, str) or not TRIGGER_ID.fullmatch(trigger_id):
            raise HookRefused(404)
        with self.storage.connect() as conn:
            row = conn.execute(
                "SELECT record FROM triggers WHERE workspace_id=%s AND id=%s",
                (self.workspace, trigger_id),
            ).fetchone()
            if row is None or row["record"].get("kind") != "webhook":
                raise HookRefused(404)
            webhook = row["record"]["webhook"]
            if not self.verify_delivery(conn, webhook, headers, body):
                raise HookRefused(401, "invalid_token" if webhook["scheme"] == "workspace" else "invalid_signature")
        try:
            delivery = parse_json(body)
        except ValueError:
            delivery = None
        identifier = delivery_id(webhook, headers, body)
        key = "delivery:" + identifier
        details = {"delivery": identifier}
        current = row["record"]
        try:
            if delivery is not None and current["state"] == "active":
                matched, _, inputs, problem = evaluate(
                    webhook, trigger_inputs(self.service, current), delivery
                )
                if matched and problem is None:
                    self.service.check_ahead(
                        current["recipe"], current["revision"], inputs
                    )
            with self.storage.transaction(write=True) as (conn, state, _):
                trigger = load(conn, self.workspace, trigger_id, lock=True)
                if trigger is None:
                    raise HookRefused(404)
                if not self.verify_delivery(conn, trigger["webhook"], headers, body):
                    raise HookRefused(401, "invalid_token" if trigger["webhook"]["scheme"] == "workspace" else "invalid_signature")
                existing = self.existing(conn, trigger, key)
                if existing:
                    return 200, existing
                if delivery is None:
                    firing = self.record(
                        conn, trigger, key, "rejected", "INVALID_DELIVERY", **details
                    )
                    return 400, firing
                if state["paused"]:
                    self.record(
                        conn, trigger, key, "refused", "WORKSPACE_PAUSED", **details
                    )
                    return 503, None
                if trigger["state"] != "active":
                    firing = self.record(
                        conn, trigger, key, "paused", trigger.get("pausedReason"), **details
                    )
                    return 503, firing
                matched, _, inputs, problem = evaluate(
                    trigger["webhook"], trigger_inputs(self.service, trigger), delivery
                )
                if not matched:
                    firing = self.record(conn, trigger, key, "not-matching", **details)
                    return 202, firing
                if problem is not None:
                    firing = self.record(
                        conn,
                        trigger,
                        key,
                        "rejected",
                        problem["code"],
                        pointer=problem["pointer"],
                        **details,
                    )
                    return 422, firing
                retry = self.rate_retry(conn, trigger)
                if retry is not None:
                    firing = self.record(
                        conn, trigger, key, "refused", "WEBHOOK_RATE_LIMITED",
                        retryAfter=retry, **details,
                    )
                    return 429, firing
                if self.unfinished(conn, trigger) >= trigger["webhook"]["queueLimit"]:
                    firing = self.record(
                        conn, trigger, key, "refused", "QUEUE_FULL", **details
                    )
                    return 429, firing
                firing = self.start(conn, state, trigger, key, inputs, details)
                status = {"started": 202, "rejected": 422}.get(firing["outcome"], 503)
                return status, firing
        except Diagnostic as exc:
            # The sender delivers again later.
            if exc.data["code"] in ("HISTORY_UNVERIFIED", "SERVICE_BUSY"):
                return 503, None
            raise


class HookRefused(Exception):
    def __init__(self, status, reason=None):
        super().__init__(status)
        self.status = status
        self.reason = reason or ("not_found" if status == 404 else "invalid_signature")


class ScheduleOwner:
    """Serialize scheduled firings with a workspace PostgreSQL advisory lock.

    A replacement Beat instance can acquire the lock when the connection ends.
    """

    def __init__(self, service, clock=None):
        self.service = service
        self.clock = clock or now_utc
        self.conn = None

    def leader(self):
        if self.conn is not None:
            try:
                self.conn.execute("SELECT 1")
                return True
            except Exception:
                self.close()
        conn = self.service.storage.connect()
        conn.autocommit = True
        held = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS held",
            ("orcheo-scheduler:" + self.service.workspace,),
        ).fetchone()["held"]
        if not held:
            conn.close()
            return False
        self.conn = conn
        return True

    def tick(self):
        if not self.leader():
            return []
        moment = self.clock()
        self.service.reminders.fire_due(moment)
        return self.service.triggers.fire_due(moment, conn=self.conn)

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None
