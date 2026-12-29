"""Direct Stalwart enrollment, isolation and token handling with synthetic services."""
import base64
import hashlib
import json
from contextlib import nullcontext
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet

from orcheo import stalwart
from orcheo.core import Diagnostic
from orcheo.remotes import Remotes
from test_oauth_refresh import MemoryRemotes, MemoryStore


def configuration():
    return {
        "issuer": "https://mail.example.invalid",
        "address": "owner@example.invalid",
        "clientId": "orcheo-client",
        "clientSecretEnv": "TEST_STALWART_CLIENT_SECRET",
        "policy": "v1",
        "imap": {"host": "imap.example.invalid", "port": 993},
        "smtp": {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"},
        "operations": ["search_emails", "get_email", "send_email"],
        "recipients": ["allowed@example.invalid"],
    }


@pytest.fixture
def profile(monkeypatch):
    p = configuration()
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", json.dumps({"ws_one": {"ops": p}}))
    monkeypatch.setenv("TEST_STALWART_CLIENT_SECRET", "synthetic-client-secret")
    return p


def test_binding_is_workspace_and_policy_specific(profile, monkeypatch):
    record = {"url": profile["issuer"], "directMailbox": stalwart.binding("ws_one", "ops")}
    assert stalwart.checked(record, "ws_one") == profile
    with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
        stalwart.checked(record, "ws_two")
    changed = {**profile, "recipients": ["other@example.invalid"]}
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", json.dumps({"ws_one": {"ops": changed}}))
    with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
        stalwart.checked(record, "ws_one")


@pytest.mark.parametrize("changes", [
    {"issuer": "http://mail.example.invalid"},
    {"issuer": "https://user:pass@mail.example.invalid"},
    {"smtp": {"host": "smtp.example.invalid", "port": 25, "tls": "plain"}},
    {"imap": {"host": "imap.example.invalid", "port": 993, "password": "forbidden"}},
    {"recipients": ["bad\r\naddress"]},
])
def test_invalid_profiles_are_refused(profile, monkeypatch, changes):
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES",
                       json.dumps({"ws_one": {"ops": {**profile, **changes}}}))
    with pytest.raises(Diagnostic):
        stalwart.profiles("ws_one")


def test_pkce_consent_and_client_auth(profile, monkeypatch):
    record = {"id": "conn_one", "auth": "oauth", "url": profile["issuer"],
              "directMailbox": stalwart.binding("ws_one", "ops")}
    written = []

    class DB:
        def execute(self, query, args):
            written.append((query, args))

    db = DB()
    storage = SimpleNamespace(transaction=lambda: nullcontext((db, None, None)),
                              lock=lambda: nullcontext())
    service = SimpleNamespace(storage=storage, workspace="ws_one",
                              authorize=lambda *a: "admin")
    remote = Remotes(service, Fernet.generate_key(), "https://orcheo.example.invalid")
    monkeypatch.setattr(remote, "remote", lambda *a: record)
    monkeypatch.setattr(remote, "binding", lambda *a: "session:one")
    monkeypatch.setattr(remote, "existing", lambda *a: None)
    monkeypatch.setattr(remote, "db", lambda: nullcontext(db))
    monkeypatch.setattr("orcheo.remotes.probe", lambda *a: pytest.fail("unexpected discovery"))
    result = remote.begin_sign_in("admin-token", "conn_one")
    params = parse_qs(urlsplit(result["authorizationUrl"]).query)
    pending = remote.unseal(written[-1][1][4])
    expected = base64.urlsafe_b64encode(hashlib.sha256(pending["verifier"].encode()).digest()).decode().rstrip("=")
    assert params["code_challenge"] == [expected]
    assert params["code_challenge_method"] == ["S256"]
    assert params["scope"] == [stalwart.SCOPE + " openid"]
    assert params["prompt"] == ["consent"]
    assert "resource" not in params
    assert "synthetic-client-secret" not in json.dumps(result)
    form = {}
    remote.client_auth(pending["client"], form)
    assert form == {"client_id": "orcheo-client", "client_secret": "synthetic-client-secret"}


def test_refresh_rotates_and_revocation_requires_sign_in(profile, monkeypatch):
    store = MemoryStore()
    remotes = MemoryRemotes(store, Fernet.generate_key(), lambda: 1000)
    remotes.workspace = "ws_one"
    client = {"kind": "stalwart", "id": "orcheo-client", "mailbox": "ops",
              "policy": stalwart.binding("ws_one", "ops")["policy"]}
    value = {"kind": "oauth", "access": "secret-old", "refresh": "refresh-old",
             "expiresAt": 1001, "lifetime": 600, "client": client,
             "resource": profile["issuer"], "tokenEndpoint": profile["issuer"] + "/auth/token"}
    remotes.put("connection", value)
    calls = []

    def provider(method, url, **kwargs):
        calls.append(kwargs["form"])
        assert "resource" not in kwargs["form"]
        return 200, {"access_token": "secret-new", "refresh_token": "refresh-new",
                     "expires_in": 600, "scope": stalwart.SCOPE + " openid"}

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    version = remotes.credential_version(value)
    remotes.renew("connection", version)
    assert remotes.load_credentials("connection")["refresh"] == "refresh-new"
    assert all("secret-" not in r["sealed"] for r in store.rows.values())
    assert calls[0]["client_secret"] == "synthetic-client-secret"
    monkeypatch.setattr("orcheo.remotes.fetch", lambda *a, **k: (400, {"error": "invalid_grant"}))
    version = remotes.load_credentials("connection")["_credentialVersion"]
    assert remotes.renew("connection", version) is None
    assert store.rows["connection"]["status"] == "sign_in_required"


def test_direct_session_checks_recipients_before_provider(profile, monkeypatch):
    record = {"id": "conn_one", "url": profile["issuer"],
              "directMailbox": stalwart.binding("ws_one", "ops")}
    remotes = SimpleNamespace(workspace="ws_one", service=SimpleNamespace(lock_key=b"k" * 32))
    session = stalwart.DirectSession(remotes, record, 60)
    calls = []

    class Provider:
        def __init__(self, *a):
            pass

        def call(self, mailbox, operation, args, grant):
            calls.append((grant.workspace, mailbox, operation))
            return {"status": "accepted"}

    monkeypatch.setattr(stalwart, "MailProvider", Provider)
    args = {"to": ["forbidden@example.invalid"], "subject": "Test", "bodyText": "Test"}
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR"):
        session.call_result(("send_email", args), "mail.send_email")
    assert not calls
    args["to"] = ["allowed@example.invalid"]
    assert session.call_result(("send_email", args), "mail.send_email")["status"] == "accepted"
    assert calls == [("ws_one", "ops", "send_email")]


def test_database_enrollment_and_reviewed_execution(tmp_path, monkeypatch):
    import os

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from orcheo.compiler import compile_locked
    from test_remote import TOKEN, READER, workspace, target, submit, work

    service = workspace(tmp_path)
    p = configuration()
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", json.dumps({service.workspace: {"ops": p}}))
    monkeypatch.setenv("TEST_STALWART_CLIENT_SECRET", "synthetic-client-secret")
    calls = []

    def oauth(method, url, **kwargs):
        calls.append((method, url))
        if url.endswith("/auth/token"):
            assert "resource" not in kwargs["form"]
            return 200, {"access_token": "synthetic-access-secret", "refresh_token": "synthetic-refresh-secret",
                         "expires_in": 600, "scope": stalwart.SCOPE + " openid"}
        if url.endswith("/auth/userinfo"):
            return 200, {"email": p["address"]}
        if url.endswith("/auth/revoke"):
            return 200, None
        pytest.fail("unexpected endpoint")

    monkeypatch.setattr("orcheo.remotes.fetch", oauth)
    with pytest.raises(Diagnostic):
        service.remotes.add_direct(READER, "ops", "mail", "mail")
    added = service.remotes.add_direct(TOKEN, "ops", "mail", "mail")
    started = service.remotes.begin_sign_in(TOKEN, added["id"])
    assert "code_challenge" in parse_qs(urlsplit(started["authorizationUrl"]).query)
    with pytest.raises(Diagnostic, match="SIGN_IN_ISSUER_MISMATCH"):
        bad = service.remotes.begin_sign_in(TOKEN, added["id"])
        state = parse_qs(urlsplit(bad["authorizationUrl"]).query)["state"][0]
        service.remotes.finish_sign_in(TOKEN, state, "code", iss="https://wrong.example.invalid")
    started = service.remotes.begin_sign_in(TOKEN, added["id"])
    state = parse_qs(urlsplit(started["authorizationUrl"]).query)["state"][0]
    finished = service.remotes.finish_sign_in(TOKEN, state, "code", iss=p["issuer"])
    assert finished["connection"]["signIn"] == "active"
    assert "synthetic-access-secret" not in json.dumps(finished)
    with pytest.raises(Diagnostic, match="SIGN_IN_EXPIRED"):
        service.remotes.finish_sign_in(TOKEN, state, "code", iss=p["issuer"])
    with service.remotes.db() as conn:
        sealed = conn.execute("SELECT sealed FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                              (service.workspace, added["id"])).fetchone()["sealed"]
    assert "synthetic-access-secret" not in sealed and "synthetic-refresh-secret" not in sealed

    source = '''from orcheo import END, START, StateGraph, tool
search = tool("mail.search_emails")
send = tool("mail.send_email")
graph = StateGraph(inputs={})
graph.add_node("search", search(folder="INBOX", limit=1))
graph.add_node("send", send(to=["allowed@example.invalid"], subject="Test", bodyText="Synthetic"))
graph.add_edge(START, "search")
graph.add_edge("search", "send")
graph.add_edge("send", END)
workflow = graph.compile(name="triage", output={})
'''
    candidate = service.resolve(TOKEN, "triage", source, "new", None)
    lock = candidate["lock"]
    compiled = compile_locked(source, "recipe.py", lock)
    fixtures = {"success.json": {
        "inputs": {},
        "steps": {
            "search": {"expectTarget": {**target(lock, "search", "mail.search_emails"), "connection": "mail"},
                       "expectArgs": {"folder": "INBOX", "limit": 1}, "returns": {"items": []}},
            "send": {"expectTarget": {**target(lock, "send", "mail.send_email"), "connection": "mail"},
                     "expectArgs": {"to": ["allowed@example.invalid"], "subject": "Test", "bodyText": "Synthetic"},
                     "returns": {"status": "accepted"}},
        }, "expectCalls": ["search", "send"], "expectOutputs": {},
    }}
    published = service.publish(TOKEN, "triage", source, "new", lock, compiled.digest,
                                fixtures, compiled.digest)
    dispatched = []

    class Provider:
        def __init__(self, *a):
            pass

        def call(self, mailbox, operation, args, grant):
            dispatched.append((mailbox, operation))
            return {"items": []} if operation == "search_emails" else {"status": "accepted"}

    monkeypatch.setattr(stalwart, "MailProvider", Provider)
    with pytest.raises(Diagnostic):
        submit(service, published, inputs={}, writes=())
    run = submit(service, published, inputs={}, writes=("send",))
    work(service)
    assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
    assert dispatched == [("ops", "search_emails"), ("ops", "send_email")]
    impact = service.remotes.disconnect(TOKEN, added["id"], dry_run=True)
    disconnected = service.remotes.disconnect(TOKEN, added["id"], accept=impact["impactDigest"])
    assert disconnected["revoked"] is True
    assert calls[-1] == ("POST", p["issuer"] + "/auth/revoke")
