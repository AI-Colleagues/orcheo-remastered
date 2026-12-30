"""Durable, metadata-only INBOX arrivals for direct Stalwart connections.

Provider I/O runs after a lease commits and before the checkpoint transaction.
The lease and connection binding fence late or concurrent pollers.
"""
from __future__ import annotations

from datetime import timedelta

from . import github_pr, stalwart
from .core import Diagnostic, canonical, new_id
from .mail_provider import AuthenticationRejected, UID_WINDOW, ok
from .remote import fingerprint
from .triggers import iso

POLL_SECONDS = 15 * 60
LEASE_SECONDS = 15 * 60
RETRY_SECONDS = 60
WINDOWS_PER_POLL = 10
CHANNEL = "orcheo_mail_arrivals"


def next_poll_at(due, now):
    """Keep the scan on its minute slot, skipping missed periods after downtime.

    Beat scans once per minute. Rounding the original deadline down prevents
    provider latency from pushing each subsequent scan into the next minute.
    """
    slot = due.replace(second=0, microsecond=0)
    period = timedelta(seconds=POLL_SECONDS)
    return slot + (max(0, (now - slot) // period) + 1) * period

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_arrival_cursors (
    workspace_id text REFERENCES workspaces, connection_id text,
    enrollment text NOT NULL, uidvalidity bigint, last_uid bigint,
    next_poll timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_id text, lease_until timestamptz, failures integer NOT NULL DEFAULT 0,
    PRIMARY KEY(workspace_id, connection_id)
);
CREATE TABLE IF NOT EXISTS mail_arrivals (
    workspace_id text REFERENCES workspaces, sequence bigserial,
    connection_id text NOT NULL, enrollment text NOT NULL,
    uidvalidity bigint NOT NULL, uid bigint NOT NULL,
    observed timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id,sequence),
    UNIQUE(workspace_id,connection_id,enrollment,uidvalidity,uid)
);
CREATE INDEX IF NOT EXISTS mail_arrivals_connection
    ON mail_arrivals(workspace_id,connection_id,enrollment,sequence);
"""


def eligible(record, workspace):
    """Apply the same current mailbox authority to polling and reading."""
    if (not record.get("enabled") or record.get("removed")
            or not record.get("stalwartSubject") or "directMailbox" not in record):
        return False
    try:
        profile = stalwart.checked(record, workspace)
    except Diagnostic:
        return False
    return ("search_emails" in profile["operations"] and not github_pr.oauth_disabled(
        record, record["package"] + ".search_emails"))


def scan(provider, client, checkpoint):
    """Read UIDs only. UIDNEXT bounds each scan even as new mail arrives.

    A new UIDVALIDITY starts at the current end without announcing existing
    mail. Advance through empty ranges too, including expunged messages.
    """
    generation = int(provider.select(client, "INBOX", readonly=True))
    high = provider.uid_ceiling(client)
    if not 1 <= generation <= 4294967295 or not 0 <= high <= 4294967295:
        raise ValueError("Invalid mailbox counters")
    if checkpoint is None or checkpoint[0] != generation:
        return generation, high, [], False
    last = checkpoint[1]
    if last is None or not 0 <= last <= high:
        raise ValueError("Invalid mailbox checkpoint")
    arrivals = []
    for _ in range(WINDOWS_PER_POLL):
        if last >= high:
            break
        end = min(last + UID_WINDOW, high)
        data = ok(client.uid("SEARCH", None, "ALL", "UID", f"{last + 1}:{end}"))
        raw = data[0] or b""
        if not isinstance(raw, bytes) or len(raw) > UID_WINDOW * 11:
            raise ValueError("Invalid UID search")
        values = raw.split()
        if any(not uid.isdigit() or not last < int(uid) <= end for uid in values):
            raise ValueError("Invalid UID search")
        arrivals.extend(sorted({int(uid) for uid in values}))
        last = end
    return generation, last, arrivals, last < high


class MailArrivals:
    def __init__(self, service):
        self.service = service
        self.storage = service.storage
        self.workspace = service.workspace

    def records(self, conn, *, connection_id=None, due=False):
        query = """SELECT n.record,c.sealed FROM connections n JOIN remote_credentials c
                   ON c.workspace_id=n.workspace_id AND c.connection_id=n.id"""
        if due:
            query += """ LEFT JOIN mail_arrival_cursors a
                         ON a.workspace_id=n.workspace_id AND a.connection_id=n.id"""
        query += " WHERE n.workspace_id=%s AND c.status='active'"
        params = [self.workspace]
        if connection_id is not None:
            query += " AND n.id=%s"
            params.append(connection_id)
        if due:
            query += """ AND (a.connection_id IS NULL
                         OR a.enrollment IS DISTINCT FROM n.record->'directMailbox'->>'enrollment'
                         OR (a.next_poll <= clock_timestamp()
                             AND (a.lease_until IS NULL OR a.lease_until <= clock_timestamp())))"""
        rows = conn.execute(query + " ORDER BY n.id", params).fetchall()
        found = []
        for row in rows:
            record = row["record"]
            if not eligible(record, self.workspace):
                continue
            value = self.service.remotes.readable(row["sealed"])
            if (value is not None
                    and value.get("_signInGeneration") == record.get("signInGeneration")
                    and stalwart.credential_matches(record, value)):
                found.append(record)
        return found

    def claim(self, record):
        """Reserve a due scan. A crash leaves a bounded, reclaimable lease."""
        enrollment = record["directMailbox"]["enrollment"]
        with self.storage.transaction(write=True) as (conn, _, _):
            current = next(iter(self.records(conn, connection_id=record["id"])), None)
            if not current or current["directMailbox"] != record["directMailbox"]:
                return None
            conn.execute(
                """INSERT INTO mail_arrival_cursors(workspace_id,connection_id,enrollment)
                   VALUES (%s,%s,%s) ON CONFLICT(workspace_id,connection_id) DO UPDATE
                   SET enrollment=excluded.enrollment,uidvalidity=NULL,last_uid=NULL,
                       next_poll=clock_timestamp(),lease_id=NULL,lease_until=NULL,failures=0
                   WHERE mail_arrival_cursors.enrollment <> excluded.enrollment""",
                (self.workspace, record["id"], enrollment),
            )
            lease = new_id()
            row = conn.execute(
                """UPDATE mail_arrival_cursors SET lease_id=%s,
                     lease_until=clock_timestamp() + %s * interval '1 second'
                   WHERE workspace_id=%s AND connection_id=%s AND enrollment=%s
                     AND next_poll <= clock_timestamp()
                     AND (lease_until IS NULL OR lease_until <= clock_timestamp())
                   RETURNING uidvalidity,last_uid""",
                (lease, LEASE_SECONDS, self.workspace, record["id"], enrollment),
            ).fetchone()
            if not row:
                return None
            checkpoint = ((row["uidvalidity"], row["last_uid"])
                          if row["uidvalidity"] is not None else None)
            return lease, checkpoint

    def finish(self, record, lease, result=None):
        """Commit event insertion and cursor advancement under the same fence."""
        enrollment = record["directMailbox"]["enrollment"]
        with self.storage.transaction(write=True) as (conn, _, _):
            row = conn.execute(
                """SELECT failures,next_poll,clock_timestamp() AS now FROM mail_arrival_cursors WHERE workspace_id=%s
                   AND connection_id=%s AND enrollment=%s AND lease_id=%s
                   AND lease_until > clock_timestamp()""",
                (self.workspace, record["id"], enrollment, lease),
            ).fetchone()
            if not row:
                return
            current = next(iter(self.records(conn, connection_id=record["id"])), None)
            if not current or current["directMailbox"] != record["directMailbox"]:
                # Disconnected or replaced while the provider was being read.
                conn.execute(
                    """UPDATE mail_arrival_cursors SET lease_id=NULL,lease_until=NULL
                       WHERE workspace_id=%s AND connection_id=%s AND lease_id=%s""",
                    (self.workspace, record["id"], lease),
                )
                return
            scope = (self.workspace, record["id"], enrollment, lease)
            if result is None:
                failures = min(row["failures"] + 1, 10)
                delay = min(RETRY_SECONDS * 2 ** (failures - 1), POLL_SECONDS)
                conn.execute(
                    """UPDATE mail_arrival_cursors SET failures=%s,lease_id=NULL,lease_until=NULL,
                       next_poll=clock_timestamp() + %s * interval '1 second'
                       WHERE workspace_id=%s AND connection_id=%s AND enrollment=%s AND lease_id=%s""",
                    (failures, delay, *scope),
                )
                return
            generation, last, uids, more = result
            inserted = 0
            if uids:
                inserted = conn.execute(
                    """INSERT INTO mail_arrivals(workspace_id,connection_id,enrollment,uidvalidity,uid)
                       SELECT %s,%s,%s,%s,uid FROM unnest(%s::bigint[]) AS uid
                       ON CONFLICT DO NOTHING""",
                    (self.workspace, record["id"], enrollment, generation, uids),
                ).rowcount
            deadline = (row["now"] + timedelta(seconds=RETRY_SECONDS) if more
                        else next_poll_at(row["next_poll"], row["now"]))
            conn.execute(
                """UPDATE mail_arrival_cursors SET uidvalidity=%s,last_uid=%s,failures=0,
                     lease_id=NULL,lease_until=NULL,
                     next_poll=%s
                   WHERE workspace_id=%s AND connection_id=%s AND enrollment=%s AND lease_id=%s""",
                (generation, last, deadline, *scope),
            )
            if inserted:
                conn.execute("SELECT pg_notify(%s, '')", (CHANNEL,))

    def poll(self):
        with self.storage.transaction() as (conn, _, _):
            records = self.records(conn, due=True)
        for record in records:
            claim = self.claim(record)
            if claim is None:
                continue
            lease, checkpoint = claim
            session = None
            result = None
            try:
                # The existing direct session refreshes credentials and holds
                # the disconnect fence, without holding a workspace transaction.
                session = self.service.remotes.session(record, lifetime=LEASE_SECONDS)
                name = "search_emails"
                qualified = record["package"] + "." + name
                session.prepare({qualified: fingerprint(session.tools[name])})
                provider = session.provider()
                with provider.imap(provider.config(session.grant())["imap"], search=True) as client:
                    result = scan(provider, client, checkpoint)
            except AuthenticationRejected:
                if session is not None and getattr(session, "version_used", None):
                    self.service.remotes.mark_required(record["id"], session.version_used)
            except Exception:
                # Provider messages and credentials must never be recorded.
                pass
            finally:
                try:
                    self.finish(record, lease, result)
                finally:
                    if session is not None:
                        session.close()

    def visible(self, conn):
        return {(r["id"], r["directMailbox"]["enrollment"]) for r in self.records(conn)}

    def marker(self, token):
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "read")
            visible = self.visible(conn)
            connections = sorted(visible)
            rows = conn.execute(
                """SELECT p.connection_id,p.enrollment,
                     (SELECT max(a.sequence) FROM mail_arrivals a
                      WHERE a.workspace_id=%s AND a.connection_id=p.connection_id
                        AND a.enrollment=p.enrollment) AS last
                   FROM unnest(%s::text[],%s::text[]) AS p(connection_id,enrollment)
                   ORDER BY p.connection_id,p.enrollment""",
                (self.workspace, [c[0] for c in connections], [c[1] for c in connections]),
            ).fetchall()
            values = [(r["connection_id"], r["enrollment"], r["last"])
                      for r in rows if r["last"] is not None]
            import hmac
            return hmac.digest(self.service.lock_key, canonical(["mail-marker", self.workspace, values]),
                               "sha256").hex()

    def list(self, token, limit=50, after=None):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction() as (conn, state, _):
            self.service.authorize(conn, token, "read")
            epoch = state["committed"]["epoch"]
            start = 0
            if after is not None:
                try:
                    value = self.service.decrypt(after)
                    if (not isinstance(value, list) or len(value) != 4
                            or value[:3] != ["mail-arrivals-v1", self.workspace, epoch]
                            or type(value[3]) is not int or value[3] < 0):
                        raise ValueError()
                    start = value[3]
                except Exception:
                    raise Diagnostic("INVALID_REQUEST") from None
            visible = self.visible(conn)
            # Filter before limiting so hidden connections cannot affect paging.
            connections = sorted(visible)
            rows = conn.execute(
                """SELECT a.* FROM mail_arrivals a
                   JOIN mail_arrival_cursors c ON c.workspace_id=a.workspace_id
                     AND c.connection_id=a.connection_id AND c.enrollment=a.enrollment
                   WHERE a.workspace_id=%s AND a.sequence>%s
                     AND (a.connection_id,a.enrollment) IN
                         (SELECT * FROM unnest(%s::text[],%s::text[]))
                   ORDER BY a.sequence LIMIT %s""",
                (self.workspace, start, [c[0] for c in connections],
                 [c[1] for c in connections], limit + 1),
            ).fetchall()
            last = start
            page = []
            for row in rows[:limit]:
                last = row["sequence"]
                page.append({"connection": row["connection_id"], "uidvalidity": row["uidvalidity"],
                             "uid": row["uid"], "observed": iso(row["observed"])})
            more = len(rows) > limit
            cursor = self.service.encrypt(["mail-arrivals-v1", self.workspace, epoch, last])
            return {"arrivals": page, "cursor": cursor, "more": more}
