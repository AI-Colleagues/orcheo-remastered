"""Synthetic IMAP and disposable PostgreSQL tests for arrival polling."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from psycopg.types.json import Jsonb

from orcheo import stalwart
from orcheo.core import Diagnostic
from orcheo.mail_arrivals import MailArrivals, next_poll_at, scan
from orcheo.mail_provider import MailProvider, UID_WINDOW
from orcheo.mcp_server import MAIL_ARRIVALS_URI, Server, listing
from orcheo.service import Service, token_hash
from orcheo.storage import Storage

TOKEN = "synthetic-arrivals-grant-token"
PG = pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")


def test_poll_deadlines_keep_fifteen_minute_slots_after_slow_scans():
    start = datetime(2026, 12, 30, 12, 0, 25, tzinfo=timezone.utc)
    due = start
    for cycle in range(1, 5):
        completed = start + timedelta(minutes=15 * (cycle - 1), seconds=45)
        due = next_poll_at(due, completed)
        assert due == start.replace(second=0) + timedelta(minutes=15 * cycle)
    assert next_poll_at(due, due + timedelta(minutes=32)) == due + timedelta(minutes=45)


class Inbox:
    def __init__(self, generation, next_uid, uids=()):
        self.generation, self.next_uid, self.uids = generation, next_uid, uids
        self.commands = []

    def select(self, folder, readonly):
        assert (folder, readonly) == ('"INBOX"', True)
        return "OK", [b"0"]

    def response(self, name):
        return name, [str(self.generation if name == "UIDVALIDITY" else self.next_uid).encode()]

    def uid(self, command, *args):
        self.commands.append((command, args))
        assert command == "SEARCH" and args[:3] == (None, "ALL", "UID")
        low, high = map(int, args[3].split(":"))
        return "OK", [b" ".join(str(x).encode() for x in self.uids if low <= x <= high)]


def test_scan_baselines_resets_and_reads_only_uid_ranges():
    provider = MailProvider({}, b"k" * 32)
    inbox = Inbox(17, 7, [1, 3, 6])
    assert scan(provider, inbox, None) == (17, 6, [], False)
    assert inbox.commands == []
    inbox = Inbox(17, 11, [1, 3, 6, 8, 10])
    assert scan(provider, inbox, (17, 6)) == (17, 10, [8, 10], False)
    assert inbox.commands == [("SEARCH", (None, "ALL", "UID", "7:10"))]
    assert scan(provider, Inbox(18, 30, [2, 29]), (17, 10)) == (18, 29, [], False)
    assert scan(provider, Inbox(18, 30), (18, 29)) == (18, 29, [], False)
    with pytest.raises(ValueError):
        scan(provider, Inbox(18, 2), (18, 29))


def test_scan_bounded_catchup_advances_through_expunged_uids():
    provider = MailProvider({}, b"k" * 32)
    inbox = Inbox(10, 12 * UID_WINDOW + 1, [1, 999, 999, 10001, 11999])
    generation, last, uids, more = scan(provider, inbox, (10, 0))
    assert (generation, last, uids, more) == (10, 10000, [1, 999], True)
    assert len(inbox.commands) == 10
    assert scan(provider, inbox, (generation, last)) == (10, 12000, [10001, 11999], False)


def test_scan_rejects_malformed_server_data():
    class Bad(Inbox):
        def uid(self, *args):
            return "OK", [b"999999"]
    with pytest.raises(ValueError):
        scan(MailProvider({}, b"k" * 32), Bad(1, 10), (1, 0))


def test_tool_requires_read():
    assert "list_mail_arrivals" in {x.name for x in listing({"read"})}
    assert "list_mail_arrivals" not in {x.name for x in listing({"execute"})}


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    storage = Storage(os.environ["ORCHEO_TEST_DSN"], "test_" + os.urandom(8).hex(), tmp_path)
    storage.initialize("operator", token_hash(TOKEN), ["read", "execute", "administer"])
    service = Service(storage, Fernet.generate_key(), credential_key=Fernet.generate_key())
    profile = {
        "issuer": "https://mail.example.invalid", "address": "owner@example.invalid",
        "clientId": "synthetic", "policy": "v1",
        "imap": {"host": "imap.example.invalid", "port": 993},
        "smtp": {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"},
        "operations": ["search_emails"], "recipients": [],
    }
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", json.dumps({service.workspace: {"ops": profile}}))
    record = {
        "id": "conn_one", "kind": "remote", "package": "mail_one", "url": profile["issuer"],
        "enabled": True, "disabledTools": [], "policyVersion": 1,
        "stalwartSubject": "synthetic-subject",
        "directMailbox": stalwart.binding(service.workspace, "ops"),
    }
    with storage.transaction(write=True) as (conn, _, _):
        conn.execute("INSERT INTO connections VALUES (%s,%s,%s)",
                     (service.workspace, record["id"], Jsonb(record)))
        conn.execute("INSERT INTO remote_credentials(workspace_id,connection_id,sealed,status) "
                     "VALUES (%s,%s,%s,'active')", (service.workspace, record["id"], service.remotes.seal({
                         "_stalwartSubject": record["stalwartSubject"],
                         "_stalwartEnrollment": record["directMailbox"]["enrollment"],
                     })))
    return service, record


@PG
def test_checkpoint_lease_dedup_visibility_and_restart(mailbox):
    service, record = mailbox
    arrivals = service.mail_arrivals
    # Concurrent workers cannot both acquire the same due scan.
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: arrivals.claim(record), range(4)))
    [(lease, checkpoint)] = [c for c in claims if c]
    assert checkpoint is None
    arrivals.finish(record, lease, (1, 10, [], False))
    initial = arrivals.list(TOKEN)
    marker = arrivals.marker(TOKEN)
    assert initial["arrivals"] == []
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE mail_arrival_cursors SET next_poll=clock_timestamp() WHERE workspace_id=%s",
                     (service.workspace,))
    restarted = MailArrivals(service)
    lease, checkpoint = restarted.claim(record)
    assert checkpoint == (1, 10)
    restarted.finish(record, lease, (1, 13, [11, 12, 12, 13], False))
    # A duplicate completion cannot insert or advance anything.
    restarted.finish(record, lease, (1, 14, [14], False))
    assert restarted.marker(TOKEN) != marker
    first = restarted.list(TOKEN, 2, initial["cursor"])
    assert [a["uid"] for a in first["arrivals"]] == [11, 12] and first["more"]
    second = restarted.list(TOKEN, 2, first["cursor"])
    assert [a["uid"] for a in second["arrivals"]] == [13] and not second["more"]
    assert restarted.list(TOKEN, after=second["cursor"])["arrivals"] == []
    assert set(first["arrivals"][0]) == {"connection", "uidvalidity", "uid", "observed"}
    assert "owner@example.invalid" not in json.dumps(first)
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE remote_credentials SET status='sign_in_required' WHERE workspace_id=%s",
                     (service.workspace,))
    assert restarted.list(TOKEN)["arrivals"] == []
    assert restarted.claim(record) is None
    with pytest.raises(Diagnostic):
        restarted.list(TOKEN, after="invalid")


@PG
def test_retry_and_disconnect_during_poll_do_not_publish(mailbox):
    service, record = mailbox
    arrivals = service.mail_arrivals
    lease, _ = arrivals.claim(record)
    arrivals.finish(record, lease)
    with service.storage.transaction(write=True) as (conn, _, _):
        row = conn.execute("SELECT failures,next_poll > clock_timestamp() AS delayed "
                           "FROM mail_arrival_cursors WHERE workspace_id=%s",
                           (service.workspace,)).fetchone()
        assert row == {"failures": 1, "delayed": True}
        conn.execute("UPDATE mail_arrival_cursors SET next_poll=clock_timestamp() WHERE workspace_id=%s",
                     (service.workspace,))
    lease, _ = arrivals.claim(record)
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                     (Jsonb({**record, "enabled": False}), service.workspace, record["id"]))
    arrivals.finish(record, lease, (1, 5, [5], False))
    assert arrivals.list(TOKEN)["arrivals"] == []
    assert arrivals.claim(record) is None


def test_stdio_subscription_and_read_are_metadata_only():
    from test_events import MODERN, Pipe
    import threading

    class Synthetic(Server):
        def __init__(self):
            super().__init__()
            self.marker = "first"

        def visible(self):
            return listing({"read"})

        def api(self, method, path, body=None, *, timeout=120):
            if path == "/mail/arrivals/marker":
                return {"marker": self.marker}
            if path == "/mail/arrivals":
                return {"arrivals": [{"connection": "conn_one", "uidvalidity": 1, "uid": 3}]}
            raise AssertionError(path)

    server, pipe = Synthetic(), Pipe()
    thread = threading.Thread(target=server.serve, args=(pipe.reader, pipe.writer), daemon=True)
    thread.start()
    try:
        pipe.send({"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen",
                   "params": {"_meta": MODERN, "notifications": {"resourceSubscriptions": [MAIL_ARRIVALS_URI]}}})
        ack = pipe.receive(lambda m: m.get("method") == "notifications/subscriptions/acknowledged", 5)
        assert ack["params"]["notifications"]["resourceSubscriptions"] == [MAIL_ARRIVALS_URI]
        server.marker = "second"
        update = pipe.receive(lambda m: m.get("method") == "notifications/resources/updated", 5)
        assert update["params"] == {"_meta": {"io.modelcontextprotocol/subscriptionId": 1},
                                    "uri": MAIL_ARRIVALS_URI}
        pipe.send({"jsonrpc": "2.0", "id": 2, "method": "resources/read",
                   "params": {"_meta": MODERN, "uri": MAIL_ARRIVALS_URI}})
        result = pipe.receive(lambda m: m.get("id") == 2, 5)["result"]
        assert json.loads(result["contents"][0]["text"])["arrivals"][0]["uid"] == 3
    finally:
        pipe.input.close()
        thread.join(timeout=10)


@PG
def test_poll_retries_without_advancing_and_catches_up(mailbox, monkeypatch):
    service, record = mailbox
    inbox = Inbox(42, 4, [1, 2, 3])
    provider = MailProvider({}, b"k" * 32)

    @contextmanager
    def imap(config, *, search):
        assert search
        yield inbox

    monkeypatch.setattr(provider, "imap", imap)
    monkeypatch.setattr(provider, "config", lambda grant: {"imap": {}})

    class Session:
        tools = {"search_emails": {"name": "search_emails", "inputSchema": {"type": "object"}}}

        def prepare(self, expected):
            assert list(expected) == ["mail_one.search_emails"]

        def provider(self):
            return provider

        def grant(self):
            return None

        def close(self):
            pass

    monkeypatch.setattr(service.remotes, "session", lambda *a, **k: Session())

    def due():
        with service.storage.transaction(write=True) as (conn, _, _):
            conn.execute("UPDATE mail_arrival_cursors SET next_poll=clock_timestamp() WHERE workspace_id=%s",
                         (service.workspace,))

    service.mail_arrivals.poll()
    assert service.mail_arrivals.list(TOKEN)["arrivals"] == []
    inbox = Inbox(42, 6, [1, 2, 3, 4, 5])
    due()
    original = inbox.uid
    monkeypatch.setattr(inbox, "uid", lambda *a: (_ for _ in ()).throw(OSError("synthetic secret")))
    service.mail_arrivals.poll()
    assert service.mail_arrivals.list(TOKEN)["arrivals"] == []
    monkeypatch.setattr(inbox, "uid", original)
    due()
    service.mail_arrivals.poll()
    assert [a["uid"] for a in service.mail_arrivals.list(TOKEN)["arrivals"]] == [4, 5]


@PG
def test_poll_refreshes_expiring_token_before_imap(mailbox, monkeypatch):
    service, record = mailbox
    remotes = service.remotes
    remotes.clock = lambda: 1000
    value = {"kind": "oauth", "access": "synthetic-old", "refresh": "synthetic-refresh",
             "expiresAt": 1001, "lifetime": 600, "resource": record["url"],
             "tokenEndpoint": record["url"] + "/token", "client": {"kind": "synthetic", "id": "client"},
             "_stalwartSubject": record["stalwartSubject"],
             "_stalwartEnrollment": record["directMailbox"]["enrollment"]}
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE remote_credentials SET sealed=%s WHERE workspace_id=%s AND connection_id=%s",
                     (remotes.seal(value), service.workspace, record["id"]))
    calls = []

    def fetch(method, url, **kwargs):
        calls.append("refresh")
        assert kwargs["form"]["refresh_token"] == "synthetic-refresh"
        return 200, {"access_token": "synthetic-new", "refresh_token": "synthetic-rotated",
                     "expires_in": 600, "scope": stalwart.SCOPE}

    @contextmanager
    def imap(self, config, *, search):
        calls.append("imap")
        assert search and config["accessToken"] == "synthetic-new"
        yield Inbox(42, 4, [1, 2, 3])

    monkeypatch.setattr("orcheo.remotes.fetch", fetch)
    monkeypatch.setattr(MailProvider, "imap", imap)
    service.mail_arrivals.poll()
    assert calls == ["refresh", "imap"]
    assert remotes.load_credentials(record["id"])["refresh"] == "synthetic-rotated"
    assert service.mail_arrivals.list(TOKEN)["arrivals"] == []


@PG
def test_http_subscription_wakes_and_reconnects(mailbox):
    from orcheo.api import create_server
    from test_events import listen, messages
    import threading

    service, record = mailbox
    server = create_server(service, port=0, synthetic=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert server.api.notifier.connected.wait(10)
        connection, response = listen(server, TOKEN, [MAIL_ARRIVALS_URI])
        [ack] = messages(response, 1, 5)
        assert ack["params"]["notifications"]["resourceSubscriptions"] == [MAIL_ARRIVALS_URI]
        lease, _ = service.mail_arrivals.claim(record)
        service.mail_arrivals.finish(record, lease, (1, 2, [2], False))
        [update] = messages(response, 1, 10)
        assert update["params"] == {"_meta": {"io.modelcontextprotocol/subscriptionId": 7},
                                    "uri": MAIL_ARRIVALS_URI}
        connection.close()
        connection, response = listen(server, TOKEN, [MAIL_ARRIVALS_URI])
        [ack] = messages(response, 1, 5)
        assert ack["method"] == "notifications/subscriptions/acknowledged"
        assert [a["uid"] for a in service.mail_arrivals.list(TOKEN)["arrivals"]] == [2]
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@PG
def test_expired_leases_and_mismatched_signins_are_rejected(mailbox):
    service, record = mailbox
    arrivals = service.mail_arrivals
    first, _ = arrivals.claim(record)
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE mail_arrival_cursors SET lease_until=clock_timestamp() - interval '1 second' "
                     "WHERE workspace_id=%s", (service.workspace,))
    second, _ = arrivals.claim(record)
    arrivals.finish(record, first, (1, 3, [3], False))
    arrivals.finish(record, second, (1, 4, [4], False))
    assert [a["uid"] for a in arrivals.list(TOKEN)["arrivals"]] == [4]
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE remote_credentials SET sealed=%s WHERE workspace_id=%s",
                     (service.remotes.seal({"_stalwartSubject": "other",
                                            "_stalwartEnrollment": record["directMailbox"]["enrollment"]}),
                      service.workspace))
    assert arrivals.list(TOKEN)["arrivals"] == []
    assert arrivals.claim(record) is None
