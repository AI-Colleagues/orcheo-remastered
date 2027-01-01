"""Sign-in by emailed code and OAuth 2.1 for the MCP endpoint."""

from __future__ import annotations

import base64
import datetime
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socketserver
import ssl
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from orcheo.api import create_server
from orcheo.auth import (
    AUTHORIZATIONS,
    PENDING_REQUESTS,
    Auth,
    OAuthError,
    RateLimiter,
    RateLimited,
    SmtpMailer,
    console_session_seconds,
    email_domains,
    form_fields,
    normalize_email,
    pkce_matches,
    public_origin,
    redirect_matches,
    redirect_uri_problem,
    scope_list,
)
from orcheo.core import Diagnostic
from orcheo.mcp_http import REMOTE_INSTRUCTIONS
from orcheo.service import token_hash

needs_db = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)
MODERN = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}


# Pure rules


def test_email_and_origin_rules():
    assert normalize_email("  Ada@Example.COM ") == "ada@example.com"
    for bad in ("", "ada", "ada@", "@example.com", "a b@example.com", 7, "a@-x.com"):
        with pytest.raises(Diagnostic):
            normalize_email(bad)
    assert public_origin("https://Orcheo.example.com/") == "https://orcheo.example.com"
    assert public_origin("http://127.0.0.1:8745") == "http://127.0.0.1:8745"
    assert public_origin("http://localhost:9") == "http://localhost:9"
    for bad in (
        "http://orcheo.example.com",
        "https://orcheo.example.com/prefix",
        "ftp://host",
        "https://user:pw@host",
    ):
        with pytest.raises(ValueError):
            public_origin(bad)


def test_redirect_uri_rules():
    for good in (
        "https://client.example/callback",
        "http://127.0.0.1:33418/callback",
        "http://localhost/cb",
        "http://[::1]:5000/cb",
        "com.example.app:/oauth",
        "cursor://anysphere.cursor-retrieval/oauth/callback",
        "https://xn--clude-5ve.ai/cb",
        "https://client.example/a%20b?next=%40",
    ):
        assert redirect_uri_problem(good) is None, good
    for bad in (
        "",
        "http://client.example/callback",
        "https://client.example/cb#frag",
        "javascript:alert(1)",
        "data:text/html,x",
        "file:///etc/passwd",
        "/relative",
        "myapp:",
        "https://user:pw@client.example/cb",
        "https://user@client.example/cb",
        r"http://localhost:9\@127.0.0.1/cb",
        r"https://evil.example\@client.example/cb",
        # Hosts a browser reads as something other than what is shown.
        "https://cl\u0430ude.ai/cb",  # a Cyrillic a, not claude.ai
        "https://client.example\u3002evil.test/cb",
        "https://%65vil.test/cb",
        "com.example.app://caf\u00e9/cb",
        "http://[",
    ):
        assert redirect_uri_problem(bad), bad
    assert redirect_matches("http://127.0.0.1/cb", "http://127.0.0.1:5123/cb")
    assert not redirect_matches("http://127.0.0.1/cb", "http://127.0.0.1:5123/other")
    assert not redirect_matches("https://a.example/cb", "https://a.example:444/cb")


def test_pkce_scopes_forms_and_limits():
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert pkce_matches(challenge, verifier)
    assert not pkce_matches(challenge, verifier + "x")
    assert not pkce_matches(challenge, "short")
    assert scope_list(None) == ["read", "publish", "execute", "administer"]
    assert scope_list("execute read") == ["read", "execute"]
    with pytest.raises(OAuthError):
        scope_list("read admin")
    assert form_fields(b"a=1&b=two+words") == {"a": "1", "b": "two words"}
    assert form_fields(b"") == {}
    with pytest.raises(OAuthError):
        form_fields(b"a=1&a=2")
    limiter = RateLimiter()
    limiter.check("k", 2, 60)
    limiter.check("k", 2, 60)
    with pytest.raises(RateLimited) as caught:
        limiter.check("k", 2, 60)
    assert 1 <= caught.value.retry_after <= 60


def certificates(directory, host):
    """A private CA's certificate, and a certificate and key it issued to host."""

    def issue(name, issuer, issuer_key, key, extensions):
        now = datetime.datetime.now(datetime.timezone.utc)
        builder = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    issuer_key.public_key()
                ),
                False,
            )
        )
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical)
        return builder.sign(issuer_key, hashes.SHA256()).public_bytes(
            serialization.Encoding.PEM
        )

    def named(common):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])

    ca_key = ec.generate_private_key(ec.SECP256R1())
    key = ec.generate_private_key(ec.SECP256R1())
    usage = dict.fromkeys(
        (
            "digital_signature", "content_commitment", "key_encipherment",
            "data_encipherment", "key_agreement", "key_cert_sign", "crl_sign",
            "encipher_only", "decipher_only",
        ),
        False,
    )
    directory.mkdir()
    paths = [directory / name for name in ("ca.pem", "server.pem", "server.key")]
    paths[0].write_bytes(
        issue(
            named("test CA"), named("test CA"), ca_key, ca_key,
            [
                (x509.BasicConstraints(ca=True, path_length=None), True),
                (x509.KeyUsage(**{**usage, "key_cert_sign": True}), True),
            ],
        )
    )
    paths[1].write_bytes(
        issue(
            named(host), named("test CA"), ca_key, key,
            [
                (
                    x509.SubjectAlternativeName(
                        [x509.IPAddress(ipaddress.ip_address(host))]
                    ),
                    False,
                ),
                (x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False),
            ],
        )
    )
    paths[2].write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return paths


@contextmanager
def mail_server(certificate, key, implicit):
    """A mail server that records the commands it is sent."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    commands = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            connection = self.request
            connection.settimeout(10)
            try:
                if implicit:
                    connection = context.wrap_socket(connection, server_side=True)
                lines, body = connection.makefile("rb"), False
                connection.sendall(b"220 mail\r\n")
                while line := lines.readline():
                    text = line.decode().rstrip("\r\n")
                    if body:
                        body = text != "."
                        if not body:
                            connection.sendall(b"250 ok\r\n")
                        continue
                    command = text.split(" ")[0].upper()
                    commands.append(command)
                    if command == "EHLO":
                        connection.sendall(
                            b"250-mail\r\n250-AUTH PLAIN\r\n250 STARTTLS\r\n"
                        )
                    elif command == "STARTTLS":
                        connection.sendall(b"220 go\r\n")
                        connection = context.wrap_socket(connection, server_side=True)
                        lines = connection.makefile("rb")
                    elif command == "AUTH":
                        connection.sendall(b"235 ok\r\n")
                    elif command == "DATA":
                        body = True
                        connection.sendall(b"354 go\r\n")
                    elif command == "QUIT":
                        connection.sendall(b"221 bye\r\n")
                        return
                    else:
                        connection.sendall(b"250 ok\r\n")
            except OSError:  # the client refused the certificate
                pass

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1], commands
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("tls", ["starttls", "ssl"])
def test_mail_goes_only_to_a_server_with_a_verified_certificate(
    tmp_path, monkeypatch, tls
):
    def send(host, port):
        SmtpMailer(
            host, port, "o@example.com", "orcheo", "smtp-password", tls
        ).send("ada@example.com", "Your code", "123456")

    ca, certificate, key = certificates(tmp_path / "relay", "127.0.0.1")
    with mail_server(certificate, key, tls == "ssl") as (port, commands):
        with pytest.raises(ssl.SSLCertVerificationError):
            send("127.0.0.1", port)
        # Neither the password nor the code was sent.
        assert not {"AUTH", "MAIL", "DATA"} & set(commands)
        # A private CA is trusted as OpenSSL is told to trust it.
        monkeypatch.setenv("SSL_CERT_FILE", str(ca))
        # A certificate for another name is still refused.
        with pytest.raises(ssl.SSLCertVerificationError):
            send("localhost", port)
        send("127.0.0.1", port)
        assert {"AUTH", "MAIL", "DATA"} <= set(commands)


def test_mail_without_tls_needs_no_certificate(tmp_path):
    _, certificate, key = certificates(tmp_path / "relay", "127.0.0.1")
    with mail_server(certificate, key, False) as (port, commands):
        SmtpMailer("127.0.0.1", port, "o@example.com", tls="none").send(
            "ada@example.com", "Your code", "123456"
        )
        assert "DATA" in commands and "STARTTLS" not in commands


def test_the_rate_limit_table_forgets_keys_that_fall_idle(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("orcheo.auth.time", SimpleNamespace(monotonic=lambda: now[0]))
    limiter = RateLimiter()
    limiter.check("long", 2, 3600)
    for number in range(100):
        limiter.check(("address", number), 2, 60)
    now[0] += 600
    limiter.check("new", 2, 60)
    assert set(limiter.events) == {"long", "new"}
    # What was kept still counts.
    limiter.check("long", 2, 3600)
    with pytest.raises(RateLimited):
        limiter.check("long", 2, 3600)


def test_remote_instructions_describe_oauth_callers():
    assert "ORCHEO_TOKEN" not in REMOTE_INSTRUCTIONS
    assert "authorized this client" in REMOTE_INSTRUCTIONS


# Against a running API


class Mailbox:
    def __init__(self):
        self.messages = []
        self.arrived = threading.Condition()

    def send(self, to, subject, body):
        with self.arrived:
            self.messages.append((to, subject, body))
            self.arrived.notify_all()

    def code(self, to, count):
        with self.arrived:
            assert self.arrived.wait_for(lambda: len(self.messages) >= count, 10)
            sent_to, subject, body = self.messages[count - 1]
        assert sent_to == to
        return re.search(r"\b([0-9]{6})\b", body)[1]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, base):
        self.base = base
        self.opener = build_opener(NoRedirect)

    def raw(self, method, path, body=None, *, token=None, form=False, headers=None):
        headers = dict(headers or {})
        data = None
        if body is not None:
            if form:
                data = urlencode(body).encode()
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            else:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=30) as response:
                status, text, info = response.status, response.read(), response.headers
        except HTTPError as exc:
            status, text, info = exc.code, exc.read(), exc.headers
        return status, (json.loads(text) if text else None), info

    def call(self, method, path, body=None, token=None):
        """Call an envelope route; return data or raise its diagnostic."""
        status, envelope, _ = self.raw(method, path, body, token=token)
        if not envelope["ok"]:
            raise Diagnostic(envelope["diagnostics"][0]["code"], exit_code=status)
        return envelope["data"]

    def mcp(self, token, method, params=None, id=1, headers=None):
        message = {
            "jsonrpc": "2.0",
            "method": method,
            "params": {"_meta": MODERN, **(params or {})},
        }
        if id is not None:
            message["id"] = id
        return self.raw("POST", "/mcp", message, token=token, headers=headers)


@pytest.fixture
def api(tmp_path):
    from test_service import TOKEN, environment

    service, _, _ = environment(tmp_path)
    mailbox = Mailbox()
    auth = Auth(service, "http://127.0.0.1", mailbox)
    instance = create_server(service, port=0, synthetic=True, auth=auth)
    # The origin names the port the server bound.
    auth.origin = f"http://127.0.0.1:{instance.server_port}"
    auth.issuer = auth.origin + auth.base_path
    auth.resource = auth.origin + "/mcp"
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        yield service, Client(auth.origin), mailbox, TOKEN, auth
    finally:
        instance.shutdown()
        instance.server_close()


def sign_in(client, mailbox, email, count):
    started = client.call("POST", "/auth/email/start", {"email": email})
    code = mailbox.code(email, count)
    return client.call(
        "POST", "/auth/email/verify", {"challenge": started["challenge"], "code": code}
    )


def test_email_domain_list():
    assert email_domains(None) == frozenset()
    assert email_domains(" Example.ORG, @example.com ,") == {"example.org", "example.com"}
    # A separator other than a comma would otherwise admit neither domain.
    for wrong in ("example org", "example.com; example.org"):
        with pytest.raises(Diagnostic, match="SERVICE_CONFIGURATION_REQUIRED") as refused:
            email_domains(wrong)
        assert refused.value.data["setting"] == "ORCHEO_EMAIL_DOMAINS"


def test_console_session_lifetime_setting():
    assert console_session_seconds(None) == 7 * 86400
    assert console_session_seconds("1") == 86400
    assert console_session_seconds("30") == 30 * 86400
    for bad in ("", "0", "31", "-1", "1.5", " 7", "7 ", "1e1", "７"):
        with pytest.raises(Diagnostic, match="SERVICE_CONFIGURATION_REQUIRED") as refused:
            console_session_seconds(bad)
        assert refused.value.data["setting"] == "ORCHEO_CONSOLE_SESSION_DAYS"
    service = SimpleNamespace(workspace="test")
    auth = Auth.from_env(service, "127.0.0.1", 8745, {"ORCHEO_CONSOLE_SESSION_DAYS": "30"})
    assert auth.console_lifetime == 30 * 86400


@pytest.mark.parametrize(
    "settings,named",
    [
        ({"ORCHEO_EMAIL_DOMAINS": "example.com; example.org"}, "ORCHEO_EMAIL_DOMAINS"),
        ({"ORCHEO_PUBLIC_URL": "http://orcheo.example.com"}, "ORCHEO_PUBLIC_URL"),
        ({"ORCHEO_CONSOLE_SESSION_DAYS": "31"}, "ORCHEO_CONSOLE_SESSION_DAYS"),
        ({"ORCHEO_SMTP_HOST": "mail"}, "ORCHEO_SMTP_FROM"),
        (
            {"ORCHEO_SMTP_HOST": "mail", "ORCHEO_SMTP_FROM": "o@example.com", "ORCHEO_SMTP_PORT": "smtp"},
            "ORCHEO_SMTP_PORT",
        ),
        (
            {"ORCHEO_SMTP_HOST": "mail", "ORCHEO_SMTP_FROM": "o@example.com", "ORCHEO_SMTP_TLS": "tls"},
            "ORCHEO_SMTP_TLS",
        ),
    ],
)
def test_serve_names_the_setting_it_cannot_use(monkeypatch, capsys, settings, named):
    from orcheo import cli

    monkeypatch.setattr(cli, "local_service", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(sys, "argv", ["orcheo", "serve"])
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    assert cli.main() == 1
    [diagnostic] = json.loads(capsys.readouterr().out)["diagnostics"]
    assert diagnostic["code"] == "SERVICE_CONFIGURATION_REQUIRED"
    assert diagnostic["setting"] == named and diagnostic["hint"]


@needs_db
def test_email_sign_in_is_limited_to_the_allowed_domains(api):
    service, client, mailbox, token, auth = api
    service.change_grant(token, "ada", ["read"], email="ada@example.com")
    service.change_grant(token, "bob", ["read"], email="bob@sub.example.com")
    service.change_grant(token, "cy", ["read"], email="cy@other.org")
    auth.domains = frozenset({"example.com"})

    # Another domain, or a subdomain, gets the same answer and no email.
    for address in ("cy@other.org", "bob@sub.example.com"):
        started = client.call("POST", "/auth/email/start", {"email": address})
        assert set(started) == {"challenge", "expiresIn"}
    session = sign_in(client, mailbox, "ada@example.com", 1)
    assert len(mailbox.messages) == 1
    session = client.call(
        "POST", "/auth/refresh", {"refreshToken": session["refreshToken"]}
    )

    # A code requested before the domain was withdrawn no longer works, and
    # neither does a session.
    started = client.call("POST", "/auth/email/start", {"email": "ada@example.com"})
    code = mailbox.code("ada@example.com", 2)
    auth.domains = frozenset({"other.org"})
    status, envelope, _ = client.raw(
        "POST",
        "/auth/email/verify",
        {"challenge": started["challenge"], "code": code},
    )
    assert envelope["diagnostics"][0]["code"] == "INVALID_CODE"
    status, envelope, _ = client.raw(
        "POST", "/auth/refresh", {"refreshToken": session["refreshToken"]}
    )
    assert envelope["diagnostics"][0]["code"] == "ACCESS_DENIED"


@needs_db
def test_console_refresh_recovers_lost_response_without_weakening_replay(api):
    service, client, mailbox, token, auth = api
    service.change_grant(token, "ada", ["read"], email="ada@example.com")
    session = sign_in(client, mailbox, "ada@example.com", 1)
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    exchange = {
        "refreshToken": session["refreshToken"],
        "nextAccessToken": access,
        "nextRefreshToken": refresh,
    }
    rotated = client.call("POST", "/auth/refresh", exchange)
    assert (rotated["accessToken"], rotated["refreshToken"]) == (access, refresh)
    recovered = client.call("POST", "/auth/refresh", exchange)
    assert (recovered["accessToken"], recovered["refreshToken"]) == (access, refresh)
    assert client.call("GET", "/workspace", token=access)["actor"] == "ada"

    # Recovery remains possible after the access token expires.
    with auth.db() as conn:
        conn.execute(
            "UPDATE auth_sessions SET access_expires=clock_timestamp() - interval '1 second' "
            "WHERE workspace_id=%s AND refresh_hash=%s",
            (auth.workspace, token_hash(refresh)),
        )
    assert client.call("POST", "/auth/refresh", exchange)["expiresIn"] == 0
    renewed = client.call("POST", "/auth/refresh", {"refreshToken": refresh})
    # An older pair cannot recover after a subsequent rotation.
    with pytest.raises(Diagnostic):
        client.call("POST", "/auth/refresh", exchange)
    with pytest.raises(Diagnostic):
        client.call("GET", "/workspace", token=renewed["accessToken"])


@needs_db
def test_console_refresh_cannot_recover_expired_revoked_or_agent_sessions(api):
    service, client, mailbox, token, auth = api
    service.change_grant(token, "ada", ["read"], email="ada@example.com")
    session = sign_in(client, mailbox, "ada@example.com", 1)
    with auth.db() as conn:
        conn.execute(
            "UPDATE auth_sessions SET expires=clock_timestamp() - interval '1 second' "
            "WHERE workspace_id=%s AND refresh_hash=%s",
            (auth.workspace, token_hash(session["refreshToken"])),
        )
        _, _, agent_refresh = auth.start_session(
            conn, "ada", email="ada@example.com", client_id="synthetic-client",
            scopes=["read"], lifetime=3600,
        )
        agent_rotation = auth.rotate(conn, agent_refresh, client_id="synthetic-client")
    for refresh in (session["refreshToken"], agent_refresh):
        with pytest.raises(Diagnostic):
            client.call("POST", "/auth/refresh", {
                "refreshToken": refresh,
                "nextAccessToken": secrets.token_urlsafe(32),
                "nextRefreshToken": secrets.token_urlsafe(32),
            })
    # A console replay cannot revoke a client-bound session either.
    with auth.db() as conn:
        assert conn.execute(
            "SELECT revoked FROM auth_sessions WHERE workspace_id=%s AND refresh_hash=%s",
            (auth.workspace, token_hash(agent_rotation[2])),
        ).fetchone()["revoked"] is None

    session = sign_in(client, mailbox, "ada@example.com", 2)
    exchange = {
        "refreshToken": session["refreshToken"],
        "nextAccessToken": secrets.token_urlsafe(32),
        "nextRefreshToken": secrets.token_urlsafe(32),
    }
    client.call("POST", "/auth/refresh", exchange)
    client.call("POST", "/auth/logout", {}, token=exchange["nextRefreshToken"])
    with pytest.raises(Diagnostic):
        client.call("POST", "/auth/refresh", exchange)


@needs_db
def test_email_sign_in_sessions(api):
    service, client, mailbox, token, _ = api
    assert client.call("GET", "/auth/options") == {"email": True}
    service.change_grant(token, "ada", ["read", "execute"], email="Ada@Example.com")
    with pytest.raises(Diagnostic) as caught:
        service.change_grant(token, "bob", ["read"], email="ada@example.com")
    assert caught.value.data["code"] == "CREDENTIAL_IN_USE"

    # An unknown address gets the same answers, and no email.
    unknown = client.call("POST", "/auth/email/start", {"email": "nobody@example.com"})
    assert set(unknown) == {"challenge", "expiresIn"}

    def guess():
        status, envelope, _ = client.raw(
            "POST",
            "/auth/email/verify",
            {"challenge": unknown["challenge"], "code": "123456"},
        )
        return status, envelope["diagnostics"][0]

    for left in (4, 3, 2, 1, 0):
        assert guess() == (409, {"code": "INVALID_CODE", "attemptsLeft": left})
    assert guess() == (409, {"code": "INVALID_CODE"})
    assert mailbox.messages == []

    # Wrong codes count against the challenge; the fifth locks it.
    started = client.call("POST", "/auth/email/start", {"email": "ada@example.com"})
    code = mailbox.code("ada@example.com", 1)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    status, envelope, _ = client.raw(
        "POST", "/auth/email/verify", {"challenge": started["challenge"], "code": wrong}
    )
    assert status == 409 and envelope["diagnostics"][0] == {
        "code": "INVALID_CODE",
        "attemptsLeft": 4,
    }
    for _ in range(4):
        client.raw(
            "POST",
            "/auth/email/verify",
            {"challenge": started["challenge"], "code": wrong},
        )
    with pytest.raises(Diagnostic):
        client.call(
            "POST",
            "/auth/email/verify",
            {"challenge": started["challenge"], "code": code},
        )

    session = sign_in(client, mailbox, "ada@example.com", 2)
    assert session["expiresIn"] == 900
    status = client.call("GET", "/workspace", token=session["accessToken"])
    assert status["actor"] == "ada" and status["permissions"] == ["execute", "read"]
    # A code works once.
    with pytest.raises(Diagnostic):
        client.call(
            "POST",
            "/auth/email/verify",
            {
                "challenge": started["challenge"],
                "code": mailbox.code("ada@example.com", 2),
            },
        )

    # Refresh rotates both tokens.
    renewed = client.call(
        "POST", "/auth/refresh", {"refreshToken": session["refreshToken"]}
    )
    assert renewed["accessToken"] != session["accessToken"]
    with pytest.raises(Diagnostic):
        client.call("GET", "/workspace", token=session["accessToken"])
    assert (
        client.call("GET", "/workspace", token=renewed["accessToken"])["actor"] == "ada"
    )
    # Replaying the old refresh token ends the session.
    with pytest.raises(Diagnostic):
        client.call("POST", "/auth/refresh", {"refreshToken": session["refreshToken"]})
    with pytest.raises(Diagnostic):
        client.call("GET", "/workspace", token=renewed["accessToken"])

    # Permission changes apply at once; an email change ends sessions.
    session = sign_in(client, mailbox, "ada@example.com", 3)
    service.change_grant(token, "ada", ["read"])
    status = client.call("GET", "/workspace", token=session["accessToken"])
    assert status["permissions"] == ["read"]
    service.change_grant(token, "ada", ["read"], email="ada@new.example.com")
    with pytest.raises(Diagnostic):
        client.call("GET", "/workspace", token=session["accessToken"])

    session = sign_in(client, mailbox, "ada@new.example.com", 4)
    client.call("POST", "/auth/logout", {}, token=session["accessToken"])
    with pytest.raises(Diagnostic):
        client.call("GET", "/workspace", token=session["accessToken"])
    with pytest.raises(Diagnostic):
        client.call("POST", "/auth/refresh", {"refreshToken": session["refreshToken"]})


@needs_db
@pytest.mark.parametrize("days", [1, 7, 30])
def test_console_session_has_an_absolute_deadline(api, days):
    service, client, mailbox, token, auth = api
    auth.console_lifetime = console_session_seconds(str(days))
    service.change_grant(token, "ada", ["read"], email="ada@example.com")
    session = sign_in(client, mailbox, "ada@example.com", 1)
    assert session["expiresIn"] == 900
    with auth.db() as conn:
        row = conn.execute(
            "SELECT expires-created AS lifetime, access_expires-created AS access_lifetime "
            "FROM auth_sessions WHERE workspace_id=%s", (service.workspace,),
        ).fetchone()
        assert abs(row["lifetime"].total_seconds() - days * 86400) < 1
        assert abs(row["access_lifetime"].total_seconds() - 900) < 1
        # Simulate the end of the session without waiting days.
        deadline = conn.execute(
            "UPDATE auth_sessions SET expires=clock_timestamp() + interval '10 seconds', "
            "access_expires=clock_timestamp() - interval '1 second' "
            "WHERE workspace_id=%s RETURNING expires", (service.workspace,),
        ).fetchone()["expires"]
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("GET", "/workspace", token=session["accessToken"])
    renewed = client.call("POST", "/auth/refresh", {"refreshToken": session["refreshToken"]})
    assert 0 < renewed["expiresIn"] <= 10
    with auth.db() as conn:
        row = conn.execute(
            "SELECT expires, access_expires FROM auth_sessions WHERE workspace_id=%s",
            (service.workspace,),
        ).fetchone()
        assert row["expires"] == deadline
        assert row["access_expires"] == deadline
        conn.execute(
            "UPDATE auth_sessions SET expires=clock_timestamp() - interval '1 second' "
            "WHERE workspace_id=%s", (service.workspace,),
        )
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("GET", "/workspace", token=renewed["accessToken"])
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("POST", "/auth/refresh", {"refreshToken": renewed["refreshToken"]})


@needs_db
@pytest.mark.parametrize("end", ["logout", "replay", "grant_change"])
def test_extended_console_session_can_still_be_revoked(api, end):
    service, client, mailbox, token, auth = api
    auth.console_lifetime = console_session_seconds("30")
    service.change_grant(token, "ada", ["read"], email="ada@example.com")
    session = sign_in(client, mailbox, "ada@example.com", 1)
    renewed = client.call("POST", "/auth/refresh", {"refreshToken": session["refreshToken"]})
    if end == "logout":
        client.call("POST", "/auth/logout", {}, token=renewed["accessToken"])
    elif end == "replay":
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            client.call("POST", "/auth/refresh", {"refreshToken": session["refreshToken"]})
    else:
        service.change_grant(token, "ada", ["read"], email="new@example.com")
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("GET", "/workspace", token=renewed["accessToken"])
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("POST", "/auth/refresh", {"refreshToken": renewed["refreshToken"]})


@needs_db
def test_replaying_any_used_refresh_token_ends_the_session(api):
    service, client, mailbox, token, auth = api
    service.change_grant(token, "ada", ["read"], email="ada@example.com")

    def renew(refresh_token):
        return client.call("POST", "/auth/refresh", {"refreshToken": refresh_token})

    stolen = sign_in(client, mailbox, "ada@example.com", 1)["refreshToken"]
    thief = renew(renew(renew(stolen)["refreshToken"])["refreshToken"])
    # The owner presents the copy the thief renewed three times over.
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        renew(stolen)
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("GET", "/workspace", token=thief["accessToken"])
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        renew(thief["refreshToken"])

    # Used tokens are kept only as long as their session.
    with auth.db() as conn:
        used = "SELECT count(*) AS n FROM auth_used_refresh_tokens WHERE workspace_id=%s"
        assert conn.execute(used, (service.workspace,)).fetchone()["n"] == 3
        conn.execute(
            "UPDATE auth_sessions SET expires=clock_timestamp() - interval '2 days' "
            "WHERE workspace_id=%s",
            (service.workspace,),
        )
        auth.prune(conn)
        assert conn.execute(used, (service.workspace,)).fetchone()["n"] == 0


@needs_db
def test_migrating_keeps_sessions_and_the_token_they_last_rotated_from(api):
    service, client, mailbox, token, _ = api
    service.change_grant(token, "ada", ["read"], email="ada@example.com")

    def renew(refresh_token):
        return client.call("POST", "/auth/refresh", {"refreshToken": refresh_token})

    old = sign_in(client, mailbox, "ada@example.com", 1)["refreshToken"]
    current = renew(old)["refreshToken"]
    # Version 5 remembered one used token, in the session's row.
    with service.storage.connect() as conn:
        conn.execute(
            "ALTER TABLE auth_sessions ADD COLUMN IF NOT EXISTS previous_refresh_hash text"
        )
        conn.execute(
            "UPDATE auth_sessions SET previous_refresh_hash=%s WHERE workspace_id=%s",
            (token_hash(old), service.workspace),
        )
        conn.execute(
            "DELETE FROM auth_used_refresh_tokens WHERE workspace_id=%s",
            (service.workspace,),
        )
    service.storage.migrate()
    service.storage.migrate()  # Running it again changes nothing.

    renewed = renew(current)
    assert client.call("GET", "/workspace", token=renewed["accessToken"])
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        renew(old)
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        renew(renewed["refreshToken"])


@needs_db
@pytest.mark.parametrize(
    "change, back",
    [
        ({"email": "new@example.com"}, {"email": "ada@example.com"}),
        (
            {"credential": "ada-second-grant-token-test-secret"},
            {"credential": "ada-first-grant-token-test-secret"},
        ),
    ],
)
def test_changing_a_grant_email_or_token_ends_its_sessions(api, change, back):
    service, client, mailbox, token, _ = api
    service.change_grant(
        token, "ada", ["read"], "ada-first-grant-token-test-secret", "ada@example.com"
    )
    session = sign_in(client, mailbox, "ada@example.com", 1)
    agents = []
    # Approved by the person signed in by email, and with the grant token.
    for approver in (session["accessToken"], "ada-first-grant-token-test-secret"):
        exchange = approve_agent(client, approver, "read")
        status, tokens, _ = client.raw("POST", "/oauth/token", exchange, form=True)
        assert status == 200, tokens
        agents.append((exchange["client_id"], tokens))
    # Approved, but the code not exchanged yet.
    pending = approve_agent(client, "ada-first-grant-token-test-secret", "read")

    # A change that leaves the email and token alone ends nothing.
    service.change_grant(token, "ada", ["read", "execute"])
    assert client.call("GET", "/workspace", token=session["accessToken"])
    assert len(client.call("GET", "/auth/agents", token=token)) == 2

    for values in (change, back):  # changing back revives nothing
        service.change_grant(token, "ada", None, **values)
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            client.call("GET", "/workspace", token=session["accessToken"])
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            client.call(
                "POST", "/auth/refresh", {"refreshToken": session["refreshToken"]}
            )
        for client_id, tokens in agents:
            assert client.mcp(tokens["access_token"], "tools/list")[0] == 401
            status, problem, _ = client.raw(
                "POST",
                "/oauth/token",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": tokens["refresh_token"],
                    "client_id": client_id,
                },
                form=True,
            )
            assert status == 400 and problem["error"] == "invalid_grant"
        assert client.call("GET", "/auth/agents", token=token) == []
        status, problem, _ = client.raw("POST", "/oauth/token", pending, form=True)
        assert status == 400 and problem["error"] == "invalid_grant"


@needs_db
def test_a_session_renewing_during_a_grant_change_does_not_fail_it(api, monkeypatch):
    service, client, mailbox, token, auth = api
    service.change_grant(token, "ada", ["read"], email="ada@example.com")
    session = sign_in(client, mailbox, "ada@example.com", 1)
    renewed = []
    authorize_grant = service.authorize

    def authorize_then_renew(conn, caller, permission):
        actor = authorize_grant(conn, caller, permission)
        # The agent's renewal commits while the change is under way.
        with auth.db() as other:
            renewed.append(auth.rotate(other, session["refreshToken"]))
        return actor

    monkeypatch.setattr(service, "authorize", authorize_then_renew)
    service.change_grant(token, "ada", ["read"], email="new@example.com")
    monkeypatch.undo()
    _, access, _ = renewed[0]
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("GET", "/workspace", token=access)
    service.change_grant(token, "ada", ["read"], email="ada@example.com")
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("GET", "/workspace", token=access)


@needs_db
def test_an_administrator_creates_and_removes_access_tokens(api):
    _, client, _, token, _ = api

    def grant(actor, caller=token, **body):
        return client.call("POST", "/grants", {"actor": actor, **body}, token=caller)

    def refused(value):
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            client.call("GET", "/workspace", token=value)

    # A script's account needs no email: the server makes its token.
    first = grant("robot", permissions=["read"], tokenAction="issue")["token"]
    assert client.call("GET", "/workspace", token=first)["actor"] == "robot"
    listed = client.call("GET", "/grants", token=token)["grants"]
    assert {g["actor"]: (g["email"], g["token"]) for g in listed}["robot"] == (
        None,
        True,
    )

    second = grant("robot", tokenAction="issue")["token"]
    refused(first)
    assert client.call("GET", "/workspace", token=second)["permissions"] == ["read"]

    assert "token" not in grant("robot", tokenAction="remove")
    refused(second)
    # The account stays without a way to sign in, and can still be changed.
    assert grant("robot", permissions=["read", "execute"])["email"] is None
    with pytest.raises(Diagnostic, match="CREDENTIAL_REQUIRED"):
        grant("nobody", permissions=["read"])
    for bad in ({"tokenAction": "rotate"}, {"tokenAction": "issue", "credential": "x"}):
        with pytest.raises(Diagnostic, match="INVALID_REQUEST"):
            grant("robot", **bad)

    events = client.call("GET", "/audit?action=grant", token=token)["events"]
    assert [e["details"].get("token") for e in events] == [
        None,
        "removed",
        "issued",
        "issued",
    ]
    assert first not in str(events) and second not in str(events)

    # The last administrator's token can be replaced, but not removed.
    with pytest.raises(Diagnostic, match="LAST_ADMINISTRATOR"):
        grant("operator", tokenAction="remove")
    replaced = grant("operator", tokenAction="issue")["token"]
    refused(token)
    assert client.call("GET", "/workspace", token=replaced)["actor"] == "operator"


@needs_db
def test_a_new_token_ends_only_what_used_the_old_one(api):
    service, client, mailbox, token, _ = api
    service.change_grant(token, "ada", ["read"], email="ada@example.com")
    session = sign_in(client, mailbox, "ada@example.com", 1)

    def change(action):
        body = {"actor": "ada", "tokenAction": action}
        return client.call("POST", "/grants", body, token=token).get("token")

    def signed_in():
        status = client.call("GET", "/workspace", token=session["accessToken"])
        return status["actor"] == "ada"

    def agent(approver):
        exchange = approve_agent(client, approver, "read")
        status, tokens, _ = client.raw("POST", "/oauth/token", exchange, form=True)
        assert status == 200, tokens
        return tokens["access_token"]

    # A first token invalidates nothing.
    current = change("issue")
    assert signed_in()
    for action in ("issue", "remove"):
        by_token = agent(current)
        by_email = agent(session["accessToken"])
        pending = approve_agent(client, current, "read")
        current = change(action)
        assert client.mcp(by_token, "tools/list")[0] == 401
        assert client.mcp(by_email, "tools/list")[0] == 200
        status, problem, _ = client.raw("POST", "/oauth/token", pending, form=True)
        assert status == 400 and problem["error"] == "invalid_grant"
        assert signed_in()


@needs_db
def test_email_sign_in_is_rate_limited(api):
    _, client, _, _, _ = api
    for _ in range(5):
        client.call("POST", "/auth/email/start", {"email": "flood@example.com"})
    status, envelope, headers = client.raw(
        "POST", "/auth/email/start", {"email": "flood@example.com"}
    )
    assert status == 429 and envelope["diagnostics"][0]["code"] == "RATE_LIMITED"
    assert int(headers["Retry-After"]) >= 1


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def authorize(
    client, client_id, challenge, *, scope=None, redirect="http://127.0.0.1:41000/cb"
):
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        "resource": client.base + "/mcp",
    }
    if scope:
        query["scope"] = scope
    status, _, headers = client.raw("GET", "/oauth/authorize?" + urlencode(query))
    assert status == 302
    return headers["Location"]


def consent_request(location):
    fragment = urlsplit(location).fragment
    assert fragment.startswith("/oauth/consent?")
    return parse_qs(fragment.split("?", 1)[1])["request"][0]


@needs_db
def test_agent_authorizes_with_oauth(api):
    service, client, mailbox, token, auth = api
    service.change_grant(token, "ada", ["read", "execute"], email="ada@example.com")

    # Discovery starts from a 401 at the MCP endpoint.
    status, body, headers = client.mcp(None, "tools/list")
    assert status == 401
    metadata_url = re.search(
        r'resource_metadata="([^"]+)"', headers["WWW-Authenticate"]
    )[1]
    status, resource, _ = client.raw("GET", urlsplit(metadata_url).path)
    assert resource["resource"] == client.base + "/mcp"
    status, server, _ = client.raw("GET", "/.well-known/oauth-authorization-server")
    assert server["issuer"] == client.base == resource["authorization_servers"][0]
    assert server["code_challenge_methods_supported"] == ["S256"]

    status, registered, _ = client.raw(
        "POST",
        "/oauth/register",
        {
            "client_name": "Test agent",
            "redirect_uris": ["http://127.0.0.1/cb"],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert status == 201 and "client_secret" not in registered
    client_id = registered["client_id"]
    for bad in (
        {"redirect_uris": ["http://evil.example/cb"]},
        {"redirect_uris": ["https://ok.example/cb"], "grant_types": ["implicit"]},
        {"redirect_uris": ["https://ok.example/cb"], "scope": "everything"},
    ):
        status, problem, _ = client.raw("POST", "/oauth/register", bad)
        assert status == 400 and problem["error"].startswith("invalid_")

    # Without PKCE the error goes back to the client.
    status, _, headers = client.raw(
        "GET",
        "/oauth/authorize?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1:41000/cb",
                "state": "s",
            }
        ),
    )
    assert status == 302 and "error=invalid_request" in headers["Location"]
    # An unregistered redirect is never followed.
    status, problem, _ = client.raw(
        "GET",
        "/oauth/authorize?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://evil.example/cb",
            }
        ),
    )
    assert status == 400 and problem["error"] == "invalid_request"

    verifier, challenge = pkce()
    request_id = consent_request(authorize(client, client_id, challenge))
    person = sign_in(client, mailbox, "ada@example.com", 1)["accessToken"]
    described = client.call("GET", f"/oauth/requests/{request_id}", token=person)
    assert described["client"]["name"] == "Test agent"
    assert described["requested"] == ["read", "publish", "execute", "administer"]
    assert described["grantable"] == ["read", "execute"]
    with pytest.raises(Diagnostic):
        client.call("GET", f"/oauth/requests/{request_id}")
    with pytest.raises(Diagnostic) as caught:
        client.call(
            "POST",
            f"/oauth/requests/{request_id}/decision",
            {"approve": True, "scopes": ["publish"]},
            token=person,
        )
    assert caught.value.data["code"] == "SCOPE_NOT_GRANTABLE"
    decision = client.call(
        "POST",
        f"/oauth/requests/{request_id}/decision",
        {"approve": True, "scopes": ["read"]},
        token=person,
    )
    redirect = urlsplit(decision["redirect"])
    assert redirect.netloc == "127.0.0.1:41000"
    returned = parse_qs(redirect.query)
    assert returned["state"] == ["xyz"] and returned["iss"] == [client.base]
    code = returned["code"][0]
    # A decided request can't be decided again.
    with pytest.raises(Diagnostic):
        client.call(
            "POST",
            f"/oauth/requests/{request_id}/decision",
            {"approve": True},
            token=person,
        )

    exchange = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:41000/cb",
        "client_id": client_id,
        "code_verifier": verifier,
    }
    status, problem, _ = client.raw(
        "POST", "/oauth/token", {**exchange, "code_verifier": pkce()[0]}, form=True
    )
    assert status == 400 and problem["error"] == "invalid_grant"
    status, tokens, headers = client.raw("POST", "/oauth/token", exchange, form=True)
    assert status == 200, tokens
    assert tokens["token_type"] == "Bearer" and tokens["scope"] == "read"
    assert headers["Cache-Control"] == "no-store"
    agent = tokens["access_token"]

    # The agent sees only what the approved scope allows.
    status, listed, _ = client.mcp(agent, "tools/list")
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert {"list_workflows", "list_recipes", "workspace_status"} <= names
    assert "submit_run" not in names and "pause_execution" not in names
    status, called, _ = client.mcp(
        agent, "tools/call", {"name": "workspace_status", "arguments": {}}
    )
    assert called["result"]["structuredContent"]["permissions"] == ["read"]
    status, called, _ = client.mcp(
        agent, "tools/call", {"name": "list_recipes", "arguments": {}}
    )
    assert not called["result"]["isError"]
    status, called, _ = client.mcp(
        agent, "tools/call", {"name": "new_request_key", "arguments": {}}
    )
    assert called["error"]["code"] == -32602
    # Notifications are accepted without an answer.
    status, body, _ = client.mcp(agent, "notifications/initialized", id=None)
    assert status == 202 and body is None
    # A browser on another origin is refused.
    status, _, _ = client.mcp(
        agent, "tools/list", headers={"Origin": "https://evil.example"}
    )
    assert status == 403
    # Legacy clients name their revision in a header.
    status, legacy, _ = client.raw(
        "POST",
        "/mcp",
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        token=agent,
        headers={"MCP-Protocol-Version": "2025-06-18"},
    )
    assert status == 200 and "resultType" not in legacy["result"]

    # Client tokens work only at the MCP endpoint and can't approve clients.
    with pytest.raises(Diagnostic):
        client.call("GET", "/workspace", token=agent)
    verifier2, challenge2 = pkce()
    second = consent_request(authorize(client, client_id, challenge2, scope="read"))
    with pytest.raises(Diagnostic):
        client.call("GET", f"/oauth/requests/{second}", token=agent)

    # Replaying the code fails and ends the session it started.
    status, problem, _ = client.raw("POST", "/oauth/token", exchange, form=True)
    assert status == 400 and problem["error"] == "invalid_grant"
    assert client.mcp(agent, "tools/list")[0] == 401

    # The grant token also approves, and refresh can narrow but not widen.
    decision = client.call(
        "POST", f"/oauth/requests/{second}/decision", {"approve": True}, token=token
    )
    code = parse_qs(urlsplit(decision["redirect"]).query)["code"][0]
    status, tokens, _ = client.raw(
        "POST",
        "/oauth/token",
        {**exchange, "code": code, "code_verifier": verifier2},
        form=True,
    )
    assert status == 200 and tokens["scope"] == "read"
    refresh = {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": client_id,
    }
    status, problem, _ = client.raw(
        "POST", "/oauth/token", {**refresh, "scope": "read execute"}, form=True
    )
    assert status == 400
    status, renewed, _ = client.raw("POST", "/oauth/token", refresh, form=True)
    assert status == 200 and renewed["refresh_token"] != tokens["refresh_token"]
    assert client.mcp(tokens["access_token"], "tools/list")[0] == 401
    assert client.mcp(renewed["access_token"], "tools/list")[0] == 200

    # Revocation ends the session and always answers 200.
    status, _, _ = client.raw(
        "POST",
        "/oauth/revoke",
        {"token": renewed["refresh_token"], "client_id": client_id},
        form=True,
    )
    assert status == 200
    assert client.mcp(renewed["access_token"], "tools/list")[0] == 401
    status, _, _ = client.raw(
        "POST", "/oauth/revoke", {"token": "unknown", "client_id": client_id}, form=True
    )
    assert status == 200

    # People see and disconnect their agents; administrators see everyone's.
    status, again, _ = client.raw("POST", "/oauth/token", refresh, form=True)
    assert status == 400  # that refresh token was revoked above
    fourth_verifier, fourth_challenge = pkce()
    fourth = consent_request(authorize(client, client_id, fourth_challenge))
    decision = client.call(
        "POST",
        f"/oauth/requests/{fourth}/decision",
        {"approve": True, "scopes": ["read"]},
        token=person,
    )
    code = parse_qs(urlsplit(decision["redirect"]).query)["code"][0]
    status, connected, _ = client.raw(
        "POST",
        "/oauth/token",
        {**exchange, "code": code, "code_verifier": fourth_verifier},
        form=True,
    )
    assert status == 200
    mine = client.call("GET", "/auth/agents", token=person)
    assert [(a["actor"], a["client"]["name"], a["scopes"]) for a in mine] == [
        ("ada", "Test agent", ["read"])
    ]
    assert client.call("GET", "/auth/agents", token=token)[0]["id"] == mine[0]["id"]
    service.change_grant(token, "eve", ["read"], email="eve@example.com")
    eve = sign_in(client, mailbox, "eve@example.com", 2)["accessToken"]
    assert client.call("GET", "/auth/agents", token=eve) == []
    with pytest.raises(Diagnostic) as caught:
        client.call("POST", f"/auth/agents/{mine[0]['id']}/disconnect", {}, token=eve)
    assert caught.value.data["code"] == "AGENT_NOT_FOUND"
    with pytest.raises(Diagnostic):
        client.call("GET", "/auth/agents", token=connected["access_token"])
    client.call("POST", f"/auth/agents/{mine[0]['id']}/disconnect", {}, token=person)
    assert client.mcp(connected["access_token"], "tools/list")[0] == 401
    assert client.call("GET", "/auth/agents", token=person) == []

    # Denying sends access_denied back to the client.
    third = consent_request(authorize(client, client_id, pkce()[1]))
    decision = client.call(
        "POST", f"/oauth/requests/{third}/decision", {"approve": False}, token=person
    )
    assert parse_qs(urlsplit(decision["redirect"]).query)["error"] == ["access_denied"]


def approve_agent(client, approver, scope=None):
    """Register a client and have approver consent to it. Returns the form that
    exchanges the authorization code."""
    redirect = "http://127.0.0.1:41000/cb"
    _, registered, _ = client.raw(
        "POST",
        "/oauth/register",
        {
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "none",
        },
    )
    client_id = registered["client_id"]
    verifier, challenge = pkce()
    request_id = consent_request(authorize(client, client_id, challenge, scope=scope))
    decision = client.call(
        "POST",
        f"/oauth/requests/{request_id}/decision",
        {"approve": True},
        token=approver,
    )
    return {
        "grant_type": "authorization_code",
        "code": parse_qs(urlsplit(decision["redirect"]).query)["code"][0],
        "redirect_uri": redirect,
        "client_id": client_id,
        "code_verifier": verifier,
    }


@needs_db
def test_a_narrower_refresh_leaves_the_session_its_scope(api):
    _, client, _, token, _ = api
    exchange = approve_agent(client, token, "read execute")
    client_id = exchange["client_id"]
    status, tokens, _ = client.raw("POST", "/oauth/token", exchange, form=True)
    assert status == 200, tokens

    def renew(tokens, **scope):
        status, renewed, _ = client.raw(
            "POST",
            "/oauth/token",
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client_id,
                **scope,
            },
            form=True,
        )
        assert status == 200, renewed
        _, called, _ = client.mcp(
            renewed["access_token"],
            "tools/call",
            {"name": "workspace_status", "arguments": {}},
        )
        permissions = called["result"]["structuredContent"]["permissions"]
        return renewed, renewed["scope"], permissions

    narrowed, scope, permissions = renew(tokens, scope="read")
    assert (scope, permissions) == ("read", ["read"])
    restored, scope, permissions = renew(narrowed)
    assert (scope, permissions) == ("read execute", ["execute", "read"])
    narrowed, _, _ = renew(restored, scope="read")
    assert renew(narrowed, scope="execute")[1:] == ("execute", ["execute"])


@needs_db
def test_confidential_clients_authenticate(api):
    service, client, _, token, _ = api
    status, registered, _ = client.raw(
        "POST",
        "/oauth/register",
        {
            "redirect_uris": ["https://agent.example/cb"],
            "token_endpoint_auth_method": "client_secret_basic",
            "scope": "read",
        },
    )
    assert status == 201 and registered["client_secret"]
    client_id, secret = registered["client_id"], registered["client_secret"]
    verifier, challenge = pkce()
    request_id = consent_request(
        authorize(client, client_id, challenge, redirect="https://agent.example/cb")
    )
    decision = client.call(
        "POST", f"/oauth/requests/{request_id}/decision", {"approve": True}, token=token
    )
    code = parse_qs(urlsplit(decision["redirect"]).query)["code"][0]
    exchange = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "https://agent.example/cb",
        "code_verifier": verifier,
    }
    wrong = base64.b64encode(f"{client_id}:nope".encode()).decode()
    status, problem, headers = client.raw(
        "POST",
        "/oauth/token",
        exchange,
        form=True,
        headers={"Authorization": f"Basic {wrong}"},
    )
    assert status == 401 and problem["error"] == "invalid_client"
    right = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    status, tokens, _ = client.raw(
        "POST",
        "/oauth/token",
        exchange,
        form=True,
        headers={"Authorization": f"Basic {right}"},
    )
    assert status == 200 and "refresh_token" not in tokens and tokens["scope"] == "read"


@needs_db
def test_authorization_requests_are_bounded_without_email(api):
    service, client, _, _, auth = api
    # Without SMTP nothing else ever removes what has expired.
    auth.mailer = None
    status, registered, _ = client.raw(
        "POST",
        "/oauth/register",
        {
            "redirect_uris": ["http://127.0.0.1/cb"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert status == 201
    _, challenge = pkce()

    def request():
        return consent_request(authorize(client, registered["client_id"], challenge))

    def stored():
        with auth.db() as conn:
            return [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM oauth_requests WHERE workspace_id=%s ORDER BY created",
                    (service.workspace,),
                )
            ]

    first = [request() for _ in range(PENDING_REQUESTS)]
    assert stored() == first
    # One more than a client may have replaces its oldest.
    newer = request()
    assert stored() == first[1:] + [newer]

    with auth.db() as conn:
        conn.execute(
            "UPDATE oauth_requests SET expires = clock_timestamp() - interval '2 days' "
            "WHERE workspace_id=%s",
            (service.workspace,),
        )
    last = request()
    assert stored() == [last]

    for _ in range(AUTHORIZATIONS[0] - PENDING_REQUESTS - 2):
        request()
    status, body, _ = client.raw("GET", "/oauth/authorize")
    assert status == 429 and body["error"] == "slow_down"
    assert len(stored()) == PENDING_REQUESTS


@needs_db
def test_a_presented_redirect_uri_must_pass_the_same_checks(api):
    """A loopback-matching presented redirect_uri still must be well-formed:
    the presented string, not only the registered one, is what the consent
    page shows and the final redirect uses."""
    service, client, _, _, _ = api
    status, registered, _ = client.raw(
        "POST",
        "/oauth/register",
        {
            "redirect_uris": ["http://127.0.0.1/cb"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert status == 201
    _, challenge = pkce()
    status, body, _ = client.raw(
        "GET",
        "/oauth/authorize?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": registered["client_id"],
                # Loopback-matches the registered URI by hostname and path,
                # as RFC 8252 allows for a different port, but carries a
                # backslash a browser would read differently than Python's
                # urlsplit does.
                "redirect_uri": r"http://localhost:9\@127.0.0.1/cb",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        ),
    )
    assert status == 400 and body["error"] == "invalid_request"


@needs_db
def test_publishing_with_the_lock_and_fixtures_as_text_keeps_their_numbers(api):
    from test_service import RECIPE, SOURCE, fixtures

    _, client, _, token, _ = api
    source = SOURCE.replace(
        '"repo": Input(str, min_length=1),',
        '"repo": Input(str, min_length=1),\n    "weight": Input(float, minimum=1.0),',
    )
    assert source != SOURCE
    body = {"source": source, "base": "new", "lockText": True}
    # A caller that hasn't read the recipe's name leaves it to the server.
    candidate = client.call("POST", "/recipes/resolve", body, token)
    lock = candidate["lock"]
    assert lock["recipe"] == RECIPE and json.loads(candidate["lockText"]) == lock
    texts = {}
    for name, fixture in fixtures(lock).items():
        fixture["inputs"]["weight"] = 1.0
        texts[name] = json.dumps(fixture, indent=2)
    publication = {
        "source": source,
        "base": "new",
        "lock": candidate["lockText"],
        "accepted": candidate["planDigest"],
        "fixtures": texts,
        "planDigest": candidate["planDigest"],
    }
    path = f"/recipes/{RECIPE}/revisions"
    # What a browser would send back after reading the lock: 1.0 becomes 1,
    # which is not the lock the service signed.
    browser = candidate["lockText"].replace('"minimum":1.0', '"minimum":1')
    assert browser != candidate["lockText"]
    with pytest.raises(Diagnostic, match="INVALID_LOCK"):
        client.call("POST", path, {**publication, "lock": browser}, token)
    broken = {**texts, "success.json": "{not json"}
    with pytest.raises(Diagnostic, match="INVALID_FIXTURE"):
        client.call("POST", path, {**publication, "fixtures": broken}, token)

    published = client.call("POST", path, publication, token)
    record = client.call(
        "GET", f"{path}/{published['revision']}?text=1", token=token
    )
    assert record["fixtures"]["success.json"]["inputs"]["weight"] == 1.0
    assert '"weight": 1.0' in record["fixtureTexts"]["success.json"]
    plain = client.call("GET", f"{path}/{published['revision']}", token=token)
    assert "fixtureTexts" not in plain


@needs_db
def test_resolving_without_a_name_refuses_a_caller_before_reading_the_source(api):
    service, client, _, token, _ = api
    viewer = "viewer-token-for-console-tests-test-secret"
    service.change_grant(token, "viewer", ["read"], viewer)
    body = {"source": "not python (", "base": "new"}
    for caller in (viewer, "unknown-token"):
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            client.call("POST", "/recipes/resolve", body, caller)
    with pytest.raises(Diagnostic, match="SYNTAX_ERROR"):
        client.call("POST", "/recipes/resolve", body, token)
    with pytest.raises(Diagnostic, match="INVALID_REQUEST"):
        client.call("POST", "/recipes/resolve", {"source": 7, "base": "new"}, token)


@needs_db
def test_an_administrator_signed_in_by_email_adds_a_user_who_can_sign_in(api):
    service, client, mailbox, token, auth = api
    service.change_grant(
        token, "ada", ["read", "administer"], email="ada@example.com"
    )
    auth.domains = frozenset({"example.com"})
    session = sign_in(client, mailbox, "ada@example.com", 1)["accessToken"]

    listed = client.call("GET", "/grants", token=session)
    assert listed["signIn"] == {"email": True, "domains": ["example.com"]}
    added = client.call(
        "POST",
        "/grants",
        {"actor": "bob", "permissions": ["read"], "email": "Bob@Example.com"},
        session,
    )
    assert added["email"] == "bob@example.com"
    bob = sign_in(client, mailbox, "bob@example.com", 2)["accessToken"]
    assert client.call("GET", "/workspace", token=bob)["permissions"] == ["read"]
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        client.call("GET", "/grants", token=bob)
