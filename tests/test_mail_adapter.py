"""Synthetic mailbox adapter, authorization and dispatch checks."""
import json
import threading
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from orcheo import mailbox_integration as integration
from orcheo.core import Diagnostic
from orcheo.mail_adapter import Grant, Grants, Refused, TOOLS, create_app
from orcheo.mail_provider import MailProvider, public_socket


TOKEN = "a" * 40
OTHER = "b" * 40
ORIGIN = "https://mail.example.invalid"


def grant(workspace="ws_one", mailbox="mb_one"):
    return Grant(workspace, mailbox, ORIGIN, "v1", tuple(TOOLS), ("allowed@example.invalid",))


class Fake:
    def __init__(self):
        self.calls = []
        self.failure = False

    def call(self, mailbox, operation, arguments, binding):
        self.calls.append((binding.workspace, mailbox, operation, arguments))
        if self.failure:
            raise OSError("private provider failure")
        return {"status": "accepted"}


@pytest.fixture
def setup(mail_grants):
    grants = mail_grants()
    grants.issue(TOKEN, grant())
    grants.issue(OTHER, grant("ws_two", "mb_two"))
    provider = Fake()
    return grants, provider, TestClient(create_app(grants, provider))


def rpc(client, token, name, args):
    return client.post("/mcp", headers={"Authorization": "Bearer " + token},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": args}})


def test_cli_hides_database_connection_errors(monkeypatch, capsys):
    import psycopg
    from orcheo import mail_adapter

    monkeypatch.setattr("sys.argv", ["orcheo-mail-adapter", "--database-env", "MAIL_TEST_DSN",
                                     "revoke"])
    monkeypatch.setenv("MAIL_TEST_DSN", "synthetic-secret")

    def fail(dsn):
        raise psycopg.OperationalError(dsn)

    monkeypatch.setattr(mail_adapter, "Grants", fail)
    with pytest.raises(SystemExit) as exc:
        mail_adapter.main()
    assert exc.value.code == 2
    assert "synthetic-secret" not in capsys.readouterr().err


def test_authenticated_binding_and_cross_workspace(setup):
    grants, provider, client = setup
    assert client.get("/.well-known/orcheo-mailbox-binding").status_code == 401
    result = client.get("/.well-known/orcheo-mailbox-binding",
                        headers={"Authorization": "Bearer " + TOKEN}).json()
    assert result == {"workspaceId": "ws_one", "mailboxId": "mb_one",
                      "adapterOrigin": ORIGIN, "adapterPolicyVersion": "v1"}
    assert rpc(client, TOKEN, "search_emails", {"folder": "INBOX", "limit": 1,
                                                 "account_id": "mb_two"}).status_code == 403
    assert not provider.calls
    assert rpc(client, OTHER, "list_email_folders", {}).status_code == 200
    assert provider.calls[0][:2] == ("ws_two", "mb_two")
    grants.revoke(OTHER)
    assert rpc(client, OTHER, "list_email_folders", {}).status_code == 403
    assert len(provider.calls) == 1


def test_recipient_checks_and_durable_claims(setup):
    grants, provider, client = setup
    args = {"to": ["allowed@example.invalid"], "subject": "Test", "bodyText": "Synthetic",
            "idempotencyKey": "request-1"}
    assert rpc(client, TOKEN, "send_email", {**args, "bcc": ["other@example.invalid"]}).status_code == 403
    assert rpc(client, TOKEN, "send_email", {**args, "subject": "bad\r\nBcc: x"}).status_code == 403
    assert rpc(client, TOKEN, "send_email", args).status_code == 200
    assert rpc(client, TOKEN, "send_email", args).status_code == 200
    assert rpc(client, TOKEN, "send_email", {**args, "bodyText": "changed"}).status_code == 403
    assert len(provider.calls) == 1
    provider.failure = True
    second = {**args, "idempotencyKey": "request-2"}
    response = rpc(client, TOKEN, "send_email", second)
    assert response.status_code == 503
    assert "private provider failure" not in response.text
    provider.failure = False
    assert rpc(client, TOKEN, "send_email", second).status_code == 403
    assert len(provider.calls) == 2


def test_concurrent_keyed_send_is_claimed_once(mail_grants):
    grants = mail_grants()
    grants.issue(TOKEN, grant())
    other = mail_grants()
    started, release = threading.Event(), threading.Event()
    calls = []

    class Blocking:
        def call(self, *args):
            calls.append(args)
            started.set()
            assert release.wait(5)
            return {"status": "accepted"}

    args = {"to": ["allowed@example.invalid"], "subject": "Test", "bodyText": "Synthetic",
            "idempotencyKey": "concurrent"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(grants.call, TOKEN, Blocking(), "send_email", args)
        assert started.wait(5)
        try:
            with pytest.raises(Refused):
                pool.submit(other.call, TOKEN, Blocking(), "send_email", args).result(3)
        finally:
            release.set()
        assert running.result(5) == {"status": "accepted"}
    assert other.call(TOKEN, Blocking(), "send_email", args) == {"status": "accepted"}
    assert len(calls) == 1


def test_revoke_waits_for_started_operation(setup):
    grants, _, _ = setup
    started, release, revoked = threading.Event(), threading.Event(), threading.Event()

    class Blocking:
        def call(self, *args):
            started.set()
            assert release.wait(5)
            return {"status": "accepted"}

    def revoke():
        grants.revoke(TOKEN)
        revoked.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(grants.call, TOKEN, Blocking(), "list_email_folders", {})
        assert started.wait(5)
        revoking = pool.submit(revoke)
        assert not revoked.wait(0.1)
        release.set()
        running.result(5)
        revoking.result(5)
    with pytest.raises(Refused):
        grants.call(TOKEN, Blocking(), "list_email_folders", {})


@pytest.mark.parametrize("mutation", ["revoke", "rotate"])
@pytest.mark.parametrize("keyed", [False, True])
def test_waiting_policy_change_closes_admission(mail_grants, mutation, keyed):
    grants = mail_grants()
    grants.issue(TOKEN, grant())
    started, release = threading.Event(), threading.Event()
    gate_held, arriving = threading.Event(), threading.Event()
    late_provider = Fake()

    class Writer(Grants):
        @contextmanager
        def admission_lock(self, db):
            with super().admission_lock(db):
                gate_held.set()
                yield

    class LateReader(Grants):
        @contextmanager
        def admission_lock(self, db):
            # Prove the writer owns admission before allowing it to drain.
            assert not db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
                                  (self.lock_key("admission"),)).fetchone()[0]
            arriving.set()
            with super().admission_lock(db):
                yield

    writer, reader = mail_grants(Writer), mail_grants(LateReader)

    class Blocking:
        def call(self, *args):
            started.set()
            assert release.wait(5)
            return {"status": "accepted"}

    def change():
        if mutation == "revoke":
            writer.revoke(TOKEN)
        else:
            old = grant()
            writer.issue(OTHER, Grant(old.workspace, old.mailbox, old.origin, "v2",
                                      old.operations, old.recipients))

    name = "send_email" if keyed else "list_email_folders"
    args = ({"to": ["allowed@example.invalid"], "subject": "Test", "bodyText": "Synthetic",
             "idempotencyKey": "request-1"} if keyed else {})
    with ThreadPoolExecutor(max_workers=3) as pool:
        running = pool.submit(grants.call, TOKEN, Blocking(), name, args)
        try:
            assert started.wait(5)
            # Provider I/O must not hold the SQLite transaction.
            with grants.transaction() as db:
                assert db.execute("SELECT 1").fetchone() == (1,)
            changing = pool.submit(change)
            assert gate_held.wait(5)
            late = pool.submit(reader.call, TOKEN, late_provider, name, args)
            assert arriving.wait(5)
            assert not changing.done()
        finally:
            release.set()
        assert running.result(5) == {"status": "accepted"}
        changing.result(5)
        with pytest.raises(Refused):
            late.result(5)
    assert not late_provider.calls


def test_ids_are_bound_to_workspace_mailbox_and_kind():
    provider = MailProvider({}, b"k" * 32)
    identifier = provider.message_id(grant(), "INBOX", "12", "34")
    assert provider.unseal(grant(), identifier, "message") == ["INBOX", "12", "34"]
    for binding in (grant("ws_two"), grant("ws_one", "mb_two")):
        with pytest.raises(Refused):
            provider.unseal(binding, identifier, "message")
    with pytest.raises(Refused):
        provider.unseal(grant(), identifier, "attachment")
    with pytest.raises(Refused):
        provider.unseal(grant(), "x" + identifier, "message")


def test_foreign_id_rejected_before_fetch():
    provider = MailProvider({("ws_one", "mb_one"): {}}, b"k" * 32)
    identifier = provider.message_id(grant("ws_two", "mb_two"), "INBOX", "12", "34")

    class NoCalls:
        def __getattr__(self, name):
            raise AssertionError("foreign ID reached IMAP")

    with pytest.raises(Refused):
        provider.resolve(NoCalls(), grant(), identifier)
    provider.imap = lambda *a: pytest.fail("foreign ID opened an IMAP connection")
    with pytest.raises(Refused):
        provider.call("mb_one", "get_email", {"messageId": identifier}, grant())


def test_binding_enrollment_and_dispatch(monkeypatch):
    monkeypatch.setenv("ORCHEO_MAILBOX_ADAPTERS",
                       json.dumps({ORIGIN: {"ws_one": ["mb_one"]}}))
    binding = grant().binding()
    monkeypatch.setattr(integration, "fetch", lambda *a, **k: (200, binding))
    record = {"id": "conn_one", "url": ORIGIN + "/mcp", "auth": "token",
              "enabled": True, "policyVersion": "conn_v1",
              "mailbox": integration.enroll(ORIGIN + "/mcp", "Bearer " + TOKEN, "ws_one")}
    integration.dispatch(record, "ws_one", "Bearer " + TOKEN)
    with pytest.raises(Diagnostic):
        integration.enroll(ORIGIN + "/mcp", "Bearer " + TOKEN, "ws_two")
    with pytest.raises(Diagnostic):
        integration.check_record({k: v for k, v in record.items() if k != "mailbox"}, "ws_one")
    binding["adapterPolicyVersion"] = "v2"
    with pytest.raises(Diagnostic):
        integration.dispatch(record, "ws_one", "Bearer " + TOKEN)
    monkeypatch.delenv("ORCHEO_MAILBOX_ADAPTERS")
    with pytest.raises(Diagnostic):
        integration.check_record(record, "ws_one")


def test_compose_keeps_bcc_out_of_outgoing_headers():
    provider = MailProvider({}, b"k" * 32)
    binding = Grant("ws_one", "mb_one", ORIGIN, "v1", tuple(TOOLS),
                    ("allowed@example.invalid", "blind@example.invalid"))
    args = {"to": ["allowed@example.invalid"], "bcc": ["blind@example.invalid"],
            "subject": "Synthetic", "bodyText": "Test"}
    config = {"address": "sender@example.invalid"}
    message, recipients = provider.compose_fields(config, binding, args)
    assert "Bcc" not in message and len(recipients) == 2
    draft, _ = provider.compose_fields(config, binding, args, draft=True)
    assert draft["Bcc"] == "blind@example.invalid"


def test_private_dns_is_rejected(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k:
                        [(2, 1, 6, "", ("127.0.0.1", 993))])
    with pytest.raises(Refused):
        public_socket("example.invalid", 993)


@contextmanager
def tls_adapter(mail_grants, tmp_path, monkeypatch, workspace, operations=("list_email_folders",), recipients=(), oauth_factory=None):
    """Exercise the actual Orcheo HTTP client against the synthetic adapter."""
    import ipaddress
    import socket
    import time
    from datetime import UTC, datetime, timedelta

    import uvicorn
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    origin = "https://127.0.0.1:" + str(sock.getsockname()[1])
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem = tmp_path / "server.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    monkeypatch.setenv("ORCHEO_MAILBOX_ADAPTERS", json.dumps({origin: {workspace: ["mb_one"]}}))
    grants = mail_grants()
    grants.issue(TOKEN, Grant(workspace, "mb_one", origin, "v1", operations, recipients))
    provider = Fake()
    oauth = oauth_factory(origin, grants) if oauth_factory else None
    server = uvicorn.Server(uvicorn.Config(create_app(grants, provider, oauth), ssl_certfile=str(pem),
                                          log_config=None, access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(500):
            if server.started:
                break
            time.sleep(0.01)
        assert server.started
        yield origin, grants, provider
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


def test_real_mcp_transport_with_local_tls(mail_grants, tmp_path, monkeypatch):
    from orcheo.remote import HTTPSession, fingerprint
    from orcheo.remotes import StaticAuth

    with tls_adapter(mail_grants, tmp_path, monkeypatch, "ws_one") as (origin, grants, provider):
        url = origin + "/mcp"
        record = {"id": "conn_one", "url": url, "auth": "token", "enabled": True,
                  "policyVersion": "conn_v1", "mailbox": integration.enroll(url, "Bearer " + TOKEN, "ws_one")}
        integration.dispatch(record, "ws_one", "Bearer " + TOKEN)
        session = HTTPSession(url, StaticAuth(TOKEN))
        try:
            tools = session.list_tools()
            session.prepare({"mail.list_email_folders": fingerprint(tools["list_email_folders"])},
                            {"mail.list_email_folders": {}})
            handle = session.send_call("mail.list_email_folders", {})
            assert session.call_result(handle, "mail.list_email_folders") == {"status": "accepted"}
            assert provider.calls[0][:3] == ("ws_one", "mb_one", "list_email_folders")
            grants.revoke(TOKEN)
            with pytest.raises(Diagnostic):
                integration.dispatch(record, "ws_one", "Bearer " + TOKEN)
        finally:
            session.close()


def test_policy_rotation_invalidates_old_tokens(mail_grants):
    grants = mail_grants()
    first = grant()
    grants.issue(TOKEN, first)
    grants.issue(OTHER, first)
    changed = Grant(first.workspace, first.mailbox, first.origin, "v2",
                    ("list_email_folders",), ())
    grants.issue("c" * 40, changed)
    with pytest.raises(Refused):
        grants.call(TOKEN, Fake(), "list_email_folders", {})
    with pytest.raises(Refused):
        grants.issue("d" * 40, first)
    with pytest.raises(Refused):
        grants.issue("e" * 40, Grant(first.workspace, first.mailbox, first.origin, "v2",
                                      ("send_email",), ()))
    grants.revoke("c" * 40)
    with pytest.raises(Refused):
        grants.issue("f" * 40, changed)


def test_read_only_peek_and_stale_generation():
    from email import policy
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "sender@example.invalid"
    msg["Subject"] = "Synthetic"
    msg.set_content("Body")
    raw = msg.as_bytes(policy=policy.SMTP)

    class IMAP:
        generation = b"12"

        def __init__(self):
            self.commands = []

        def select(self, folder, readonly):
            self.commands.append(("select", folder, readonly))
            return "OK", [b"1"]

        def response(self, name):
            if name == "UIDNEXT":
                return name, [b"35"]
            return name, [self.generation]

        def uid(self, command, *args):
            self.commands.append((command, *args))
            if command == "SEARCH":
                return "OK", [b"34"]
            if command == "FETCH":
                if "HEADER" in args[1]:
                    header = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                    prefix = f"1 (UID 34 RFC822.SIZE {len(raw)} BODY[HEADER]<0> {{{len(header)}}}".encode()
                    return "OK", [(prefix, header), b")"]
                if args[1] == "(RFC822.SIZE)":
                    return "OK", [f"1 (RFC822.SIZE {len(raw)})".encode()]
                return "OK", [(b"1 (BODY[])", raw)]
            raise AssertionError("read attempted a write")

    client = IMAP()
    provider = MailProvider({}, b"k" * 32)
    result = provider.search(client, grant(), {"folder": "INBOX", "limit": 1})
    mid = result["items"][0]["messageId"]
    assert provider.read_message(client, grant(), mid, {})["bodyText"].strip() == "Body"
    assert all(c[2] for c in client.commands if c[0] == "select")
    assert any("BODY.PEEK" in str(c) for c in client.commands)
    client.generation = b"13"
    with pytest.raises(Refused):
        provider.read_message(client, grant(), mid, {})


def test_derived_recipient_rejected_before_send():
    from email.message import EmailMessage

    message = EmailMessage()
    message["From"] = "unapproved@example.invalid"
    message.set_content("Synthetic")
    provider = MailProvider({}, b"k" * 32)
    provider.get_original = lambda *a: message
    with pytest.raises(Refused):
        provider.reply_or_forward(None, {"address": "own@example.invalid"}, grant(),
                                  "reply_to_email", {"messageId": "id", "bodyText": "Reply"})


def test_pdf_extraction_is_bounded():
    import io
    from pypdf import PdfWriter
    from orcheo.mail_pdf import extract

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    output = io.BytesIO()
    writer.write(output)
    assert extract(output.getvalue(), 500) == ""
    with pytest.raises(Refused):
        extract(b"invalid pdf", 500)


def test_mailbox_workflow_with_database(mail_grants, tmp_path, monkeypatch):
    import os
    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from test_remote import TOKEN as operator, workspace, work
    from orcheo.compiler import approval
    from orcheo.core import new_id

    service = workspace(tmp_path)
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1]
              / "project/examples/mail_report.py").read_text()
    with tls_adapter(mail_grants, tmp_path, monkeypatch, service.workspace, ("send_email",),
                     ("reports@example.invalid",)) as (origin, grants, provider):
        connection = service.remotes.add(operator, origin + "/mcp", "mail_ops", "ops-mail", TOKEN)
        candidate = service.resolve(operator, "mail-report", source, "new")
        pin = candidate["lock"]["plan"]["steps"]["notify"]["pin"]
        assert pin["mailbox"]["mailboxId"] == "mb_one"
        fixture = {"success.json": {
            "inputs": {"summary": "Synthetic report"},
            "steps": {"notify": {
                "expectTarget": {"tool": "mail_ops.send_email", "connection": "ops-mail",
                                 "connectionId": connection["id"]},
                "expectArgs": {"to": ["reports@example.invalid"], "subject": "Daily report",
                               "bodyText": "Synthetic report"},
                "returns": {"status": "accepted"},
            }},
            "expectCalls": ["notify"], "expectOutputs": {},
        }}
        published = service.publish(operator, "mail-report", source, "new", candidate["lock"],
                                    candidate["planDigest"], fixture, candidate["planDigest"])
        reviewed = approval(service.workspace, "mail-report", published["revision"], published["planDigest"])

        def submit():
            key = service.epoch(operator)["epoch"] + ":" + new_id()
            return service.submit(operator, "mail-report", published["revision"],
                                  {"summary": "Synthetic report"}, ["notify"], reviewed, key)

        run = submit()
        work(service)
        assert service.get_run(operator, run["id"])["state"] == "succeeded"
        assert len(provider.calls) == 1
        from datetime import UTC, datetime, timedelta
        clock = datetime(2030, 1, 1, tzinfo=UTC)
        service.triggers.clock = lambda: clock
        trigger = service.triggers.create(operator, {
            "recipe": "mail-report", "revision": published["revision"], "approval": reviewed,
            "inputs": {"summary": "Private synthetic report"},
            "schedule": {"dtstart": "2030-01-01T00:01", "timezone": "UTC"},
        })
        assert trigger["inputsProtected"] and "inputs" not in trigger
        webhook = service.triggers.create(operator, {
            "recipe": "mail-report", "revision": published["revision"], "approval": reviewed,
            "inputs": {"summary": "Private synthetic webhook report"},
            "webhook": {"scheme": "bearer"},
        })
        preview = service.triggers.map(operator, webhook["id"], {"delivery": {}})
        assert preview["outcome"] == "started" and preview["inputs"] is None
        assert "Private synthetic webhook report" not in json.dumps(preview)
        def invalid_inputs(*args):
            raise Diagnostic("INVALID_INPUT", path="/inputs/Private synthetic webhook report")
        with monkeypatch.context() as patch:
            patch.setattr("orcheo.triggers.validate_inputs", invalid_inputs)
            rejected = service.triggers.map(operator, webhook["id"], {"delivery": {}})
        assert rejected["diagnostics"] == [{"code": "INVALID_INPUT"}]
        assert "Private synthetic webhook report" not in json.dumps(rejected)
        with service.storage.transaction() as (conn, _, _):
            stored = conn.execute("SELECT record FROM triggers WHERE workspace_id=%s AND id=%s",
                                  (service.workspace, trigger["id"])).fetchone()["record"]
        assert "Private synthetic report" not in json.dumps(stored)
        service.triggers.update(operator, trigger["id"], {"inputs": {"summary": "Updated report"}})
        clock += timedelta(minutes=1, seconds=1)
        [firing] = service.triggers.fire_due()
        assert firing["outcome"] == "started"
        work(service)
        assert service.get_run(operator, firing["run"])["state"] == "succeeded"
        assert len(provider.calls) == 2
        assert provider.calls[-1][3]["bodyText"] == "Updated report"
        assert service.triggers.get(operator, trigger["id"])["schedule"]["next"] is None
        pending = submit()
        grants.revoke(TOKEN)
        work(service)
        assert service.get_run(operator, pending["id"])["state"] != "succeeded"
        assert len(provider.calls) == 2


def test_slow_provider_does_not_hold_database_transaction(setup):
    grants, _, _ = setup
    started, release = threading.Event(), threading.Event()

    class Blocking:
        def call(self, *args):
            started.set()
            assert release.wait(5)
            return {"status": "accepted"}

    class Fast:
        def call(self, *args):
            return {"status": "accepted"}

    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(grants.call, TOKEN, Blocking(), "list_email_folders", {})
        assert started.wait(5)
        try:
            assert pool.submit(grants.call, TOKEN, Fast(), "list_email_folders", {}).result(2) == {
                "status": "accepted"
            }
        finally:
            release.set()
        running.result(5)
