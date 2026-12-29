"""Issuer-only enrollment and administrator policy with synthetic OAuth."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from orcheo import stalwart
from orcheo.core import Diagnostic
from orcheo.mail_contracts import Grant, Refused, validate_call


def test_defaults_overrides_and_workspace_policy(monkeypatch):
    issuer = "https://mail.example.invalid"
    monkeypatch.delenv("ORCHEO_STALWART_POLICIES", raising=False)
    p = stalwart.enrollment_profile("ws_one", issuer)
    assert p["clientId"] == "orcheo"
    assert p["imap"] == {"host": "mail.example.invalid", "port": 993}
    assert p["smtp"] == {"host": "mail.example.invalid", "port": 587, "tls": "starttls"}
    assert p["recipients"] == []
    assert all(stalwart.TOOLS[name][1] for name in p["operations"])
    grant = Grant("ws_one", "box", issuer, p["policy"], tuple(p["operations"]), ())
    with pytest.raises(Refused):
        validate_call(grant, "send_email", {"to": ["x@example.invalid"], "subject": "x", "bodyText": "x"})
    policy = {"imap": {"host": "imap.example.invalid", "port": 993},
              "smtp": {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"},
              "operations": ["get_email", "send_email"], "recipients": ["allowed@example.invalid"]}
    monkeypatch.setenv("ORCHEO_STALWART_POLICIES", json.dumps({"ws_one": {issuer: policy}}))
    assert stalwart.enrollment_profile("ws_one", issuer)["imap"] == policy["imap"]
    assert stalwart.enrollment_profile("ws_two", issuer) == p
    grant = Grant("ws_one", "box", issuer, "v1", tuple(policy["operations"]), tuple(policy["recipients"]))
    args = {"to": ["allowed@example.invalid"], "subject": "x", "bodyText": "x"}
    validate_call(grant, "send_email", args)
    with pytest.raises(Refused):
        validate_call(grant, "send_email", {**args, "bcc": ["other@example.invalid"]})


@pytest.mark.parametrize("override", [
    {"clientId": "other"}, {"address": "other@example.invalid"},
    {"imap": {"host": "imap.example.invalid", "port": 143, "tls": "plain"}},
    {"smtp": {"host": "smtp.example.invalid", "port": 25, "tls": "plain"}},
    {"recipients": ["bad\r\naddress"]},
])
def test_invalid_policy_is_rejected(monkeypatch, override):
    issuer = "https://mail.example.invalid"
    monkeypatch.setenv("ORCHEO_STALWART_POLICIES", json.dumps({"ws_one": {issuer: override}}))
    with pytest.raises(Diagnostic):
        stalwart.enrollment_profile("ws_one", issuer)


def test_partial_endpoint_overrides_retain_defaults(monkeypatch):
    issuer = "https://mail.example.invalid"
    policy = {"imap": {"port": 143, "tls": "starttls"},
              "smtp": {"host": "smtp.example.invalid"}}
    monkeypatch.setenv("ORCHEO_STALWART_POLICIES", json.dumps({"ws_one": {issuer: policy}}))
    p = stalwart.enrollment_profile("ws_one", issuer)
    assert p["imap"] == {"host": "mail.example.invalid", "port": 143, "tls": "starttls"}
    assert p["smtp"] == {"host": "smtp.example.invalid", "port": 587, "tls": "starttls"}
    monkeypatch.setenv("ORCHEO_STALWART_POLICIES", json.dumps({"ws_one": {issuer: {"imap": None}}}))
    with pytest.raises(Diagnostic):
        stalwart.enrollment_profile("ws_one", issuer)


@pytest.mark.parametrize("identity", [
    {}, {"email": "invalid", "sub": "one"}, {"email": "x@example.invalid", "sub": ""},
    {"email": "x@example.invalid", "sub": "one", "email_verified": False},
    {"email": "x@example.invalid", "sub": "one", "email_verified": "true"},
    {"email": "x@example.invalid", "sub": "one", "iss": "https://other.example.invalid"},
    {"email": "x@example.invalid", "sub": "bad\nsubject"},
])
def test_invalid_userinfo_is_rejected(identity):
    with pytest.raises(Diagnostic, match="SIGN_IN_FAILED"):
        stalwart.subject_binding({"issuer": "https://mail.example.invalid"}, identity, b"k" * 32)


def test_issuer_scopes_subject_and_legacy_address_must_match():
    identity = {"email": "owner@example.invalid", "sub": "subject"}
    profile = {"issuer": "https://mail.example.invalid", "address": identity["email"]}
    first = stalwart.subject_binding(profile, identity, b"k" * 32)
    assert first != stalwart.subject_binding({**profile, "issuer": "https://other.example.invalid"},
                                             identity, b"k" * 32)
    with pytest.raises(Diagnostic, match="SIGN_IN_FAILED"):
        stalwart.subject_binding(profile, {**identity, "email": "other@example.invalid"}, b"k" * 32)


def test_issuer_only_enrollment_with_confirmation(tmp_path, monkeypatch):
    import os
    import socket
    from contextlib import contextmanager
    from email.message import EmailMessage
    from orcheo import stalwart_autoconfig
    from orcheo.mail_provider import MailProvider

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from test_remote import TOKEN, READER, OTHER, workspace

    monkeypatch.delenv("ORCHEO_STALWART_POLICIES", raising=False)
    monkeypatch.delenv("ORCHEO_STALWART_ENDPOINTS", raising=False)
    service = workspace(tmp_path)
    remotes = service.remotes
    issuer = "https://mail.example.invalid"
    identity = {"email": "owner@example.invalid", "sub": "stable-subject"}
    exchanges = []
    discovery_calls = []
    xml = b"""<clientConfig><emailProvider>
      <incomingServer type="imap"><hostname>imap.example.invalid</hostname><port>143</port>
        <socketType>STARTTLS</socketType><username>%EMAILADDRESS%</username></incomingServer>
      <outgoingServer type="smtp"><hostname>smtp.example.invalid</hostname><port>465</port>
        <socketType>SSL</socketType><username>%EMAILADDRESS%</username></outgoingServer>
    </emailProvider></clientConfig>"""

    def discover(host, path, mailbox):
        discovery_calls.append((host, path, mailbox))
        return xml

    monkeypatch.setattr(stalwart_autoconfig, "fetch_xml", discover)
    monkeypatch.setattr(stalwart_autoconfig, "resolve_addresses", lambda host, port, deadline: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", port))])

    def provider(method, url, **kwargs):
        exchanges.append((method, url))
        if url.endswith("/auth/token"):
            assert kwargs["form"]["client_id"] == "orcheo"
            assert "resource" not in kwargs["form"]
            return 200, {"access_token": "synthetic-access-secret", "refresh_token": "synthetic-refresh-secret",
                         "expires_in": 600, "scope": stalwart.SCOPE + " openid"}
        if url.endswith("/auth/userinfo"):
            assert kwargs["headers"]["Authorization"] == "Bearer synthetic-access-secret"
            return 200, dict(identity)
        if url.endswith("/auth/revoke"):
            return 200, None
        pytest.fail("unexpected network request")

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    with pytest.raises(Diagnostic):
        remotes.add_stalwart_issuer(READER, issuer)
    added = remotes.add_stalwart_issuer(TOKEN, issuer)
    assert added["signIn"] == "required"

    def start():
        started = remotes.begin_sign_in(TOKEN, added["id"])
        params = parse_qs(urlsplit(started["authorizationUrl"]).query)
        assert params["client_id"] == ["orcheo"]
        assert params["code_challenge_method"] == ["S256"]
        assert params["scope"] == [stalwart.SCOPE + " openid"]
        return params["state"][0]

    state = start()
    result = remotes.finish_sign_in(TOKEN, state, "code", iss=issuer)
    assert result["confirmation"]["email"] == identity["email"]
    assert "synthetic-" not in json.dumps(result)
    confirmation = result["confirmation"]["token"]
    with remotes.db() as conn:
        pending = conn.execute("SELECT sealed FROM remote_sign_ins WHERE workspace_id=%s AND connection_id=%s",
                               (service.workspace, added["id"])).fetchone()["sealed"]
        stored = conn.execute("SELECT sealed FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                              (service.workspace, added["id"])).fetchone()["sealed"]
    assert all(secret not in sealed for secret in ("synthetic-access-secret", "synthetic-refresh-secret")
               for sealed in (pending, stored))
    with pytest.raises(Diagnostic):
        remotes.confirm_stalwart(OTHER, confirmation, True)
    with pytest.raises(Diagnostic):
        remotes.load_credentials(added["id"])
    assert not discovery_calls
    with pytest.raises(Diagnostic):
        remotes.finish_sign_in(TOKEN, confirmation, "code", iss=issuer)
    # A confirmation token cannot be consumed through the OAuth callback.
    confirmed = remotes.confirm_stalwart(TOKEN, result["confirmation"]["token"], True)
    assert confirmed["connection"]["signIn"] == "active"
    assert "synthetic-" not in json.dumps(confirmed)
    with pytest.raises(Diagnostic):
        remotes.confirm_stalwart(TOKEN, result["confirmation"]["token"], True)
    with service.storage.transaction() as (conn, _, _):
        record = remotes.remote(conn, added["id"])
    assert stalwart.checked(record, service.workspace)["address"] == identity["email"]
    assert discovery_calls == [("autoconfig.example.invalid", "/mail/config-v1.1.xml", identity["email"])]
    profile = stalwart.checked(record, service.workspace)
    assert profile["imap"] == {"host": "imap.example.invalid", "port": 143, "tls": "starttls"}
    assert profile["smtp"] == {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"}
    # Exercise the direct mailbox read with the discovered settings and a
    # synthetic IMAP client. No real mail server or credentials are used.
    session = remotes.session(record)
    session.token = "synthetic-access-secret"
    provider = session.provider()
    message_id = provider.message_id(session.grant(), "INBOX", "1", "2")
    class Client:
        def select(self, *args, **kwargs):
            return "OK", []

        def response(self, name):
            return name, [b"1"]

    @contextmanager
    def imap(self, config, **kwargs):
        assert config["host"] == "imap.example.invalid"
        assert config["port"] == 143 and config["tls"] == "starttls"
        assert config["accessToken"] == "synthetic-access-secret"
        yield Client()

    message = EmailMessage()
    message["Subject"] = "Synthetic"
    message.set_content("Synthetic body")
    with monkeypatch.context() as patch:
        patch.setattr(MailProvider, "imap", imap)
        patch.setattr(MailProvider, "fetch", lambda *args: message)
        result = session.call_result(("get_email", {"messageId": message_id}), "mail.get_email")
        assert result["bodyText"].strip() == "Synthetic body"
    with pytest.raises(Diagnostic):
        stalwart.checked(record, "ws_other")
    assert remotes.load_credentials(added["id"])["access"] == "synthetic-access-secret"
    # A reassigned address or changed primary address cannot replace this grant.
    for changes in ({"sub": "different-subject"}, {"sub": "stable-subject", "email": "other@example.invalid"}):
        identity.update(changes)
        with pytest.raises(Diagnostic, match="SIGN_IN_FAILED"):
            remotes.finish_sign_in(TOKEN, start(), "code", iss=issuer)
    assert remotes.load_credentials(added["id"])["access"] == "synthetic-access-secret"
    assert ("GET", issuer + "/auth/userinfo") in exchanges
    identity.update({"sub": "stable-subject", "email": "owner@example.invalid"})
    replacement = remotes.add_stalwart_issuer(TOKEN, issuer)
    url = remotes.begin_sign_in(TOKEN, replacement["id"])["authorizationUrl"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    pending = remotes.finish_sign_in(TOKEN, state, "code", iss=issuer)
    remotes.confirm_stalwart(TOKEN, pending["confirmation"]["token"], True)
    with service.storage.transaction() as (conn, _, _):
        newer = remotes.remote(conn, replacement["id"])
    assert newer["directMailbox"]["mailboxId"] == record["directMailbox"]["mailboxId"]
    assert newer["directMailbox"]["enrollment"] != record["directMailbox"]["enrollment"]
    monkeypatch.setenv("ORCHEO_STALWART_ENDPOINTS", json.dumps({
        service.workspace: {issuer: {"imap": {"port": 143, "tls": "starttls"}}}}))
    with pytest.raises(Diagnostic):
        stalwart.checked(newer, service.workspace)


def test_confirmation_cancel_and_invalid_userinfo(tmp_path, monkeypatch):
    import os

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from test_remote import TOKEN, workspace

    monkeypatch.delenv("ORCHEO_STALWART_POLICIES", raising=False)
    remotes = workspace(tmp_path).remotes
    issuer = "https://mail.example.invalid"
    identity = [{"email": "bad", "sub": "one"}]

    def provider(method, url, **kwargs):
        if url.endswith("/auth/token"):
            return 200, {"access_token": "synthetic-secret", "expires_in": 600}
        if url.endswith("/auth/userinfo"):
            return 200, identity[0]
        if url.endswith("/auth/revoke"):
            return 200, None
        pytest.fail("unexpected network request")

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    added = remotes.add_stalwart_issuer(TOKEN, issuer)

    def start():
        url = remotes.begin_sign_in(TOKEN, added["id"])["authorizationUrl"]
        return parse_qs(urlsplit(url).query)["state"][0]

    with pytest.raises(Diagnostic, match="SIGN_IN_FAILED"):
        remotes.finish_sign_in(TOKEN, start(), "code", iss=issuer)
    identity[0] = {"email": "owner@example.invalid", "sub": "one"}
    result = remotes.finish_sign_in(TOKEN, start(), "code", iss=issuer)
    assert remotes.confirm_stalwart(TOKEN, result["confirmation"]["token"], False) == {"cancelled": True}
    with pytest.raises(Diagnostic):
        remotes.load_credentials(added["id"])


def test_abandoned_confirmation_can_be_revoked(tmp_path, monkeypatch):
    import os

    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    from test_remote import TOKEN, workspace

    monkeypatch.delenv("ORCHEO_STALWART_POLICIES", raising=False)
    remotes = workspace(tmp_path).remotes
    issuer = "https://mail.example.invalid"
    revoked = []

    def provider(method, url, **kwargs):
        if url.endswith("/auth/token"):
            return 200, {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "expires_in": 600}
        if url.endswith("/auth/userinfo"):
            return 200, {"email": "owner@example.invalid", "sub": "one"}
        if url.endswith("/auth/revoke"):
            revoked.append(kwargs["form"]["token"])
            return 200, None
        pytest.fail("unexpected network request")

    monkeypatch.setattr("orcheo.remotes.fetch", provider)
    added = remotes.add_stalwart_issuer(TOKEN, issuer)
    url = remotes.begin_sign_in(TOKEN, added["id"])["authorizationUrl"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    remotes.finish_sign_in(TOKEN, state, "code", iss=issuer)
    # A new attempt replaces the pending confirmation. The old grant is
    # retained for revocation even after the confirmation row is deleted.
    remotes.begin_sign_in(TOKEN, added["id"])
    assert remotes.disconnect(TOKEN, added["id"])["revoked"]
    assert set(revoked) == {"synthetic-access", "synthetic-refresh"}


def test_new_defaults_and_legacy_policy_isolation(monkeypatch):
    issuer = "https://mail.example.invalid"
    monkeypatch.setenv("ORCHEO_STALWART_POLICIES", json.dumps({
        "ws_one": {issuer: {"operations": ["get_email"], "recipients": []}}
    }))
    monkeypatch.delenv("ORCHEO_STALWART_ENDPOINTS", raising=False)
    current = stalwart.default_profile("ws_one", issuer)
    legacy = stalwart.enrollment_profile("ws_one", issuer)
    assert set(current["operations"]) == set(stalwart.TOOLS)
    assert legacy["operations"] == ["get_email"]
    grant = Grant("ws_one", "box", issuer, "v2", tuple(current["operations"]), (), open_recipients=True)
    validate_call(grant, "send_email", {"to": ["recipient@example.invalid"], "subject": "Test", "bodyText": "Test"})
    legacy_grant = Grant("ws_one", "box", issuer, "v1", tuple(legacy["operations"]), ())
    with pytest.raises(Refused):
        validate_call(legacy_grant, "send_email", {"to": ["recipient@example.invalid"], "subject": "Test", "bodyText": "Test"})
    monkeypatch.setenv("ORCHEO_STALWART_ENDPOINTS", json.dumps({
        "ws_one": {issuer: {"imap": {"host": "imap.example.invalid", "tls": "starttls"}}}
    }))
    assert stalwart.default_profile("ws_one", issuer)["imap"]["host"] == "imap.example.invalid"
    assert stalwart.default_profile("ws_two", issuer)["imap"]["host"] == "mail.example.invalid"
    assert stalwart.enrollment_profile("ws_one", issuer) == legacy


def test_direct_discovery_and_card_addresses(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from orcheo import mail_tools
    from orcheo.core import digest
    from orcheo.remotes import Remotes

    issuer = "https://mail.example.invalid"
    monkeypatch.delenv("ORCHEO_STALWART_ENDPOINTS", raising=False)
    monkeypatch.setenv("ORCHEO_STALWART_POLICIES", "{}")
    profile = stalwart.default_profile("ws_one", issuer)
    record = {"id": "conn_one", "kind": "remote", "package": "stalwart", "url": issuer, "auth": "oauth",
              "enabled": True, "disabledTools": [], "policyVersion": "v1",
              "directMailbox": {"workspaceId": "ws_one", "mailboxId": "box",
                                "policy": digest(profile), "enrollment": "a" * 32},
              "stalwartEnrollment": {"issuer": issuer, "defaults": 2, "address": "owner@example.invalid"},
              "stalwartSubject": "subject"}
    generic = {"id": "other", "enabled": True, "url": "https://other.example.invalid"}
    conn = SimpleNamespace(execute=lambda *args: SimpleNamespace(
        fetchall=lambda: [{"record": record}, {"record": generic}]))
    service = SimpleNamespace(workspace="ws_one", storage=SimpleNamespace(
        transaction=lambda: nullcontext((conn, None, None))),
        caller=lambda *args: {"permissions": ["read", "execute"]})
    monkeypatch.setattr(mail_tools, "permissions", lambda *args: "actor")
    discovered = mail_tools.discover(service, "token")
    assert set(discovered["mailboxes"][0]["operations"]) == set(stalwart.TOOLS)
    assert discovered["scheduled"] and len(discovered["mailboxes"]) == 1
    service.caller = lambda *args: {"permissions": ["read"]}
    reads = mail_tools.discover(service, "token")["mailboxes"][0]["operations"]
    assert set(reads) == {name for name, (_, read) in stalwart.TOOLS.items() if read}

    view = SimpleNamespace(workspace="ws_one", latest=lambda *args: None, alias=lambda *args: "stalwart")
    assert Remotes.view(view, conn, record, {})["stalwartMailbox"]["email"] == "owner@example.invalid"
    pending = {**record, "stalwartEnrollment": {"issuer": issuer, "defaults": 2}}
    pending.pop("stalwartSubject")
    assert Remotes.view(view, conn, pending, {})["stalwartMailbox"] == {"email": None, "pending": True}
    legacy = {**profile, "address": "legacy@example.invalid", "operations": ["get_email"]}
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", json.dumps({"ws_one": {"legacy": legacy}}))
    old = {**record, "directMailbox": stalwart.binding("ws_one", "legacy")}
    old.pop("stalwartEnrollment")
    assert Remotes.view(view, conn, old, {})["stalwartMailbox"]["email"] == "legacy@example.invalid"
