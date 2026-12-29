"""Offline checks for mailbox OAuth discovery, binding and authorization."""
import time

import pytest
from starlette.testclient import TestClient

from legacy_mail_adapter import create_app
from orcheo.mail_contracts import Grant, Refused, TOOLS
from legacy_mail_oauth import MailOAuth, OAuthSubject

ORIGIN = "https://mail.example.invalid"
ISSUER = "https://identity.example.invalid/realm"
CONFIG = {"origin": ORIGIN, "issuer": ISSUER,
          "introspectionEndpoint": "https://identity.example.invalid/introspect",
          "clientId": "mail-resource", "clientSecretEnv": "TEST_INTROSPECTION_SECRET"}


class Provider:
    def __init__(self):
        self.calls = []

    def call(self, mailbox, operation, arguments, grant):
        self.calls.append((mailbox, operation, grant.workspace))
        return {"ok": True}


@pytest.fixture
def setup(mail_grants, monkeypatch):
    monkeypatch.setenv("TEST_INTROSPECTION_SECRET", "synthetic-secret")
    now = int(time.time())
    claims = {"active": True, "iss": ISSUER, "sub": "person-one", "aud": ORIGIN + "/mcp",
              "scope": "mailbox", "iat": now, "exp": now + 300, "token_type": "Bearer"}
    calls = []

    def introspect(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return 200, claims

    monkeypatch.setattr("legacy_mail_oauth.fetch", introspect)
    grants = mail_grants()
    grant = Grant("ws_one", "mb_one", ORIGIN, "v1", ("list_email_folders",), ())
    grants.bind(OAuthSubject(ISSUER, "person-one"), grant)
    # A token issued after binding is required.
    claims["iat"] = int(time.time()) + 1
    claims["exp"] = claims["iat"] + 300
    frozen = claims["iat"] + 1
    monkeypatch.setattr("legacy_mail_oauth.time.time", lambda: frozen)
    provider = Provider()
    client = TestClient(create_app(grants, provider, MailOAuth(CONFIG)))
    return client, grants, grant, claims, provider, calls


def rpc(client, token="synthetic-access", name="list_email_folders", args=None):
    return client.post("/mcp", headers={"Authorization": "Bearer " + token},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": args or {}}})


def test_discovery_binding_and_scoped_tools(setup):
    client, grants, grant, claims, provider, calls = setup
    response = client.post("/mcp", json={})
    assert response.status_code == 401
    assert "oauth-protected-resource/mcp" in response.headers["www-authenticate"]
    metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert metadata["resource"] == ORIGIN + "/mcp"
    assert metadata["authorization_servers"] == [ISSUER]
    assert metadata["scopes_supported"] == ["mailbox"]
    headers = {"Authorization": "Bearer synthetic-access"}
    binding = client.get("/.well-known/orcheo-mailbox-binding", headers=headers)
    assert binding.json() == grant.binding()
    listing = client.post("/mcp", headers=headers,
                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
    assert [t["name"] for t in listing["result"]["tools"]] == ["list_email_folders"]
    assert rpc(client).status_code == 200
    assert provider.calls == [("mb_one", "list_email_folders", "ws_one")]
    assert rpc(client, name="send_email").status_code == 403
    assert all(c[1] == CONFIG["introspectionEndpoint"] for c in calls)
    assert all(c[2]["headers"]["Authorization"].startswith("Basic ") for c in calls)
    assert all(c[2]["form"]["token"] == "synthetic-access" for c in calls)
    claims["sub"] = "unbound-person"
    assert rpc(client).status_code == 403
    claims["sub"] = "person-one"
    grants.unbind(OAuthSubject(ISSUER, "person-one"))
    assert rpc(client).status_code == 403


@pytest.mark.parametrize("change", [
    {"active": False}, {"iss": "https://other.example.invalid"},
    {"aud": "https://other.example.invalid/mcp"}, {"exp": 0}, {"scope": "other"},
    {"sub": ""}, {"iat": None}, {"token_type": "DPoP"},
])
def test_invalid_introspection_fails_closed(setup, change):
    client, _, _, claims, provider, _ = setup
    claims.update(change)
    assert rpc(client).status_code == 401
    assert not provider.calls
    assert client.get("/.well-known/orcheo-mailbox-binding",
                      headers={"Authorization": "Bearer synthetic-access"}).status_code == 401


def test_rebinding_requires_new_policy_and_fresh_authentication(setup, monkeypatch):
    client, grants, grant, claims, provider, _ = setup
    subject = OAuthSubject(ISSUER, "person-one")
    grants.unbind(subject)
    with pytest.raises(Refused):
        grants.bind(subject, grant)
    updated = Grant("ws_one", "mb_one", ORIGIN, "v2", ("list_email_folders",), ())
    grants.bind(subject, updated)
    with pytest.raises(Refused):
        grants.bind(OAuthSubject(ISSUER, "another-person"), grant)
    with pytest.raises(Refused):
        grants.issue("x" * 40, grant)
    assert rpc(client).status_code == 403
    with pytest.raises(Refused):
        grants.bind(subject, Grant("ws_other", "mb_other", ORIGIN, "v3", ("list_email_folders",), ()))
    old_auth = claims["iat"]
    claims["iat"] += 4
    monkeypatch.setattr("legacy_mail_oauth.time.time", lambda: claims["iat"] + 1)
    claims["auth_time"] = old_auth
    assert rpc(client).status_code == 403
    claims["auth_time"] = claims["iat"]
    assert rpc(client).status_code == 200
    assert len(provider.calls) == 1


def test_legacy_tool_names_and_effects():
    expected = {
        "list_email_folders", "search_emails", "get_email", "get_email_thread",
        "find_email_contacts", "get_email_event_details", "read_email_attachment",
        "download_email_attachment", "mark_emails_read", "mark_emails_unread",
        "manage_email_messages", "save_email_draft", "send_email_draft", "send_email",
        "reply_to_email", "forward_email", "respond_to_email_invitation",
    }
    assert set(TOOLS) == expected
    assert TOOLS["mark_emails_read"][1] is False
    assert TOOLS["mark_emails_unread"][1] is False
    assert TOOLS["send_email"][1] is False
    assert TOOLS["search_emails"][1] is True


def test_orcheo_oauth_enrollment_pins_mailbox_and_executes(mail_grants, tmp_path, monkeypatch):
    import json
    import os
    from urllib.parse import parse_qs, urlsplit

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from orcheo import remotes
    from orcheo.core import Diagnostic, new_id
    from orcheo.compiler import approval
    from pathlib import Path
    from test_mail_adapter import tls_adapter
    from test_remote import TOKEN, workspace, work

    service = workspace(tmp_path)
    claims = {}
    tokens = {"synthetic-access": claims}
    monkeypatch.setenv("TEST_INTROSPECTION_SECRET", "synthetic-secret")

    def introspect(*args, **kwargs):
        return 200, tokens.get(kwargs["form"]["token"], {"active": False})

    monkeypatch.setattr("legacy_mail_oauth.fetch", introspect)

    def factory(origin, grants):
        grants.bind(OAuthSubject(ISSUER, "person-one"),
                    Grant(service.workspace, "mb_one", origin, "v1", ("send_email",), ("reports@example.invalid",)))
        config = {**CONFIG, "origin": origin}
        # The local TLS adapter is synthetic. Wait until a new token can be
        # issued after the binding's not-before second.
        time.sleep(1.05)
        claims.update(active=True, iss=ISSUER, sub="person-one", aud=origin + "/mcp",
                      scope="mailbox", iat=int(time.time()), exp=int(time.time()) + 300)
        return MailOAuth(config)

    with tls_adapter(mail_grants, tmp_path, monkeypatch, service.workspace, ("send_email",),
                     ("reports@example.invalid",), oauth_factory=factory) as (origin, grants, provider):
        original_fetch = remotes.fetch

        def fetch(method, url, **kwargs):
            if url == "https://identity.example.invalid/.well-known/oauth-authorization-server/realm":
                return 200, {"issuer": ISSUER, "authorization_endpoint": "https://identity.example.invalid/authorize",
                             "token_endpoint": "https://identity.example.invalid/token",
                             "registration_endpoint": "https://identity.example.invalid/register",
                             "code_challenge_methods_supported": ["S256"]}
            if url == "https://identity.example.invalid/register":
                return 201, {"client_id": "orcheo-test", "token_endpoint_auth_method": "none"}
            if url == "https://identity.example.invalid/token":
                access = "synthetic-access-2" if kwargs["form"]["code"] == "other-code" else "synthetic-access"
                return 200, {"access_token": access, "refresh_token": "synthetic-refresh",
                             "token_type": "Bearer", "expires_in": 300}
            return original_fetch(method, url, **kwargs)

        monkeypatch.setattr(remotes, "fetch", fetch)
        url = origin + "/mcp"
        assert service.remotes.probe(TOKEN, url)["signIn"] == "oauth"
        connection = service.remotes.add(TOKEN, url, "mail_ops", "ops-mail")
        assert connection["signIn"] == "required"
        started = service.remotes.begin_sign_in(TOKEN, connection["id"])
        query = parse_qs(urlsplit(started["authorizationUrl"]).query)
        assert query["resource"] == [url] and query["scope"] == ["mailbox"]
        monkeypatch.delenv("ORCHEO_MAILBOX_ADAPTERS")
        with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
            service.remotes.finish_sign_in(TOKEN, query["state"][0], "synthetic-code")
        monkeypatch.setenv("ORCHEO_MAILBOX_ADAPTERS", json.dumps({
            origin: {service.workspace: ["mb_one"]}}))
        started = service.remotes.begin_sign_in(TOKEN, connection["id"])
        query = parse_qs(urlsplit(started["authorizationUrl"]).query)
        finished = service.remotes.finish_sign_in(TOKEN, query["state"][0], "synthetic-code")
        assert finished["connection"]["signIn"] == "active"
        assert finished["connection"]["mailbox"]["mailboxId"] == "mb_one"
        assert finished["connection"]["snapshot"]["tools"] == 1
        source = (Path(__file__).resolve().parents[1] / "project/examples/mail_report.py").read_text()
        candidate = service.resolve(TOKEN, "mail-report", source, "new")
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
            }}, "expectCalls": ["notify"], "expectOutputs": {},
        }}
        published = service.publish(TOKEN, "mail-report", source, "new", candidate["lock"],
                                    candidate["planDigest"], fixture, candidate["planDigest"])
        reviewed = approval(service.workspace, "mail-report", published["revision"], published["planDigest"])
        key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
        run = service.submit(TOKEN, "mail-report", published["revision"],
                             {"summary": "Synthetic report"}, ["notify"], reviewed, key)
        work(service)
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
        assert len(provider.calls) == 1 and provider.calls[0][2] == "send_email"
        # Reauthorization cannot retarget an existing connection.
        grants.bind(OAuthSubject(ISSUER, "person-two"),
                    Grant(service.workspace, "mb_two", origin, "v1", ("send_email",), ("reports@example.invalid",)))
        time.sleep(1.05)
        tokens["synthetic-access-2"] = {**claims, "sub": "person-two", "iat": int(time.time())}
        monkeypatch.setenv("ORCHEO_MAILBOX_ADAPTERS", json.dumps({
            origin: {service.workspace: ["mb_one", "mb_two"]}}))
        started = service.remotes.begin_sign_in(TOKEN, connection["id"])
        state = parse_qs(urlsplit(started["authorizationUrl"]).query)["state"][0]
        with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
            service.remotes.finish_sign_in(TOKEN, state, "other-code")
        assert len(provider.calls) == 1
        second = service.remotes.add(TOKEN, url, "other_mail", "other-mail")
        started = service.remotes.begin_sign_in(TOKEN, second["id"])
        state = parse_qs(urlsplit(started["authorizationUrl"]).query)["state"][0]
        result = service.remotes.finish_sign_in(TOKEN, state, "other-code")
        assert result["connection"]["mailbox"]["mailboxId"] == "mb_two"


def test_unconfigured_mailbox_cannot_use_generic_enrollment(monkeypatch, mail_grants, tmp_path):
    from orcheo import mailbox_integration, remotes
    from orcheo.core import Diagnostic
    from starlette.testclient import TestClient
    from test_remote import TOKEN, workspace
    from types import SimpleNamespace

    monkeypatch.delenv("ORCHEO_MAILBOX_ADAPTERS", raising=False)
    with TestClient(create_app(mail_grants(), object())) as client:
        challenge = client.post("/mcp").headers["www-authenticate"]
    from orcheo.remote import parse_challenge
    with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
        mailbox_integration.check_challenge(parse_challenge(challenge))
    for auth in ("token", "oauth"):
        with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
            mailbox_integration.check_session({"auth": auth}, SimpleNamespace(
                server_info={"name": "orcheo-mail"}))

    import os
    if not os.environ.get("ORCHEO_TEST_DSN"):
        return
    service = workspace(tmp_path)
    url = "https://mail.example.invalid/mcp"
    monkeypatch.setattr(remotes, "probe", lambda url: ("oauth", parse_challenge(challenge)))
    with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
        service.remotes.add(TOKEN, url, "mail_ops", "ops-mail")
    # Static enrollment is rejected on the authenticated server identity.
    def listing(record, alias, auth):
        return service.remotes.snapshot(record, alias, {}, SimpleNamespace(
            server_info={"name": "orcheo-mail"}, version="2025-11-25"))
    monkeypatch.setattr(service.remotes, "listing", listing)
    with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
        service.remotes.add(TOKEN, url, "mail_ops", "ops-mail", "synthetic-token")


def test_worker_checks_the_frozen_token_after_preparation(monkeypatch):
    from types import SimpleNamespace
    from orcheo import mailbox_integration
    from orcheo.core import Diagnostic
    from orcheo.remote import HTTPSession
    from orcheo.worker import LiveExecutor

    transport = HTTPSession.__new__(HTTPSession)
    transport.call = object()
    transport.call_header = "Bearer other"
    assert transport.prepared_header() == "Bearer other"
    transport.call = None
    with pytest.raises(Diagnostic, match="MCP_TOOL_NOT_VERIFIED"):
        transport.prepared_header()

    class Session:
        server_info = {"name": "orcheo-mail"}

        def header(self):
            return "Bearer original"

        def prepare(self, *args):
            pass

        def prepared_header(self):
            return "Bearer other"

    checked = []
    def verify(binding, workspace, header):
        checked.append(header)
        if header != "Bearer original":
            raise Diagnostic("MAILBOX_BINDING_INVALID")

    monkeypatch.setattr(mailbox_integration, "dispatch", verify)
    executor = LiveExecutor.__new__(LiveExecutor)
    executor.sessions = {}
    executor.deadline = time.monotonic() + 60
    executor.service = SimpleNamespace(workspace="ws_one",
        remotes=SimpleNamespace(session=lambda *a, **k: Session()))
    definition = {"tool": "mail.send_email", "pin": {
        "connectionId": "conn_one", "contractFingerprint": "fp"}}
    with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
        executor.prepare_remote(definition, {"mailbox": {}}, {})
    assert checked == ["Bearer original", "Bearer other"]
