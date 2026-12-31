"""Authenticated agent mailbox operations and private one-off send schedules."""
from __future__ import annotations

import hmac
import re
from datetime import datetime, timedelta, timezone

from . import github_pr, stalwart
from .compiler import flat_steps
from .core import Diagnostic, canonical, conflict
from .mail_contracts import MutationUncertain, Refused, TOOLS
from .remote import fingerprint
from .triggers import iso, load, now_utc, pause

KEY = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")


def invalid():
    return conflict("MAIL_APPROVAL_INVALID")


def signature(service, value):
    return hmac.digest(service.lock_key, canonical(["agent-mail-v1", value]), "sha256").hex()


def permissions(service, conn, token, write=False):
    actor = service.authorize(conn, token, "read")
    if write:
        service.authorize(conn, token, "execute")
    return actor


def connection(service, conn, id, operation):
    record = service.remotes.remote(conn, id)
    if (not record.get("enabled") or "directMailbox" not in record
            or not record.get("stalwartSubject")):
        raise conflict("MAILBOX_BINDING_INVALID", reason="mismatch")
    p = stalwart.checked(record, service.workspace)
    if operation not in p["operations"] or github_pr.oauth_disabled(record, record["package"] + "." + operation):
        raise conflict("ACCESS_DENIED")
    return record


def discover(service, token):
    with service.storage.transaction() as (conn, _, _):
        permissions(service, conn, token)
        can_write = "execute" in service.caller(conn, token)["permissions"]
        rows = conn.execute(
            "SELECT n.record FROM connections n JOIN remote_credentials c "
            "ON c.workspace_id=n.workspace_id AND c.connection_id=n.id "
            "WHERE n.workspace_id=%s AND c.status='active'", (service.workspace,)
        ).fetchall()
        found = []
        scheduled = False
        for row in rows:
            record = row["record"]
            if not record.get("enabled") or "directMailbox" not in record or not record.get("stalwartSubject"):
                continue
            try:
                p = stalwart.checked(record, service.workspace)
            except Diagnostic:
                continue
            if ("send_email" in p["operations"]
                    and not github_pr.oauth_disabled(record, record["package"] + ".send_email")):
                scheduled = True
            operations = [op for op in p["operations"] if not github_pr.oauth_disabled(record, record["package"] + "." + op)
                          and (can_write or TOOLS[op][1])]
            if operations:
                found.append({"connection": record["id"], "operations": operations})
        return {"mailboxes": found, "scheduled": scheduled}


def prepare(service, record, operation, args):
    session = service.remotes.session(record)
    qualified = record["package"] + "." + operation
    try:
        tool = session.tools[operation]
        session.prepare({qualified: fingerprint(tool)}, {qualified: args})
        return session, qualified
    except BaseException:
        session.close()
        raise


def call(service, token, operation, body):
    if operation not in TOOLS or not isinstance(body, dict) or set(body) - {
        "connection", "arguments", "requestKey", "approval", "preview", "schedule"
    }:
        raise invalid()
    args = body.get("arguments")
    write = not TOOLS[operation][1]
    if not write and set(body) - {"connection", "arguments"}:
        raise invalid()
    if write and (not isinstance(body.get("requestKey"), str) or not KEY.fullmatch(body["requestKey"])):
        raise invalid()
    if type(body.get("preview", False)) is not bool:
        raise invalid()
    if "schedule" in body and operation != "send_email":
        raise invalid()
    with service.storage.transaction() as (conn, _, _):
        actor = permissions(service, conn, token, write)
        record = connection(service, conn, body.get("connection"), operation)
    session, qualified = prepare(service, record, operation, args)
    try:
        with service.storage.transaction() as (conn, _, _):
            current_actor = permissions(service, conn, token, write)
            current = connection(service, conn, record["id"], operation)
            if (current_actor != actor or current["policyVersion"] != record["policyVersion"]
                    or current["directMailbox"] != record["directMailbox"]):
                raise invalid()
        if not write:
            return session.call_result(session.send_call(qualified, args), qualified)
        key = body["requestKey"]
        base = [service.workspace, actor, record["id"], record["directMailbox"], record["policyVersion"], operation, args,
                key, body.get("schedule")]
        if body.get("preview"):
            try:
                recipients = session.provider().approval_recipients(session.grant(), operation, args)
            except Refused:
                raise invalid() from None
            if "schedule" in body:
                validate_schedule(service, token, record, args, body["schedule"])
            return {"recipients": recipients, "approval": {
                "recipients": recipients, "signature": signature(service, [base, recipients])
            }}
        approval = body.get("approval")
        if (not isinstance(approval, dict) or set(approval) != {"recipients", "signature"}
                or not isinstance(approval["recipients"], list)
                or not isinstance(approval["signature"], str)
                or not hmac.compare_digest(approval["signature"],
                     signature(service, [base, approval["recipients"]]))):
            raise invalid()
        fp = signature(service, [base, approval])
        scope = (service.workspace, record["directMailbox"]["mailboxId"], "direct:" + operation, key)
        if "schedule" in body:
            # An identical retry remains readable after the scheduled time.
            with service.storage.transaction() as (conn, _, _):
                old = conn.execute("SELECT fingerprint,result FROM stalwart_claims WHERE workspace_id=%s "
                                   "AND mailbox_id=%s AND operation=%s AND key=%s", scope).fetchone()
            if old:
                if old["fingerprint"] != fp:
                    raise conflict("MAIL_REQUEST_CONFLICT")
                if old["result"] is None:
                    raise conflict("MAIL_WRITE_UNKNOWN")
                return service.decrypt(old["result"])
            validate_schedule(service, token, record, args, body["schedule"])
        session.admit_write()
        with service.storage.transaction(write=True, execution=True) as (conn, _, _):
            permissions(service, conn, token, True)
            current = connection(service, conn, record["id"], operation)
            if (current.get("directMailbox") != record["directMailbox"]
                    or current["policyVersion"] != record["policyVersion"]):
                raise invalid()
            claimed = conn.execute(
                "INSERT INTO stalwart_claims VALUES (%s,%s,%s,%s,%s,NULL) "
                "ON CONFLICT DO NOTHING RETURNING key", (*scope, fp)
            ).fetchone()
            if not claimed:
                old = conn.execute("SELECT fingerprint,result FROM stalwart_claims WHERE workspace_id=%s "
                                   "AND mailbox_id=%s AND operation=%s AND key=%s", scope).fetchone()
                if not old or old["fingerprint"] != fp:
                    raise conflict("MAIL_REQUEST_CONFLICT")
                if old["result"] is None:
                    raise conflict("MAIL_WRITE_UNKNOWN")
                return service.decrypt(old["result"])
        try:
            if "schedule" in body:
                result = create_schedule(service, token, record, args, body["schedule"])
            else:
                result = session.call_result(session.send_call(qualified, args), qualified,
                                             approved_recipients=approval["recipients"])
        except MutationUncertain as exc:
            result = {"status": "partial", "items": exc.items}
        except Exception:
            # The claim is deliberately retained. Never dispatch again on an
            # uncertain result, including a process crash after provider I/O.
            raise conflict("MAIL_WRITE_UNKNOWN") from None
        with service.storage.transaction(write=True) as (conn, _, _):
            conn.execute("UPDATE stalwart_claims SET result=%s WHERE workspace_id=%s "
                         "AND mailbox_id=%s AND operation=%s AND key=%s",
                         (service.encrypt(result), *scope))
        return result
    finally:
        session.close()


def validate_schedule(service, token, record, args, schedule):
    if not isinstance(schedule, dict) or set(schedule) != {"recipe", "revision", "inputs", "approval", "at"}:
        raise invalid()
    try:
        at = datetime.fromisoformat(schedule["at"])
        now = now_utc()
        if at.tzinfo is None or not now < at <= now + timedelta(days=30) or at.microsecond:
            raise ValueError()
    except (ValueError, TypeError):
        raise invalid() from None
    preview = service.preview_revision(token, schedule["recipe"], schedule["revision"], schedule["inputs"])
    calls = preview["calls"]
    if (len(calls) != 1 or "path" in calls[0] or calls[0]["tool"] != record["package"] + ".send_email"
            or calls[0]["pin"].get("connectionId") != record["id"]
            or "directMailbox" not in calls[0]["pin"] or calls[0]["args"] != args
            or preview.get("approval") != schedule["approval"] or not preview["readiness"]["executable"]):
        raise invalid()
    return at.astimezone(timezone.utc)


def create_schedule(service, token, record, args, schedule):
    at = validate_schedule(service, token, record, args, schedule)
    result = service.triggers.create(token, {
        "recipe": schedule["recipe"], "revision": schedule["revision"],
        "inputs": schedule["inputs"], "approval": schedule["approval"],
        "schedule": {"dtstart": at.replace(tzinfo=None).isoformat(), "timezone": "UTC"},
    }, mail_connection=record["id"])
    return {"id": result["id"], "status": "pending", "at": iso(at)}


def matching_send(service, conn, trigger):
    if trigger.get("kind") != "schedule" or not trigger.get("mailConnection"):
        return False
    plan = service.revision(conn, trigger["recipe"], trigger["revision"])["lock"]["plan"]
    steps = list(flat_steps(plan).values())
    return (len(steps) == 1 and steps[0]["tool"].endswith(".send_email")
            and steps[0]["pin"].get("connectionId") == trigger["mailConnection"]
            and "directMailbox" in steps[0]["pin"])


def schedule_status(service, conn, trigger):
    run_id = trigger.get("lastRun")
    if run_id:
        run = service.run_record(conn, run_id)
        state = run["state"]
        status = "queued" if state == "queued" else (
            "cancelled" if state == "cancelled" else "dispatched_or_unknown")
    elif trigger["state"] == "paused":
        status = "cancelled" if trigger.get("pausedReason") == "PAUSED_BY_CALLER" else "failed_or_skipped"
    else:
        status = "pending" if trigger["schedule"].get("next") else "missed_or_skipped"
    return {"id": trigger["id"], "connection": trigger["mailConnection"], "status": status,
            "at": trigger.get("mailAt"), "run": run_id}


def list_scheduled(service, token):
    with service.storage.transaction() as (conn, _, _):
        actor = permissions(service, conn, token)
        rows = conn.execute("SELECT record FROM triggers WHERE workspace_id=%s "
                            "AND record->>'owner'=%s AND record ? 'mailConnection' "
                            "AND NOT (record ? 'deleted') ORDER BY created,id",
                            (service.workspace, actor)).fetchall()
        items = []
        for row in rows:
            trigger = row["record"]
            if matching_send(service, conn, trigger):
                items.append(schedule_status(service, conn, trigger))
        return {"scheduled": items}


def cancel_scheduled(service, token, id, preview=False, approval=None, remove=False):
    if type(remove) is not bool:
        raise Diagnostic("INVALID_REQUEST")
    if not isinstance(id, str) or not re.fullmatch(r"trg_[0-9a-f]{32}", id):
        raise conflict("TRIGGER_NOT_FOUND")
    with service.storage.transaction(write=not preview) as (conn, _, _):
        actor = permissions(service, conn, token, True)
        trigger = load(conn, service.workspace, id, lock=not preview)
        if not trigger or trigger["owner"] != actor or not matching_send(service, conn, trigger):
            raise conflict("TRIGGER_NOT_FOUND")
        # Closing a local schedule does not dispatch mail and must also work
        # after its connection has been disabled or removed.
        intent = ["cancel", service.workspace, actor, id, trigger["mailConnection"]]
        expected = signature(service, intent + (["remove"] if remove else []))
        if preview:
            return {**schedule_status(service, conn, trigger), "approval": expected,
                    **({"remove": True} if remove else {})}
        if not isinstance(approval, str) or not hmac.compare_digest(approval, expected):
            raise invalid()
        def result():
            status = schedule_status(service, conn, trigger)
            if remove and trigger.get("mailClosed"):
                service.triggers.delete_managed_record(conn, actor, trigger)
                status["removed"] = True
            return status

        if trigger.get("mailClosed"):
            return result()
        if trigger.get("lastRun"):
            run = service.run_record(conn, trigger["lastRun"])
            if run["state"] == "queued":
                service.finish_run(run, "cancelled", {"code": "TRIGGER_DELETED"})
                service.update_run(conn, run)
            elif run["state"] == "running":
                return schedule_status(service, conn, trigger)
        pause(conn, service.workspace, trigger, "PAUSED_BY_CALLER", event=False)
        trigger["mailClosed"] = True
        from .triggers import save
        save(conn, service.workspace, trigger)
        service.storage.audit(conn, actor, "mail-schedule-cancel", trigger=id)
        return result()
