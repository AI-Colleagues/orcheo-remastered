"""Background OAuth refresh against synthetic credentials and a synthetic provider."""

import http.client
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from orcheo.broker import BrokerSettings
from orcheo.celery_app import (
    OAUTH_REFRESH_SECONDS, OAUTH_REFRESH_TASK, create_app, send_oauth_refresh, workspace_queue,
)
from orcheo.core import Diagnostic, digest
from orcheo.remote import HTTPSession, Unauthorized
from orcheo.remotes import BACKGROUND_MIN_LIFETIME, RETRY_MAX, Credentials, Remotes
from orcheo.worker import LiveExecutor


class Cursor:
    def __init__(self, rows=(), count=0):
        self.rows = list(rows)
        self.rowcount = count

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class MemoryStore:
    """A small SQL double for the credential queries, with shared lock ownership."""

    def __init__(self):
        self.rows = {}
        self.enabled = {}
        self.generations = {}
        self.mutex = threading.RLock()
        self.locks = {}
        self.local = threading.local()

    def record(self, connection):
        return {"kind": "remote", "enabled": self.enabled.get(connection),
                "signInGeneration": self.generations.get(connection)}


class MemoryRemotes(Remotes):
    def __init__(self, store, key, clock):
        super().__init__(SimpleNamespace(storage=None, workspace="test"), key, clock=clock)
        self.store = store

    @contextmanager
    def refresh_lock(self, connection_id):
        with self.store.mutex:
            lock = self.store.locks.setdefault(connection_id, threading.Lock())
        with lock:
            yield

    @contextmanager
    def db(self):
        self.store.local.in_db = True
        try:
            yield self
        finally:
            self.store.local.in_db = False

    def execute(self, query, args):
        q = " ".join(query.split())
        with self.store.mutex:
            rows = self.store.rows
            if q.startswith("SELECT c.connection_id,c.sealed"):
                return Cursor(
                    {"connection_id": k, "sealed": r["sealed"], "record": self.store.record(k)}
                    for k, r in rows.items()
                    if r["status"] == "active" and self.store.enabled.get(k)
                )
            if q.startswith("SELECT c.connection_id,c.status,c.sealed"):
                return Cursor(
                    {"connection_id": k, **r, "record": self.store.record(k)}
                    for k, r in rows.items()
                )
            if q.startswith("SELECT c.sealed,c.status,n.record"):
                row = rows.get(args[1])
                return Cursor([{**row, "record": self.store.record(args[1])}] if row else [])
            if q.startswith("SELECT sealed,status"):
                row = rows.get(args[1])
                return Cursor([{**row, "record": self.store.record(args[1])}] if row else [])
            if q.startswith("SELECT sealed FROM"):
                row = rows.get(args[1])
                return Cursor([row.copy()] if row else [])
            if q.startswith("UPDATE remote_credentials SET"):
                if "SET status=" in q:
                    _, connection, sealed = args
                    row = rows.get(connection)
                    if row and row["sealed"] == sealed and row["status"] == "active":
                        row["status"] = "sign_in_required"
                        return Cursor(count=1)
                else:
                    new, _, connection, sealed = args
                    row = rows.get(connection)
                    if row and row["sealed"] == sealed and row["status"] == "active":
                        row["sealed"] = new
                        return Cursor(count=1)
                return Cursor()
            if q.startswith("DELETE FROM remote_credentials"):
                rows.pop(args[1], None)
                return Cursor(count=1)
            if q.startswith("DELETE FROM remote_sign_ins"):
                return Cursor()
            raise AssertionError(q)

    def put(self, connection, value, enabled=True):
        with self.store.mutex:
            self.store.rows[connection] = {"sealed": self.seal(value), "status": "active"}
            self.store.enabled[connection] = enabled


@pytest.fixture
def setup():
    clock = [1000.0]
    key = Fernet.generate_key()
    store = MemoryStore()
    remotes = MemoryRemotes(store, key, lambda: clock[0])
    value = {
        "kind": "oauth", "access": "secret-access-1", "refresh": "secret-refresh-1",
        "expiresAt": 1600, "lifetime": 600, "resource": "https://example.test/mcp",
        "tokenEndpoint": "https://example.test/token", "client": {"id": "test-client"},
    }
    remotes.put("connection", value)
    return remotes, store, clock, key, value


def test_eligibility_rotation_and_short_lifetimes(setup, monkeypatch):
    remotes, store, clock, _, value = setup
    remotes.put("static", {"kind": "token", "access": "static"})
    remotes.put("disabled", value, enabled=False)
    remotes.put("no_refresh", {k: v for k, v in value.items() if k != "refresh"})
    remotes.put("short", {**value, "lifetime": BACKGROUND_MIN_LIFETIME})
    assert remotes.refresh_candidates() == []
    clock[0] = 1300
    assert remotes.refresh_candidates() == ["connection"]
    calls = []

    def provider(*args, **kwargs):
        assert not getattr(store.local, "in_db", False)
        calls.append(kwargs["form"]["refresh_token"])
        return 200, {"access_token": "secret-access-2", "refresh_token": "secret-refresh-2",
                     "expires_in": 600}

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    remotes.refresh_background()
    current = remotes.load_credentials("connection")
    assert current["access"] == "secret-access-2"
    assert current["refresh"] == "secret-refresh-2"
    assert current["expiresAt"] == 1900
    assert calls == ["secret-refresh-1"]
    remotes.refresh_background()
    assert len(calls) == 1
    assert all("secret-" not in row["sealed"] for row in store.rows.values())


def test_retry_survives_restart_and_refusal_requires_sign_in(setup, monkeypatch):
    remotes, store, clock, key, _ = setup
    clock[0] = 1300
    calls = []

    def outage(*args, **kwargs):
        calls.append(1)
        return 503, {"error": "temporarily_unavailable"}

    monkeypatch.setattr("orcheo.remotes.fetch", outage)
    remotes.refresh_background()
    current = remotes.load_credentials("connection")
    assert current["refresh"] == "secret-refresh-1"
    assert current["_refreshRetry"]["after"] == 1330
    restarted = MemoryRemotes(store, key, lambda: clock[0])
    restarted.refresh_background()
    assert len(calls) == 1
    clock[0] = 1330
    restarted.refresh_background()
    assert restarted.load_credentials("connection")["_refreshRetry"]["after"] == 1390
    for _ in range(10):
        clock[0] = restarted.load_credentials("connection")["_refreshRetry"]["after"]
        restarted.refresh_background()
    delay = restarted.load_credentials("connection")["_refreshRetry"]["after"] - clock[0]
    assert delay == RETRY_MAX
    clock[0] += delay
    monkeypatch.setattr("orcheo.remotes.fetch", lambda *a, **k: (400, {"error": "invalid_grant"}))
    restarted.refresh_background()
    assert store.rows["connection"]["status"] == "sign_in_required"
    with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
        restarted.load_credentials("connection")
    assert restarted.refresh_candidates() == []


@pytest.mark.parametrize("failure", [503, Diagnostic("PROVIDER_UNAVAILABLE"), OSError(),
                                     http.client.HTTPException()])
@pytest.mark.parametrize("failed_token", ["current-refresh", "current-access",
                                          "deferred-refresh", "deferred-access"])
def test_revocation_requires_every_token_and_grant(setup, monkeypatch, failure, failed_token):
    remotes, store, _, _, value = setup
    current = {**value, "access": "current-access", "refresh": "current-refresh",
               "revocationEndpoint": "https://example.test/revoke"}
    deferred = {**current, "access": "deferred-access", "refresh": "deferred-refresh"}
    calls = []

    def provider(*args, **kwargs):
        assert not getattr(store.local, "in_db", False)
        token = kwargs["form"]["token"]
        calls.append(token)
        if token == failed_token:
            if isinstance(failure, Exception):
                raise failure
            return failure, None
        return 200, None

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    assert remotes.revoke_stored({**current, "_discarded": [deferred]}) is False
    assert calls == ["current-refresh", "current-access", "deferred-refresh", "deferred-access"]


def test_revocation_missing_endpoint_or_tokens_is_unconfirmed(setup, monkeypatch):
    remotes, _, _, _, value = setup
    grant = {**value, "revocationEndpoint": "https://example.test/revoke"}
    calls = []
    monkeypatch.setattr("orcheo.remotes.fetch",
                        lambda *a, **k: (calls.append(k["form"]["token"]) or 200, None))
    for endpoint in (None, "", 42):
        calls.clear()
        assert remotes.revoke_stored({**grant, "_discarded": [
            {**grant, "revocationEndpoint": endpoint}, grant,
        ]}) is False
        assert calls == [value["refresh"], value["access"]] * 2
    assert remotes.revoke({"revocationEndpoint": grant["revocationEndpoint"]}) is False
    assert remotes.revoke_stored({"kind": "token", "access": "static"}) is None
    assert remotes.revoke_stored({**grant, "_discarded": [grant]}) is True


def test_disconnect_reports_partial_revocation_and_deletes_credentials(tmp_path, monkeypatch):
    import os

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from remote_server import RemoteServer
    from test_remote import TOKEN, sign_in, store_test_credentials, workspace

    service = workspace(tmp_path)
    remotes = service.remotes
    with RemoteServer(auth="oauth") as server:
        connection = remotes.add(TOKEN, server.url, "tracker", "tracker")["id"]
        sign_in(service, connection)
        deferred = remotes.load_credentials(connection)
        sign_in(service, connection)
        current = remotes.load_credentials(connection)
        store_test_credentials(remotes, connection, {**current, "_discarded": [deferred]})
        calls = []

        def provider(*args, **kwargs):
            token = kwargs["form"]["token"]
            calls.append(token)
            return (200 if token in (current["refresh"], current["access"]) else 503), None

        monkeypatch.setattr("orcheo.remotes.fetch", provider)
        result = remotes.disconnect(TOKEN, connection)
        assert result["revoked"] is False
        assert result["connection"]["enabled"] is False
        assert calls == [current["refresh"], current["access"], deferred["refresh"], deferred["access"]]
        with remotes.db() as conn:
            assert conn.execute(
                "SELECT 1 FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                (service.workspace, connection),
            ).fetchone() is None
        assert all(token not in str(result) for token in calls)


def test_cached_headers_are_fenced_at_send_after_disconnect(setup, monkeypatch):
    remotes, store, _, _, value = setup
    store.generations["connection"] = "original"
    remotes.put("connection", {**value, "_signInGeneration": "original"})
    auth = Credentials(remotes, "connection")
    # Avoid network negotiation. Exercise the real final dispatch and send gates.
    monkeypatch.setattr(HTTPSession, "negotiate", lambda self: None)
    session = HTTPSession("https://example.test/mcp", auth)
    session.call_header, session.call_version = auth.header_with_version()
    session.expected = {"tracker.read": "fingerprint"}
    session.tools = {"read": {}}
    session.checked = {"tracker.read": digest({})}
    session.call = object()
    session.validate_call("tracker.read", {})

    sent = []
    connection = SimpleNamespace(request=lambda *args: sent.append(args))
    # Disconnect committed, cleanup was interrupted, and an admin re-enabled it.
    store.generations["connection"] = "disconnected"
    store.enabled["connection"] = True
    for action in (auth.header, lambda: session.validate_call("tracker.read", {}),
                   lambda: session.send(connection, "POST", {}, session.call_header)):
        with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
            action()
    assert sent == []

    # Providers may return the same access token for a new grant. The
    # prepared request still belongs to the old disconnect generation.
    remotes.put("connection", {**value, "_signInGeneration": "disconnected"})
    assert auth.header() == session.call_header
    with pytest.raises(Diagnostic, match="MCP_VERIFICATION_INVALIDATED"):
        session.validate_call("tracker.read", {})

    # A subsequent valid sign-in can be used, while the old prepared header
    # remains fenced. A late refusal must not invalidate the replacement.
    remotes.put("connection", {
        **value, "access": "new-access", "refresh": "new-refresh",
        "_signInGeneration": "disconnected",
    })
    with pytest.raises(Diagnostic, match="MCP_VERIFICATION_INVALIDATED"):
        session.validate_call("tracker.read", {})
    assert auth.header() == "Bearer new-access"


@pytest.mark.parametrize("disconnect", [False, True])
@pytest.mark.parametrize("refused_attempt", [1, 2])
def test_late_401_preserves_replacement_with_same_access(
    setup, monkeypatch, disconnect, refused_attempt
):
    remotes, store, _, _, value = setup
    store.generations["connection"] = "original"
    remotes.put("connection", {**value, "_signInGeneration": "original"})
    auth = Credentials(remotes, "connection")
    monkeypatch.setattr(HTTPSession, "negotiate", lambda self: None)
    session = HTTPSession("https://example.test/mcp", auth)
    calls = []

    def provider(*args, **kwargs):
        return 200, {"access_token": value["access"], "refresh_token": "rotated-refresh",
                     "expires_in": 600}

    def post(message, *, authorization):
        calls.append(authorization)
        if len(calls) == refused_attempt:
            generation = "replacement" if disconnect else "original"
            store.generations["connection"] = generation
            remotes.put("connection", {**value, "refresh": "replacement-refresh",
                                       "_signInGeneration": generation})
            # Another request can update the shared cache before the 401 arrives.
            assert auth.header() == authorization
            raise Unauthorized(None)
        if len(calls) < refused_attempt:
            raise Unauthorized(None)
        return object()

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    monkeypatch.setattr(session, "post", post)
    monkeypatch.setattr(session, "settle", lambda exchange, id: {"ok": True})
    if refused_attempt == 1:
        assert session.request("tools/list", {}) == {"ok": True}
    else:
        with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
            session.request("tools/list", {})
    assert len(calls) == 2
    assert remotes.load_credentials("connection")["refresh"] == "replacement-refresh"


@pytest.mark.parametrize("replace_at", ["validate", "send"])
def test_prepared_write_fences_same_access_reauthorization(setup, monkeypatch, replace_at):
    remotes, store, _, _, value = setup
    store.generations["connection"] = "unchanged"
    original = {**value, "_signInGeneration": "unchanged", "_credentialId": "first"}
    remotes.put("connection", original)
    auth = Credentials(remotes, "connection")
    monkeypatch.setattr(HTTPSession, "negotiate", lambda self: None)
    session = HTTPSession("https://example.test/mcp", auth)
    session.subscribed = True
    monkeypatch.setattr(session, "current", lambda: True)
    monkeypatch.setattr(session, "check_input", lambda *args: digest({}))
    wire = []
    conn = SimpleNamespace(request=lambda *args: wire.append(args), close=lambda: None)
    monkeypatch.setattr(session, "connect", lambda: conn)
    session.prepare({}, {"tracker.write": {}})
    session.tools = {"write": {}}
    session.expected = {"tracker.write": "fingerprint"}

    def replace():
        # Ordinary reauthorization can reuse the access token without a disconnect.
        remotes.put("connection", {**original, "_credentialId": "second",
                                   "refresh": "replacement-refresh"})
        assert auth.header() == session.call_header

    if replace_at == "validate":
        replace()
        with pytest.raises(Diagnostic, match="MCP_VERIFICATION_INVALIDATED"):
            session.validate_call("tracker.write", {})
    else:
        session.validate_call("tracker.write", {})
        replace()
        from orcheo.remote import CallNotSent

        with pytest.raises(CallNotSent, match="MCP_VERIFICATION_INVALIDATED"):
            session.send_call("tracker.write", {})
    assert wire == []


def test_prepared_write_allows_retry_metadata_change(setup, monkeypatch):
    remotes, _, _, _, value = setup
    auth = Credentials(remotes, "connection")
    monkeypatch.setattr(HTTPSession, "negotiate", lambda self: None)
    session = HTTPSession("https://example.test/mcp", auth)
    session.subscribed = True
    monkeypatch.setattr(session, "current", lambda: True)
    monkeypatch.setattr(session, "check_input", lambda *args: digest({}))
    wire = []
    conn = SimpleNamespace(request=lambda *args: wire.append(args), close=lambda: None)
    monkeypatch.setattr(session, "connect", lambda: conn)
    session.prepare({}, {"tracker.write": {}})
    session.tools = {"write": {}}
    session.expected = {"tracker.write": "fingerprint"}
    remotes.put("connection", {**value, "_refreshRetry": {"attempt": 1, "after": 1400}})
    session.validate_call("tracker.write", {})
    session.send_call("tracker.write", {})
    assert len(wire) == 1


@pytest.mark.parametrize("rotate_before_send", [True, False])
def test_write_preflight_rotation_and_possible_send_are_distinguished(
    setup, monkeypatch, rotate_before_send
):
    remotes, store, _, _, value = setup
    store.generations["connection"] = "original"
    remotes.put("connection", {**value, "_signInGeneration": "original"})
    auth = Credentials(remotes, "connection")
    monkeypatch.setattr(HTTPSession, "negotiate", lambda self: None)
    session = HTTPSession("https://example.test/mcp", auth)
    session.call_header, session.call_version = auth.header_with_version()
    session.expected = {"tracker.write": "fingerprint"}
    session.tools = {"write": {}}
    session.checked = {"tracker.write": digest({})}
    wire = []

    def request(*args):
        wire.append(args)
        # Even the same diagnostic after request begins must stay unknown.
        raise Diagnostic("MCP_VERIFICATION_INVALIDATED")

    session.call = SimpleNamespace(request=request, close=lambda: None)
    validate = session.validate_call

    def validate_then_rotate(tool, args):
        validate(tool, args)
        if rotate_before_send:
            # A new generation can reuse the same token.
            store.generations["connection"] = "replacement"
            remotes.put("connection", {**value, "_signInGeneration": "replacement"})

    monkeypatch.setattr(session, "validate_call", validate_then_rotate)
    run = {"writeSet": ["file"], "steps": {}}
    storage = SimpleNamespace(
        lock=lambda: nullcontext(),
        transaction=lambda **kwargs: nullcontext((None, None, None)),
    )
    service = SimpleNamespace(
        storage=storage, run_timeout=60, run_record=lambda *args: run,
        check_pin=lambda *args: {"kind": "remote"}, update_run=lambda *args: None,
    )
    executor = LiveExecutor(SimpleNamespace(service=service, session=None), {"id": "run"}, {})
    monkeypatch.setattr(executor, "prepare", lambda *args: session)
    monkeypatch.setattr(executor, "gate", lambda *args: None)
    definition = {"tool": "tracker.write", "effect": "write"}
    with pytest.raises(Diagnostic) as exc:
        executor.dispatch_locked("file", definition, {}, {})
    item = run["steps"]["file"]
    assert exc.value.data["code"] == (
        "MCP_VERIFICATION_INVALIDATED" if rotate_before_send else "WRITE_OUTCOME_UNKNOWN"
    )
    assert item["state"] == ("failed" if rotate_before_send else "unknown")
    assert item["sent"] is (not rotate_before_send)
    assert len(wire) == (0 if rotate_before_send else 1)
    assert value["access"] not in str(item)
    assert value["refresh"] not in str(item)


@pytest.mark.parametrize("provider_wide", [False, True])
def test_reauthorization_retains_all_grants_until_disconnect_on_postgres(tmp_path, provider_wide):
    import os

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from remote_server import RemoteServer
    from test_remote import TOKEN, sign_in, workspace

    service = workspace(tmp_path)
    remotes = service.remotes
    with RemoteServer(auth="oauth") as server:
        server.revoke_all = provider_wide
        connection = remotes.add(TOKEN, server.url, "tracker", "tracker")["id"]
        sign_in(service, connection)
        first = remotes.load_credentials(connection)
        sign_in(service, connection)
        second = remotes.load_credentials(connection)
        assert first["access"] != second["access"]
        assert server.revoked == []
        assert first["access"] in server.access and first["refresh"] in server.refresh
        assert second["access"] in server.access and second["refresh"] in server.refresh
        result = remotes.disconnect(TOKEN, connection)
        assert result["revoked"] is True
        assert {first["access"], first["refresh"], second["access"], second["refresh"]} <= set(server.revoked)
        assert not server.access and not server.refresh
        assert all(secret not in str(result) for secret in server.revoked)


def test_cached_dispatch_is_fenced_after_concurrent_disconnect_on_postgres(tmp_path, monkeypatch):
    import os

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from remote_server import RemoteServer
    from test_remote import TOKEN, publish, sign_in, steps, submit, work, workspace
    from orcheo.worker import LiveExecutor

    service = workspace(tmp_path)
    remotes = service.remotes
    with RemoteServer(auth="oauth") as server:
        connection = remotes.add(TOKEN, server.url, "tracker", "tracker")["id"]
        sign_in(service, connection)
        published, _ = publish(service)
        run = submit(service, published)
        prepared, resume = threading.Event(), threading.Event()
        prepare = LiveExecutor.prepare

        def delayed_prepare(self, definition, args):
            session = prepare(self, definition, args)
            if definition["tool"].startswith("tracker.") and not prepared.is_set():
                prepared.set()
                assert resume.wait(10)
            return session

        def interrupted_cleanup(*args):
            raise RuntimeError("interrupted cleanup")

        monkeypatch.setattr(LiveExecutor, "prepare", delayed_prepare)
        monkeypatch.setattr(remotes, "forget_disconnected_sign_in", interrupted_cleanup)
        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(work, service)
            try:
                assert prepared.wait(10)
                impact = remotes.disconnect(TOKEN, connection, dry_run=True)
                with pytest.raises(RuntimeError, match="interrupted cleanup"):
                    remotes.disconnect(TOKEN, connection, accept=impact["impactDigest"])
                remotes.update(TOKEN, connection, {"enabled": True})
            finally:
                resume.set()
            running.result(timeout=15)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "failed"
        assert steps(result)["fetch"]["sent"] is False
        assert steps(result)["fetch"]["diagnostic"]["code"] == "SIGN_IN_REQUIRED"
        assert server.calls == []


def test_interrupted_disconnects_do_not_starve_refresh_or_report_active(setup, monkeypatch):
    remotes, store, clock, _, value = setup
    clock[0] = 1400
    # Model the committed disconnect generation change, interrupted cleanup,
    # and subsequent re-enable. These credentials expire before the healthy one.
    for i in range(7):
        connection = f"stale-{i}"
        remotes.put(connection, {**value, "expiresAt": 1350, "_signInGeneration": "old"})
        store.enabled[connection] = False
        store.generations[connection] = "disconnected"
        store.enabled[connection] = True
    remotes.put("connection", {**value, "_signInGeneration": "current"})
    store.generations["connection"] = "current"
    monkeypatch.setattr(remotes, "alias", lambda conn, id: id)
    monkeypatch.setattr(remotes, "latest", lambda conn, id: None)
    calls = []

    def provider(*args, **kwargs):
        assert not getattr(store.local, "in_db", False)
        calls.append(kwargs["form"]["refresh_token"])
        return 200, {"access_token": "rotated", "refresh_token": "rotated-refresh",
                     "expires_in": 600}

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    with remotes.db() as conn:
        statuses = remotes.statuses(conn)
        for i in range(7):
            connection = f"stale-{i}"
            record = {**store.record(connection), "id": connection, "package": "test",
                      "url": "https://example.test/mcp", "auth": "oauth",
                      "policyVersion": "test", "disabledTools": []}
            assert remotes.view(conn, record, statuses)["signIn"] == "required"
    for _ in range(3):
        remotes.refresh_background()
    assert calls == ["secret-refresh-1"]
    assert remotes.load_credentials("connection")["refresh"] == "rotated-refresh"
    assert remotes.refresh_candidates() == []
    with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
        remotes.load_credentials("stale-0")


def test_unreadable_credentials_do_not_block_other_connections(setup, monkeypatch):
    remotes, store, clock, _, value = setup
    old = MemoryRemotes(store, Fernet.generate_key(), lambda: clock[0])
    old.put("old", {**value, "expiresAt": 1350})
    ciphertext = store.rows["old"]["sealed"]
    clock[0] = 1400
    calls = []

    def provider(*args, **kwargs):
        assert not getattr(store.local, "in_db", False)
        calls.append(kwargs["form"]["refresh_token"])
        return 200, {"access_token": "rotated", "refresh_token": "rotated-refresh",
                     "expires_in": 600}

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    with remotes.db() as conn:
        assert remotes.statuses(conn) == {"connection": "active", "old": "sign_in_required"}
    assert remotes.refresh_candidates() == ["connection"]
    assert remotes.renew("old", None, background=True) is None
    remotes.refresh_background()
    assert calls == ["secret-refresh-1"]
    assert store.rows["old"]["sealed"] == ciphertext
    with pytest.raises(Diagnostic, match="CREDENTIAL_KEY_MISMATCH"):
        remotes.load_credentials("old")

    missing = MemoryRemotes(store, None, lambda: clock[0])
    with missing.db() as conn:
        assert set(missing.statuses(conn).values()) == {"sign_in_required"}
    assert missing.refresh_candidates() == []
    with pytest.raises(Diagnostic, match="CREDENTIAL_KEY_REQUIRED"):
        missing.load_credentials("connection")


def test_unreadable_sign_in_requires_disconnect_before_reauthorization(tmp_path):
    import os

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from remote_server import RemoteServer
    from test_remote import TOKEN, authorize, sign_in, workspace
    from orcheo.core import canonical
    from orcheo.doctor import Report, check_credential_key

    service = workspace(tmp_path)
    remotes = service.remotes
    key = Fernet.generate_key()
    remotes.cipher = Fernet(key)
    with RemoteServer(auth="oauth") as server:
        connection = remotes.add(TOKEN, server.url, "old", "old")["id"]
        sign_in(service, connection)
        healthy = remotes.add(TOKEN, server.url, "healthy", "healthy")["id"]
        sign_in(service, healthy)
        previous = remotes.load_credentials(connection)
        # An attempt can start before a credential becomes unreadable.
        started = remotes.begin_sign_in(TOKEN, connection)
        answer = authorize(started["authorizationUrl"])
        old_ciphertext = Fernet(Fernet.generate_key()).encrypt(canonical(previous)).decode()
        with remotes.refresh_lock(connection):
            with remotes.db() as conn:
                remotes.write_credentials(conn, connection, old_ciphertext)
        before = set(server.access) | set(server.refresh)
        views = {c["id"]: c["signIn"] for c in service.connections(TOKEN) if "signIn" in c}
        assert views[connection] == "required" and views[healthy] == "active"
        report = Report()
        with remotes.db() as conn:
            check_credential_key(report, {"ORCHEO_CREDENTIAL_KEY": key}, conn, remotes.workspace)
        assert report.checks[0]["code"] == "CREDENTIAL_KEY_MISMATCH"
        assert report.checks[0]["detail"]["connections"] == [connection]
        with pytest.raises(Diagnostic, match="CREDENTIAL_KEY_MISMATCH"):
            remotes.begin_sign_in(TOKEN, connection)
        with pytest.raises(Diagnostic, match="CREDENTIAL_KEY_MISMATCH"):
            remotes.finish_sign_in(TOKEN, answer["state"], answer["code"])
        assert answer["code"] in server.codes  # No token exchange took place.
        assert (set(server.access) | set(server.refresh)) == before
        # An operator must revoke the old grant at the provider before disconnecting.
        server.access.pop(previous["access"], None)
        server.refresh.pop(previous["refresh"], None)
        result = remotes.disconnect(TOKEN, connection)
        assert result["revoked"] is False
        remotes.update(TOKEN, connection, {"enabled": True})
        sign_in(service, connection)
        assert remotes.load_credentials(connection)["access"] != previous["access"]


def test_disconnect_preserves_a_new_unreadable_credential(tmp_path, monkeypatch):
    import os

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from remote_server import RemoteServer
    from test_remote import TOKEN, sign_in, store_test_credentials, workspace

    service = workspace(tmp_path)
    remotes = service.remotes
    with RemoteServer(auth="oauth") as server:
        connection = remotes.add(TOKEN, server.url, "tracker", "tracker")["id"]
        sign_in(service, connection)
        previous = remotes.load_credentials(connection)
        entered, resume = threading.Event(), threading.Event()
        cleanup = remotes.forget_disconnected_sign_in

        def delayed(*args):
            entered.set()
            assert resume.wait(10)
            return cleanup(*args)

        monkeypatch.setattr(remotes, "forget_disconnected_sign_in", delayed)
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(remotes.disconnect, TOKEN, connection)
            try:
                assert entered.wait(10)
                with service.storage.transaction() as (conn, _, _):
                    generation = service.connection(conn, connection)["signInGeneration"]
                # Model a replacement written by a process with a different key.
                other = Fernet(Fernet.generate_key())
                original = remotes.cipher
                try:
                    remotes.cipher = other
                    store_test_credentials(remotes, connection, {
                        **previous, "access": "new-access", "_signInGeneration": generation,
                    })
                finally:
                    remotes.cipher = original
            finally:
                resume.set()
            assert result.result(timeout=10)["revoked"] is False
        remotes.cipher = other
        assert remotes.load_credentials(connection)["access"] == "new-access"


def test_interrupted_disconnect_reenabled_connections_on_postgres(tmp_path, monkeypatch):
    import os
    import time

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from remote_server import RemoteServer
    from test_remote import TOKEN, sign_in, store_test_credentials, workspace

    service = workspace(tmp_path)
    remotes = service.remotes
    with RemoteServer(auth="oauth") as server:
        stale = []
        for i in range(7):
            connection = remotes.add(TOKEN, server.url, f"stale_{i}", f"stale_{i}")["id"]
            sign_in(service, connection)
            value = remotes.load_credentials(connection)
            value["expiresAt"] = time.time() + 50
            store_test_credentials(remotes, connection, value)
            # The disconnect commits before cleanup starts. Simulate a process
            # interruption at that boundary, then enable the connection again.
            with monkeypatch.context() as patch:
                def interrupted_cleanup(*args):
                    raise RuntimeError("interrupted cleanup")
                patch.setattr(remotes, "forget_disconnected_sign_in", interrupted_cleanup)
                with pytest.raises(RuntimeError, match="interrupted cleanup"):
                    remotes.disconnect(TOKEN, connection)
            remotes.update(TOKEN, connection, {"enabled": True})
            stale.append(connection)
        healthy = remotes.add(TOKEN, server.url, "healthy", "healthy")["id"]
        sign_in(service, healthy)
        value = remotes.load_credentials(healthy)
        value["expiresAt"] = time.time() + 100
        store_test_credentials(remotes, healthy, value)
        views = {item["id"]: item for item in service.connections(TOKEN)}
        assert all(views[id]["signIn"] == "required" for id in stale)
        assert views[healthy]["signIn"] == "active"
        assert remotes.refresh_candidates() == [healthy]
        for _ in range(3):
            remotes.refresh_background()
        assert server.refresh_counter == 1
        assert remotes.load_credentials(healthy)["refresh"] != value["refresh"]
        for connection in stale:
            with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
                remotes.load_credentials(connection)


def test_background_retry_metadata_does_not_replace_request_credential(setup, monkeypatch):
    remotes, store, clock, _, value = setup
    clock[0] = 1300
    auth = Credentials(remotes, "connection")
    monkeypatch.setattr(HTTPSession, "negotiate", lambda self: None)
    session = HTTPSession("https://example.test/mcp", auth)
    tokens, headers = [], []
    original = store.rows["connection"]["sealed"]

    def provider(*args, **kwargs):
        tokens.append(kwargs["form"]["refresh_token"])
        if len(tokens) == 1:
            return 503, None
        return 200, {"access_token": "secret-access-2", "refresh_token": "secret-refresh-2",
                     "expires_in": 600}

    def post(message, *, authorization):
        headers.append(authorization)
        if len(headers) == 1:
            # The request captured its authorization before the background
            # failure re-sealed the same credential with retry metadata.
            remotes.refresh_background()
            assert store.rows["connection"]["sealed"] != original
            assert remotes.load_credentials("connection")["_refreshRetry"]
            raise Unauthorized(None)
        return object()

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    monkeypatch.setattr(session, "post", post)
    monkeypatch.setattr(session, "settle", lambda exchange, id: {"ok": True})
    assert session.request("tools/list", {}) == {"ok": True}
    assert tokens == [value["refresh"], value["refresh"]]
    assert headers == ["Bearer secret-access-1", "Bearer secret-access-2"]
    current = remotes.load_credentials("connection")
    assert current["refresh"] == "secret-refresh-2"
    assert "_refreshRetry" not in current


def test_background_and_on_demand_serialize_and_fence_new_sign_in(setup, monkeypatch):
    remotes, store, clock, _, value = setup
    original_version = remotes.load_credentials("connection")["_credentialVersion"]
    clock[0] = 1550
    entered, release = threading.Event(), threading.Event()
    calls = []

    def provider(*args, **kwargs):
        calls.append(kwargs["form"]["refresh_token"])
        entered.set()
        assert release.wait(5)
        return 200, {"access_token": "secret-access-2", "refresh_token": "secret-refresh-2",
                     "expires_in": 600}

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    with ThreadPoolExecutor(2) as pool:
        background = pool.submit(remotes.refresh_background)
        assert entered.wait(5)
        demand = pool.submit(remotes.renew, "connection", original_version)
        release.set()
        background.result(timeout=5)
        assert demand.result(timeout=5)["refresh"] == "secret-refresh-2"
    assert calls == ["secret-refresh-1"]

    # A replacement made while the provider answers wins the compare-and-swap.
    entered.clear()
    release.clear()
    clock[0] = 1850
    with ThreadPoolExecutor(1) as pool:
        background = pool.submit(remotes.refresh_background)
        assert entered.wait(5)
        remotes.put("connection", {**value, "access": "new-sign-in", "refresh": "new-refresh"})
        release.set()
        background.result(timeout=5)
    assert remotes.load_credentials("connection")["access"] == "new-sign-in"


def test_disconnect_waits_for_rotation_and_deletes_latest(setup, monkeypatch):
    remotes, store, clock, _, _ = setup
    clock[0] = 1300
    entered, release = threading.Event(), threading.Event()
    revoked = []

    def provider(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return 200, {"access_token": "secret-access-2", "refresh_token": "secret-refresh-2",
                     "expires_in": 600}

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    monkeypatch.setattr(remotes, "revoke", lambda value: revoked.append(value["refresh"]) or True)
    with ThreadPoolExecutor(2) as pool:
        background = pool.submit(remotes.refresh_background)
        assert entered.wait(5)
        store.enabled["connection"] = False
        disconnect = pool.submit(remotes.forget_sign_in, "connection")
        release.set()
        background.result(timeout=5)
        assert disconnect.result(timeout=5)
    assert revoked == ["secret-refresh-2"]
    assert "connection" not in store.rows
    remotes.refresh_background()
    assert "connection" not in store.rows


def test_celery_message_contains_only_workspace_and_handler_fails_closed():
    app = create_app(BrokerSettings("redis://127.0.0.1:6379/0"))
    sent = []
    app.send_task = lambda *a, **k: sent.append((a, k))
    send_oauth_refresh(app, "test")
    assert sent == [((OAUTH_REFRESH_TASK,), {"args": ["test"], "queue": workspace_queue("test"),
                                             "expires": OAUTH_REFRESH_SECONDS, "retry": False})]
    with pytest.raises(RuntimeError, match="not enabled"):
        app.tasks[OAUTH_REFRESH_TASK].run("test")
    seen = []
    app = create_app(BrokerSettings("redis://127.0.0.1:6379/0"), oauth_refresh_handler=seen.append)
    app.tasks[OAUTH_REFRESH_TASK].run("test")
    assert seen == ["test"]
    with pytest.raises(ValueError):
        app.tasks[OAUTH_REFRESH_TASK].run("secret token")


def test_scheduled_workflow_uses_background_rotated_sign_in(tmp_path):
    import os
    import time

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from orcheo.compiler import approval
    from remote_server import RemoteServer
    from test_remote import INPUTS, RECIPE, TOKEN, publish, sign_in, steps, store_test_credentials, work, workspace
    from test_triggers import Clock, at

    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        connection = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, connection["id"])
        published, _ = publish(service)
        reviewed = approval(service.workspace, RECIPE, published["revision"], published["planDigest"])
        clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
        trigger = service.triggers.create(TOKEN, {
            "recipe": RECIPE, "revision": published["revision"], "approval": reviewed,
            "inputs": INPUTS, "schedule": {"cron": "0 9 * * *", "timezone": "UTC"},
        })
        value = service.remotes.load_credentials(connection["id"])
        value["expiresAt"] = time.time() + 100
        store_test_credentials(service.remotes, connection["id"], value)
        service.remotes.refresh_background()
        assert server.refresh_counter == 1
        rotated = service.remotes.load_credentials(connection["id"])
        assert rotated["refresh"] != value["refresh"]
        clock.moment = at("2026-12-21T09:00:01+00:00")
        [firing] = service.triggers.fire_due(clock.moment)
        work(service)
        run = service.get_run(TOKEN, firing["run"])
        assert run["state"] == "succeeded"
        assert all(step["state"] == "succeeded" for step in steps(run).values())
        assert service.triggers.get(TOKEN, trigger["id"])["state"] == "active"
        assert server.refresh_counter == 1
