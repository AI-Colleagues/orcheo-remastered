"""Direct Stalwart enrollment, isolation and token handling with synthetic services."""
import base64
import hashlib
import hmac
import imaplib
import json
import smtplib
from contextlib import nullcontext
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet

from orcheo import stalwart
from orcheo.core import Diagnostic, canonical
from orcheo.mail_contracts import Refused
from orcheo.mail_provider import MailProvider, PinnedIMAP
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


def test_subject_binding_requires_verified_stable_identity(profile):
    identity = {"email": profile["address"], "sub": "subject-one"}
    key = b"k" * 32
    subject = stalwart.subject_binding(profile, identity, key)
    assert subject == stalwart.subject_binding(profile, identity, key)
    assert subject != stalwart.subject_binding(profile, {**identity, "sub": "subject-two"}, key)
    for sub in (None, "", "bad\nsubject", "x" * 256):
        with pytest.raises(Diagnostic, match="SIGN_IN_FAILED"):
            stalwart.subject_binding(profile, {**identity, "sub": sub}, key)
    record = {"directMailbox": stalwart.binding("ws_one", "ops"), "stalwartSubject": subject}
    value = {"_stalwartSubject": subject, "_stalwartEnrollment": record["directMailbox"]["enrollment"]}
    assert stalwart.credential_matches(record, value)
    assert not stalwart.credential_matches(record, {**value, "_stalwartSubject": "other"})
    assert not stalwart.credential_matches(record, {**value, "_stalwartEnrollment": "other"})


def test_legacy_mixed_case_domain_sign_in_preserves_policy_digest(profile, monkeypatch):
    legacy = {**profile, "address": "Owner@Example.INVALID"}
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES",
                       json.dumps({"ws_one": {"ops": legacy}}))
    binding = stalwart.binding("ws_one", "ops")
    record = {"url": legacy["issuer"], "directMailbox": binding}
    checked = stalwart.checked(record, "ws_one")
    identity = {"email": "Owner@example.invalid", "sub": "subject-one"}
    assert stalwart.subject_binding(checked, identity, b"k" * 32) == stalwart.subject_binding(
        {**checked, "address": identity["email"]}, identity, b"k" * 32)
    assert checked["address"] == legacy["address"]
    assert stalwart.checked(record, "ws_one") == legacy
    assert binding["policy"] == stalwart.digest(legacy)
    with pytest.raises(Diagnostic, match="SIGN_IN_FAILED"):
        stalwart.subject_binding(checked, {**identity, "email": "owner@example.invalid"}, b"k" * 32)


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
        session.call_result(("send_email", args), "mail.send_email", approved_recipients=["allowed@example.invalid"])
    assert not calls
    args["to"] = ["allowed@example.invalid"]
    assert session.call_result(("send_email", args), "mail.send_email", approved_recipients=["allowed@example.invalid"])["status"] == "accepted"
    assert calls == [("ws_one", "ops", "send_email")]


def direct_session(profile, connection_id, remotes):
    record = {"id": connection_id, "url": profile["issuer"],
              "directMailbox": stalwart.binding("ws_one", "ops")}
    return stalwart.DirectSession(remotes, record, 60)


@pytest.mark.parametrize("auth,command_error,requires_sign_in", [
    (("OK", [b"authenticated"]), imaplib.IMAP4.abort, False),
    (("OK", [b"authenticated"]), imaplib.IMAP4.error, False),
    (("NO", [b"[AUTHENTICATIONFAILED] private reply"]), None, True),
    (("NO", [b"[UNAVAILABLE] private reply"]), None, False),
    (("NO", [b"private reply"]), None, False),
    (imaplib.IMAP4.abort, None, False),
    (imaplib.IMAP4.error, None, False),
])
def test_direct_only_invalidates_on_authentication_rejection(
        profile, monkeypatch, auth, command_error, requires_sign_in):
    marked, commands = [], []
    remotes = SimpleNamespace(workspace="ws_one", service=SimpleNamespace(lock_key=b"k" * 32),
                              mark_required=lambda *args: marked.append(args))

    class IMAP:
        authenticate_xoauth2 = PinnedIMAP.authenticate_xoauth2
        search_connection = False

        def _simple_command(self, command, mechanism):
            assert (command, mechanism) == ("AUTHENTICATE", "XOAUTH2")
            commands.append(command)
            if isinstance(auth, type):
                raise auth("private reply")
            return auth

        def shutdown(self):
            pass

    def search(self, client, grant, args):
        assert client.state == "AUTH"
        commands.append("SEARCH")
        raise command_error("private reply")

    monkeypatch.setattr("orcheo.mail_provider.PinnedIMAP", lambda *a, **kw: IMAP())
    monkeypatch.setattr(MailProvider, "search", search)
    session = direct_session(profile, "conn_one", remotes)
    session.token, session.version_used = "synthetic-token", "version-one"
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR") as error:
        session.call_result(("search_emails", {"folder": "INBOX", "limit": 1}), "mail.search_emails")
    assert "private reply" not in str(error.value)
    assert "synthetic-token" not in str(error.value)
    assert marked == ([("conn_one", "version-one")] if requires_sign_in else [])
    assert commands == (["AUTHENTICATE", "SEARCH"] if command_error else ["AUTHENTICATE"])


@pytest.mark.parametrize("auth_code,requires_sign_in", [(535, True), (454, False), (None, False)])
def test_direct_smtp_rejection_is_limited_to_auth_handshake(
        profile, monkeypatch, auth_code, requires_sign_in):
    marked, sent = [], []
    remotes = SimpleNamespace(workspace="ws_one", service=SimpleNamespace(lock_key=b"k" * 32),
                              mark_required=lambda *args: marked.append(args))

    class SMTP:
        def __init__(self, *args, **kwargs):
            pass

        def ehlo_or_helo_if_needed(self):
            pass

        def auth(self, *args):
            if auth_code:
                raise smtplib.SMTPAuthenticationError(auth_code, b"private reply")

        def send_message(self, *args, **kwargs):
            sent.append(True)
            raise smtplib.SMTPAuthenticationError(535, b"private reply")

        def close(self):
            pass

    monkeypatch.setattr("orcheo.mail_provider.PinnedSMTPSSL", SMTP)
    session = direct_session(profile, "conn_one", remotes)
    session.token, session.version_used = "synthetic-token", "version-one"
    args = {"to": ["allowed@example.invalid"], "subject": "Test", "bodyText": "Test"}
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR") as error:
        session.call_result(("send_email", args), "mail.send_email", approved_recipients=["allowed@example.invalid"])
    assert "private reply" not in str(error.value)
    assert marked == ([("conn_one", "version-one")] if requires_sign_in else [])
    assert sent == ([] if auth_code else [True])


def test_direct_ids_are_bound_to_enrollment_and_profile(profile, monkeypatch):
    remotes = SimpleNamespace(workspace="ws_one")
    provider = MailProvider({}, b"k" * 32)
    original = direct_session(profile, "conn_one", remotes).grant()
    identifiers = [
        ("message", provider.message_id(original, "INBOX", "12", "34")),
        ("attachment", provider.seal(original, ["attachment", "INBOX", "12", "34", 0])),
        ("cursor", provider.seal(original, ["cursor", "INBOX", "12", "34"])),
    ]
    for kind, identifier in identifiers:
        assert provider.unseal(original, identifier, kind)

    # Even an identical profile gets a new identity on a new enrollment.
    reenrolled = direct_session(profile, "conn_two", remotes).grant()
    changed = {**profile, "address": "other@example.invalid"}
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", json.dumps({"ws_one": {"ops": changed}}))
    rebound = direct_session(changed, "conn_one", remotes).grant()
    for other in (reenrolled, rebound):
        for kind, identifier in identifiers:
            with pytest.raises(Refused):
                provider.unseal(other, identifier, kind)

    # Old signed IDs have no authority generation and must also fail closed.
    body = json.dumps(["ws_one", "ops", "message", "INBOX", "12", "34"],
                      separators=(",", ":")).encode()
    legacy = base64.urlsafe_b64encode(hmac.digest(b"k" * 32, body, "sha256") + body).decode().rstrip("=")
    with pytest.raises(Refused):
        provider.unseal(original, legacy, "message")


def test_direct_claims_cannot_follow_a_rebind_or_repeat_unknown_write(profile, monkeypatch):
    rows = {}

    class Claims:
        def execute(self, query, args):
            if query.startswith("INSERT"):
                scope, fingerprint = tuple(args[:4]), args[4]
                if scope in rows:
                    return SimpleNamespace(fetchone=lambda: None)
                rows[scope] = {"fingerprint": fingerprint, "result": None}
                return SimpleNamespace(fetchone=lambda: {"key": scope[-1]})
            if query.startswith("SELECT"):
                return SimpleNamespace(fetchone=lambda: rows.get(tuple(args)))
            if query.startswith("UPDATE"):
                rows[tuple(args[1:])]["result"] = args[0]
                return None
            pytest.fail("unexpected query")

    service = SimpleNamespace(lock_key=b"k" * 32, encrypt=lambda x: x, decrypt=lambda x: x)
    remotes = SimpleNamespace(workspace="ws_one", service=service, db=lambda: nullcontext(Claims()))
    calls = []

    def execute(provider, grant, operation, args):
        calls.append(operation)
        if args["idempotencyKey"] == "unknown":
            raise TimeoutError
        return {"status": "accepted"}

    monkeypatch.setattr(stalwart, "execute", execute)
    args = {"to": ["allowed@example.invalid"], "subject": "Test", "bodyText": "Test",
            "idempotencyKey": "one"}
    first = direct_session(profile, "conn_one", remotes)
    assert first.call_result(("send_email", args), "mail.send_email", approved_recipients=["allowed@example.invalid"]) == {"status": "accepted"}
    assert first.call_result(("send_email", args), "mail.send_email", approved_recipients=["allowed@example.invalid"]) == {"status": "accepted"}
    assert calls == ["send_email"]
    second = direct_session(profile, "conn_two", remotes)
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR"):
        second.call_result(("send_email", args), "mail.send_email", approved_recipients=["allowed@example.invalid"])
    changed = {**profile, "address": "other@example.invalid"}
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", json.dumps({"ws_one": {"ops": changed}}))
    rebound = direct_session(changed, "conn_one", remotes)
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR"):
        rebound.call_result(("send_email", args), "mail.send_email", approved_recipients=["allowed@example.invalid"])
    legacy = {**args, "idempotencyKey": "legacy"}
    rows[("ws_one", "ops", "send_email", "legacy")] = {
        "fingerprint": hmac.digest(service.lock_key, canonical(legacy), "sha256").hex(),
        "result": {"status": "accepted"},
    }
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR"):
        first.call_result(("send_email", legacy), "mail.send_email", approved_recipients=["allowed@example.invalid"])
    unknown = {**args, "idempotencyKey": "unknown"}
    for _ in range(2):
        with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR"):
            first.call_result(("send_email", unknown), "mail.send_email", approved_recipients=["allowed@example.invalid"])
    assert calls == ["send_email", "send_email"]


def legacy_connection(remotes, token, mailbox, package, alias):
    """Seed a connection in the format created by earlier releases."""
    from psycopg.types.json import Jsonb
    from orcheo.core import new_id
    from orcheo.remotes import DEFAULT_TIMEOUT

    with remotes.storage.transaction(write=True) as (conn, state, _):
        remotes.service.authorize(conn, token, "administer")
        remotes.check_names(conn, package, alias)
        p = stalwart.profile(remotes.workspace, mailbox)
        record = {"id": "conn_" + state["committed"]["epoch"] + "_" + new_id(),
                  "kind": "remote", "package": package, "url": p["issuer"],
                  "auth": "oauth", "enabled": True, "disabledTools": [],
                  "timeout": DEFAULT_TIMEOUT, "policyVersion": new_id(),
                  "directMailbox": stalwart.binding(remotes.workspace, mailbox)}
        conn.execute("INSERT INTO connections VALUES (%s,%s,%s)",
                     (remotes.workspace, record["id"], Jsonb(record)))
        conn.execute("INSERT INTO aliases VALUES (%s,%s,%s)", (remotes.workspace, alias, record["id"]))
    snapshot = remotes.listing(record, alias)
    with remotes.storage.transaction(write=True) as (conn, _, _):
        remotes.save_snapshot(conn, snapshot)
        return remotes.view(conn, record)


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
    subject = ["subject-one"]

    def oauth(method, url, **kwargs):
        calls.append((method, url))
        if url.endswith("/auth/token"):
            assert "resource" not in kwargs["form"]
            return 200, {"access_token": "synthetic-access-secret", "refresh_token": "synthetic-refresh-secret",
                         "expires_in": 600, "scope": stalwart.SCOPE + " openid"}
        if url.endswith("/auth/userinfo"):
            return 200, {"email": p["address"], "sub": subject[0]}
        if url.endswith("/auth/revoke"):
            return 200, None
        pytest.fail("unexpected endpoint")

    monkeypatch.setattr("orcheo.remotes.fetch", oauth)
    with pytest.raises(Diagnostic):
        legacy_connection(service.remotes, READER, "ops", "mail", "mail")
    added = legacy_connection(service.remotes, TOKEN, "ops", "mail", "mail")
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

    def session(connection_id):
        with service.storage.transaction() as (conn, _, _):
            record = service.remotes.remote(conn, connection_id)
        return service.remotes.session(record)

    provider = MailProvider({}, service.lock_key)
    original = session(added["id"]).grant()
    old_id = provider.message_id(original, "INBOX", "12", "34")
    credentials = service.remotes.load_credentials(added["id"])
    service.remotes.renew(added["id"], credentials["_credentialVersion"])
    assert session(added["id"]).grant().authority_generation == original.authority_generation
    keyed = {"to": ["allowed@example.invalid"], "subject": "Test", "bodyText": "Synthetic",
             "idempotencyKey": "enrollment-test"}
    with monkeypatch.context() as patch:
        patch.setattr(stalwart, "execute", lambda *a: {"status": "accepted"})
        assert session(added["id"]).call_result(("send_email", keyed), "mail.send_email", approved_recipients=["allowed@example.invalid"])
    # A successful provider exchange for a reassigned address must not replace
    # the existing connection's authority or make its old IDs usable elsewhere.
    subject[0] = "subject-two"
    started = service.remotes.begin_sign_in(TOKEN, added["id"])
    state = parse_qs(urlsplit(started["authorizationUrl"]).query)["state"][0]
    with pytest.raises(Diagnostic, match="SIGN_IN_FAILED"):
        service.remotes.finish_sign_in(TOKEN, state, "code", iss=p["issuer"])
    assert session(added["id"]).grant().authority_generation == original.authority_generation
    assert provider.unseal(original, old_id, "message")
    replacement = legacy_connection(service.remotes, TOKEN, "ops", "mail2", "mail2")
    started = service.remotes.begin_sign_in(TOKEN, replacement["id"])
    state = parse_qs(urlsplit(started["authorizationUrl"]).query)["state"][0]
    service.remotes.finish_sign_in(TOKEN, state, "code", iss=p["issuer"])
    new_grant = session(replacement["id"]).grant()
    assert new_grant.authority_generation != original.authority_generation
    with pytest.raises(Refused):
        provider.unseal(new_grant, old_id, "message")
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR"):
        session(replacement["id"]).call_result(("send_email", keyed), "mail.send_email", approved_recipients=["allowed@example.invalid"])
    subject[0] = "subject-one"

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
    # Exercise the integrated path against this synthetic enrollment and database.
    from datetime import UTC, datetime, timedelta
    from orcheo import mail_tools
    from test_remote import OTHER, READER

    def recipients(self, grant, operation, args):
        return list(args.get("to", []))

    monkeypatch.setattr(Provider, "approval_recipients", recipients, raising=False)
    assert mail_tools.discover(service, READER)["mailboxes"][0]["operations"] == [
        "search_emails", "get_email"]
    args = {"to": ["allowed@example.invalid"], "subject": "Test", "bodyText": "Synthetic"}
    request = {"connection": added["id"], "arguments": args, "requestKey": "direct_request_0001"}
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        mail_tools.call(service, READER, "send_email", {**request, "preview": True})
    preview = mail_tools.call(service, TOKEN, "send_email", {**request, "preview": True})
    approved = {**request, "approval": preview["approval"]}
    assert mail_tools.call(service, TOKEN, "send_email", approved)["status"] == "accepted"
    assert mail_tools.call(service, TOKEN, "send_email", approved)["status"] == "accepted"
    assert dispatched.count(("ops", "send_email")) == 2

    # Pause rejects new direct writes and waits for an admitted send to settle.
    import threading
    from concurrent.futures import ThreadPoolExecutor

    def admin(conn):
        return service.authorize(conn, TOKEN, "administer")

    paused_request = {**request, "requestKey": "direct_pause_0001"}
    paused_request["approval"] = mail_tools.call(
        service, TOKEN, "send_email", {**paused_request, "preview": True}
    )["approval"]
    service.storage.pause(admin, True)
    before = len(dispatched)
    with pytest.raises(Diagnostic, match="WORKSPACE_PAUSED"):
        mail_tools.call(service, TOKEN, "send_email", paused_request)
    assert len(dispatched) == before
    service.storage.pause(admin, False)

    entered, finish, pausing = threading.Event(), threading.Event(), threading.Event()
    original_call = Provider.call

    def blocking_call(self, mailbox, operation, arguments, grant):
        if operation == "send_email":
            entered.set()
            assert finish.wait(10)
        return original_call(self, mailbox, operation, arguments, grant)

    def pause_workspace():
        pausing.set()
        return service.storage.pause(admin, True)

    with monkeypatch.context() as patch:
        patch.setattr(Provider, "call", blocking_call)
        with ThreadPoolExecutor(max_workers=2) as pool:
            sending = pool.submit(mail_tools.call, service, TOKEN, "send_email", paused_request)
            try:
                assert entered.wait(10)
                pausing_future = pool.submit(pause_workspace)
                assert pausing.wait(10)
                from concurrent.futures import TimeoutError
                with pytest.raises(TimeoutError):
                    pausing_future.result(timeout=0.2)
            finally:
                finish.set()
            assert sending.result(timeout=10)["status"] == "accepted"
            assert pausing_future.result(timeout=10)["paused"]
    service.storage.pause(admin, False)

    send_source = """from orcheo import END, START, StateGraph, tool
send = tool("mail.send_email")
graph = StateGraph(inputs={})
graph.add_node("send", send(to=["allowed@example.invalid"], subject="Test", bodyText="Synthetic"))
graph.add_edge(START, "send")
graph.add_edge("send", END)
workflow = graph.compile(name="scheduled-mail", output={})
"""
    candidate = service.resolve(TOKEN, "scheduled-mail", send_source, "new", None)
    lock = candidate["lock"]
    fixture = {"success.json": {
        "inputs": {}, "steps": {"send": {
            "expectTarget": {**target(lock, "send", "mail.send_email"), "connection": "mail"},
            "expectArgs": args, "returns": {"status": "accepted"}}},
        "expectCalls": ["send"], "expectOutputs": {},
    }}
    published = service.publish(TOKEN, "scheduled-mail", send_source, "new", lock,
                                candidate["planDigest"], fixture, candidate["planDigest"])
    from orcheo.compiler import approval
    reviewed = approval(service.workspace, "scheduled-mail", published["revision"],
                        published["planDigest"])
    at = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0)
    schedule = {"recipe": "scheduled-mail", "revision": published["revision"], "inputs": {},
                "approval": reviewed, "at": at.isoformat()}
    scheduled = {**request, "requestKey": "direct_schedule_0001", "schedule": schedule}
    preview = mail_tools.call(service, TOKEN, "send_email", {**scheduled, "preview": True})
    scheduled["approval"] = preview["approval"]
    created = mail_tools.call(service, TOKEN, "send_email", scheduled)
    assert mail_tools.call(service, TOKEN, "send_email", scheduled) == created
    first_id = created["id"]
    assert mail_tools.list_scheduled(service, TOKEN)["scheduled"][0]["status"] == "pending"
    assert mail_tools.list_scheduled(service, OTHER)["scheduled"] == []
    with pytest.raises(Diagnostic, match="TRIGGER_NOT_FOUND"):
        mail_tools.cancel_scheduled(service, OTHER, created["id"], True)
    cancel = mail_tools.cancel_scheduled(service, TOKEN, created["id"], True)
    assert mail_tools.cancel_scheduled(service, TOKEN, created["id"], approval=cancel["approval"])["status"] == "cancelled"

    scheduled["requestKey"] = "direct_schedule_0002"
    scheduled["approval"] = mail_tools.call(service, TOKEN, "send_email",
                                            {**scheduled, "preview": True})["approval"]
    created = mail_tools.call(service, TOKEN, "send_email", scheduled)
    service.triggers.fire_due(at)
    trigger_id = created["id"]
    trigger = service.triggers.get(TOKEN, trigger_id)
    run_id = trigger["lastRun"]
    assert trigger_id in {t["id"] for t in service.triggers.list(TOKEN)["triggers"]}
    assert trigger_id not in {t["id"] for t in service.triggers.list(OTHER)["triggers"]}
    assert run_id in {r["id"] for r in service.list_runs(TOKEN)["runs"]}
    assert run_id not in {r["id"] for r in service.list_runs(OTHER)["runs"]}
    assert all((r["lastRun"] or {}).get("id") != run_id for r in service.recipes(OTHER))
    for read, code in (
        (lambda: service.triggers.get(OTHER, trigger_id), "TRIGGER_NOT_FOUND"),
        (lambda: service.triggers.firings(OTHER, trigger_id), "TRIGGER_NOT_FOUND"),
        (lambda: service.triggers.update(OTHER, trigger_id, {"paused": True}), "TRIGGER_NOT_FOUND"),
        (lambda: service.triggers.delete(OTHER, trigger_id), "TRIGGER_NOT_FOUND"),
        (lambda: service.triggers.rotate_secret(OTHER, trigger_id), "TRIGGER_NOT_FOUND"),
        (lambda: service.get_run(OTHER, run_id), "RUN_NOT_FOUND"),
        (lambda: service.list_runs(OTHER, before=run_id), "RUN_NOT_FOUND"),
    ):
        with pytest.raises(Diagnostic, match=code):
            read()
    assert service.triggers.firings(TOKEN, trigger_id)["firings"]
    for actor, code in ((OTHER, "RUN_NOT_FOUND"), (TOKEN, "ACCESS_DENIED")):
        with pytest.raises(Diagnostic, match=code):
            service.cancel(actor, run_id)
    with pytest.raises(Diagnostic, match="MAIL_APPROVAL_INVALID"):
        mail_tools.cancel_scheduled(service, TOKEN, trigger_id)
    assert service.get_run(TOKEN, run_id)["state"] == "queued"
    cancel = mail_tools.cancel_scheduled(service, TOKEN, created["id"], True)
    assert cancel["status"] == "queued"
    assert mail_tools.cancel_scheduled(service, TOKEN, created["id"], approval=cancel["approval"])["status"] == "cancelled"
    assert any(e.get("run") == run_id for e in service.list_events(TOKEN)["events"])
    assert all(e.get("run") != run_id and e.get("trigger") != trigger_id
               for e in service.list_events(OTHER)["events"])
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.triggers.update(TOKEN, created["id"], {"paused": False})
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.triggers.delete(TOKEN, created["id"])

    scheduled["requestKey"] = "direct_schedule_0003"
    scheduled["approval"] = mail_tools.call(service, TOKEN, "send_email",
                                            {**scheduled, "preview": True})["approval"]
    created = mail_tools.call(service, TOKEN, "send_email", scheduled)
    service.triggers.fire_due(at)
    work(service)
    cancel = mail_tools.cancel_scheduled(service, TOKEN, created["id"], True)
    assert cancel["status"] == "dispatched_or_unknown"
    assert mail_tools.cancel_scheduled(service, TOKEN, created["id"], approval=cancel["approval"])["status"] == "dispatched_or_unknown"
    assert cancel["at"] == at.isoformat()

    # A workflow using the same direct transport obeys the pause fence too.
    from orcheo.core import new_id

    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    run = service.submit(TOKEN, "scheduled-mail", published["revision"], {},
                         ["send"], reviewed, key)
    entered.clear()
    finish.clear()
    pausing.clear()
    with monkeypatch.context() as patch:
        patch.setattr(Provider, "call", blocking_call)
        with ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(work, service)
            try:
                assert entered.wait(10)
                pausing_future = pool.submit(pause_workspace)
                assert pausing.wait(10)
                with pytest.raises(TimeoutError):
                    pausing_future.result(timeout=0.2)
            finally:
                finish.set()
            running.result(timeout=10)
            assert pausing_future.result(timeout=10)["paused"]
    service.storage.pause(admin, False)
    assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"

    # Policy revocation waits for an admitted dispatch, while new calls
    # observe the changed policy before they can dispatch.
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    entered, release = threading.Event(), threading.Event()
    original_call = Provider.call

    def blocking_call(self, mailbox, operation, arguments, grant):
        entered.set()
        assert release.wait(10)
        return original_call(self, mailbox, operation, arguments, grant)

    pending = {**request, "requestKey": "direct_race_00001"}
    pending["approval"] = mail_tools.call(service, TOKEN, "send_email",
                                          {**pending, "preview": True})["approval"]
    change = {"disabledTools": ["mail.send_email"]}
    impact = service.remotes.update(TOKEN, added["id"], {**change, "dryRun": True})
    monkeypatch.setattr(Provider, "call", blocking_call)
    with ThreadPoolExecutor(max_workers=2) as pool:
        sending = pool.submit(mail_tools.call, service, TOKEN, "send_email", pending)
        try:
            assert entered.wait(5)
            disabling = pool.submit(service.remotes.update, TOKEN, added["id"],
                                    {**change, "acceptImpact": impact["impactDigest"]})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with service.storage.connect() as conn:
                    current = service.remotes.remote(conn, added["id"])
                if current["disabledTools"]:
                    break
                time.sleep(0.01)
            assert current["disabledTools"] and not disabling.done()
            with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
                mail_tools.call(service, TOKEN, "send_email", pending)
        finally:
            release.set()
        assert sending.result(timeout=5)["status"] == "accepted"
        assert disabling.result(timeout=5)["connection"]["disabledTools"] == ["mail.send_email"]

    # Disconnect the unused replacement too, so no send-capable mailbox
    # remains when exercising MCP discovery for historical schedules.
    impact = service.remotes.disconnect(TOKEN, replacement["id"], dry_run=True)
    service.remotes.disconnect(TOKEN, replacement["id"], accept=impact["impactDigest"])
    impact = service.remotes.disconnect(TOKEN, added["id"], dry_run=True)
    disconnected = service.remotes.disconnect(TOKEN, added["id"], accept=impact["impactDigest"])
    assert disconnected["revoked"] is True
    assert calls[-1] == ("POST", p["issuer"] + "/auth/revoke")

    # Closing and removing schedules remains possible after disconnect. The
    # signed removal choice cannot be added to a cancellation approval.
    from orcheo.api import dispatch
    from orcheo.mcp_server import Server, listing

    def mail_server(token):
        server = Server()
        monkeypatch.setattr(server, "visible", lambda: listing({"read", "execute", "token"}))
        monkeypatch.setattr(server, "api", lambda method, path, body=None, **kwargs:
                            dispatch(service, method, path, body or {}, token))
        return server

    creator = mail_server(TOKEN)
    other = mail_server(OTHER)
    assert mail_tools.discover(service, TOKEN)["scheduled"] is False
    listed = creator.call_tool({"name": "list_scheduled_emails"}, None)
    assert not listed["isError"]
    assert trigger_id in {item["id"] for item in listed["structuredContent"]["scheduled"]}
    assert other.call_tool({"name": "list_scheduled_emails"}, None)["structuredContent"]["scheduled"] == []
    denied = other.call_tool({"name": "cancel_scheduled_email", "arguments": {
        "id": trigger_id, "preview": True}}, None)
    assert denied["isError"]
    preview = creator.call_tool({"name": "cancel_scheduled_email", "arguments": {
        "id": trigger_id, "preview": True, "remove": True}}, None)
    assert not preview["isError"]
    assert trigger_id in {item["id"] for item in mail_tools.list_scheduled(service, TOKEN)["scheduled"]}
    assert mail_tools.list_scheduled(service, OTHER)["scheduled"] == []
    cancel = mail_tools.cancel_scheduled(service, TOKEN, trigger_id, preview=True)
    with pytest.raises(Diagnostic, match="MAIL_APPROVAL_INVALID"):
        mail_tools.cancel_scheduled(service, TOKEN, trigger_id, approval=cancel["approval"], remove=True)
    removal = mail_tools.cancel_scheduled(service, TOKEN, trigger_id, preview=True, remove=True)
    assert mail_tools.cancel_scheduled(service, TOKEN, trigger_id,
                                       approval=removal["approval"], remove=True)["removed"]
    assert service.get_run(TOKEN, run_id)["state"] == "cancelled"
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        service.get_run(OTHER, run_id)
    cancel = mail_tools.cancel_scheduled(service, TOKEN, created["id"], preview=True)
    assert mail_tools.cancel_scheduled(service, TOKEN, created["id"],
                                       approval=cancel["approval"])["status"] == "dispatched_or_unknown"
    preview = service.preview_workflow_deletion(TOKEN, "scheduled-mail")
    assert preview["triggerCount"] == 2
    # A publisher can delete the workflow after its creator removes the
    # schedules, without acquiring access to their private history.
    publisher = "publisher-token-for-isolated-tests-test-secret"
    service.change_grant(TOKEN, "publisher", ["read", "publish"], credential=publisher)
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        service.get_run(publisher, run_id)
    for id in (created["id"], first_id):
        # A closed schedule still blocks deletion until it's removed.
        with pytest.raises(Diagnostic, match="WORKFLOW_IN_USE"):
            service.preview_workflow_deletion(publisher, "scheduled-mail")
        removal = mail_tools.cancel_scheduled(service, TOKEN, id, preview=True, remove=True)
        assert mail_tools.cancel_scheduled(service, TOKEN, id,
                                           approval=removal["approval"], remove=True)["removed"]
    preview = service.preview_workflow_deletion(publisher, "scheduled-mail")
    assert service.delete_workflow(publisher, "scheduled-mail", preview["confirmation"])["deleted"]
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        service.get_run(OTHER, run_id)
    assert all(e.get("run") != run_id and e.get("trigger") != trigger_id
               for e in service.list_events(OTHER)["events"])
