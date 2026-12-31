"""Sign-in by emailed code, and OAuth 2.1 for agents at the MCP endpoint.

People sign in to the console with a one-time code sent to the email address
on their grant, or with their grant's token. Agents connect to `/mcp` and are
authorized with OAuth 2.1: the API is both the protected resource and its
authorization server, and a signed-in person approves each client on the
console's consent page.

Every secret is a random opaque value stored only as its SHA-256 digest.
Sign-in state lives outside the fenced workspace history: writing a session
never advances the history head. A session acts with its grant's current
permissions, narrowed to the scopes its client was granted, and ends when
the grant's email or token changes or when the restore epoch changes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import smtplib
import ssl
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from email.message import EmailMessage
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg.types.json import Jsonb

from .core import Diagnostic, conflict
from .service import PERMISSIONS, MCPToken, token_hash

CODE_SECONDS = 15 * 60
CODE_ATTEMPTS = 5
ACCESS_SECONDS = 15 * 60
CONSOLE_SESSION_DAYS = 7
MAX_CONSOLE_SESSION_DAYS = 30
CLIENT_SESSION_SECONDS = 30 * 24 * 3600
REQUEST_SECONDS = 10 * 60
GRANT_CODE_SECONDS = 5 * 60
UNUSED_CLIENT_SECONDS = 24 * 3600
# Starting an authorization is unauthenticated and stores a request, so both
# their rate from one address, as (number, seconds), and how many of one
# client's can await an answer are bounded.
AUTHORIZATIONS = (60, 15 * 60)
PENDING_REQUESTS = 20
SCOPES = PERMISSIONS
MCP_PATH = "/mcp"
CONSENT_PATH = "/ui/#/oauth/consent"
EMAIL = re.compile(r"[^@\s]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
FORBIDDEN_SCHEMES = {"javascript", "data", "file", "vbscript", "about", "blob"}
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
TLS_MODES = ("starttls", "ssl", "none")


def invalid_setting(name, hint):
    """Stops the server naming the environment setting it can't use."""
    return Diagnostic(
        "SERVICE_CONFIGURATION_REQUIRED", exit_code=1, setting=name, hint=hint
    )


def normalize_email(value):
    if not isinstance(value, str):
        raise Diagnostic("INVALID_EMAIL")
    email = value.strip().lower()
    if len(email) > 254 or not EMAIL.fullmatch(email):
        raise Diagnostic("INVALID_EMAIL")
    return email


def email_domains(value):
    """The domains whose addresses may sign in by email, from a comma-separated
    list. Empty allows every address on a grant."""
    domains = set()
    for item in (value or "").split(","):
        domain = item.strip().lower().removeprefix("@")
        if not domain:
            continue
        if not EMAIL.fullmatch("a@" + domain):
            raise invalid_setting(
                "ORCHEO_EMAIL_DOMAINS",
                "List domain names separated by commas, such as "
                "example.com,example.org.",
            )
        domains.add(domain)
    return frozenset(domains)


def console_session_seconds(value):
    """Absolute lifetime for new console sessions, in whole days."""
    if value is None:
        return CONSOLE_SESSION_DAYS * 86400
    if (
        not re.fullmatch(r"[0-9]{1,2}", value)
        or not 1 <= int(value) <= MAX_CONSOLE_SESSION_DAYS
    ):
        raise invalid_setting(
            "ORCHEO_CONSOLE_SESSION_DAYS",
            f"Set it to a whole number from 1 to {MAX_CONSOLE_SESSION_DAYS}.",
        )
    return int(value) * 86400


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def challenge_hash(challenge, code):
    # Binding the code to its challenge keeps equal codes from matching
    # across challenges.
    return digest(f"{challenge}:{code}")


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def public_origin(url):
    """Validate the origin the API is reached at. Plain HTTP is loopback only."""
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username
        or parts.password
    ):
        raise ValueError("ORCHEO_PUBLIC_URL must be an origin such as https://host")
    if parts.scheme == "http" and not is_loopback(parts.hostname):
        raise ValueError("ORCHEO_PUBLIC_URL must use https unless it is loopback")
    return f"{parts.scheme}://{parts.netloc}".lower()


class RateLimited(Exception):
    def __init__(self, retry_after):
        super().__init__("RATE_LIMITED")
        self.retry_after = max(1, int(retry_after))


class RateLimiter:
    """Sliding-window limits kept in this process's memory."""

    # How often keys that have fallen idle are dropped.
    SWEEP_SECONDS = 60

    def __init__(self):
        # key: (its window in seconds, the times of its events)
        self.events = {}
        self.swept = time.monotonic()
        self.guard = threading.Lock()

    def recent(self, key, window, now):
        """The times of key's events that are still inside its window."""
        if now - self.swept >= self.SWEEP_SECONDS:
            self.forget_idle(now)
        times = self.events.setdefault(key, (window, deque()))[1]
        while times and times[0] <= now - window:
            times.popleft()
        return times

    def check(self, key, limit, window):
        with self.guard:
            now = time.monotonic()
            times = self.recent(key, window, now)
            if len(times) >= limit:
                raise RateLimited(times[0] + window - now)
            times.append(now)

    def blocked(self, key, limit, window):
        """Seconds until key may act again, without counting an attempt."""
        with self.guard:
            if key not in self.events:
                return None
            now = time.monotonic()
            times = self.recent(key, window, now)
            if len(times) >= limit:
                return times[0] + window - now
            return None

    def record(self, key, window):
        with self.guard:
            now = time.monotonic()
            self.recent(key, window, now).append(now)

    def forget_idle(self, now):
        """Drop keys with no event left in their window, so that the table
        holds only those seen lately."""
        self.swept = now
        idle = [
            key
            for key, (window, times) in self.events.items()
            if not times or times[-1] <= now - window
        ]
        for key in idle:
            del self.events[key]


class SmtpMailer:
    def __init__(
        self, host, port, sender, username=None, password=None, tls="starttls"
    ):
        if tls not in TLS_MODES:
            raise ValueError("ORCHEO_SMTP_TLS must be starttls, ssl or none")
        self.host, self.port, self.sender = host, port, sender
        self.username, self.password, self.tls = username, password, tls

    def send(self, to, subject, body):
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        # Without a context, smtplib accepts any certificate.
        context = ssl.create_default_context()
        if self.tls == "ssl":
            server = smtplib.SMTP_SSL(self.host, self.port, timeout=20, context=context)
        else:
            server = smtplib.SMTP(self.host, self.port, timeout=20)
        with server as smtp:
            if self.tls == "starttls":
                smtp.starttls(context=context)
            if self.username:
                smtp.login(self.username, self.password or "")
            smtp.send_message(message)


class LogMailer:
    """Development only: write sign-in messages to the API's standard error."""

    def __init__(self, stream=None):
        self.stream = stream or sys.stderr

    def send(self, to, subject, body):
        print(
            f"[orcheo] email to {to}: {subject}\n{body}", file=self.stream, flush=True
        )


def mailer_from_env(environ=os.environ):
    host = environ.get("ORCHEO_SMTP_HOST")
    if host:
        sender = environ.get("ORCHEO_SMTP_FROM")
        if not sender:
            raise invalid_setting(
                "ORCHEO_SMTP_FROM", "Set the sender's address, or unset ORCHEO_SMTP_HOST."
            )
        tls = environ.get("ORCHEO_SMTP_TLS", "starttls")
        if tls not in TLS_MODES:
            raise invalid_setting("ORCHEO_SMTP_TLS", "Set it to starttls, ssl or none.")
        port = environ.get("ORCHEO_SMTP_PORT", "465" if tls == "ssl" else "587")
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) < 65536:
            raise invalid_setting("ORCHEO_SMTP_PORT", "Set it to a port from 1 to 65535.")
        return SmtpMailer(
            host,
            int(port),
            sender,
            environ.get("ORCHEO_SMTP_USERNAME"),
            environ.get("ORCHEO_SMTP_PASSWORD"),
            tls,
        )
    if environ.get("ORCHEO_AUTH_LOG_CODES") == "1":
        return LogMailer()
    return None


class OAuthError(Exception):
    """An error answered in RFC 6749 form rather than in the API envelope."""

    def __init__(self, error, description=None, status=400):
        super().__init__(error)
        self.error, self.description, self.status = error, description, status

    def body(self):
        body = {"error": self.error}
        if self.description:
            body["error_description"] = self.description
        return body


def scope_list(value, default=SCOPES):
    if value is None or value == "":
        return list(default)
    if not isinstance(value, str):
        raise OAuthError("invalid_scope")
    scopes = value.split()
    if not scopes or not set(scopes) <= set(SCOPES):
        raise OAuthError("invalid_scope", "Supported scopes: " + " ".join(SCOPES))
    return [scope for scope in SCOPES if scope in scopes]


def redirect_uri_problem(uri):
    if not isinstance(uri, str) or not uri or len(uri) > 2000:
        return "Redirect URIs must be non-empty strings"
    if not uri.isascii() or "\\" in uri or any(c.isspace() for c in uri):
        # A URI is ASCII and holds neither of the others. A browser maps,
        # strips or reinterprets them in ways urlsplit doesn't, so the host
        # the consent page shows could differ from the one it navigates to.
        return "Redirect URIs must be ASCII, without backslashes or whitespace"
    try:
        parts = urlsplit(uri)
    except ValueError:
        return "Redirect URIs must be well-formed"
    scheme = parts.scheme.lower()
    if not scheme or parts.fragment or "#" in uri:
        return "Redirect URIs need a scheme and no fragment"
    if scheme in FORBIDDEN_SCHEMES:
        return f"The {scheme} scheme is not allowed"
    if parts.username or parts.password:
        return "Redirect URIs can't carry a username or password"
    if "%" in parts.netloc:
        # A browser decodes a host that the consent page would show encoded.
        return "Redirect URIs can't percent-encode the host"
    if scheme == "http" and not (parts.hostname and is_loopback(parts.hostname)):
        return "Plain http redirect URIs must be loopback"
    if scheme in ("http", "https") and not parts.hostname:
        return "Web redirect URIs need a host"
    if scheme not in ("http", "https") and "." not in scheme and not parts.path:
        return "Private-use redirect URIs need a path"
    return None


def redirect_matches(registered, presented):
    """Exact match, except that a loopback redirect may use any port (RFC 8252)."""
    if registered == presented:
        return True
    a, b = urlsplit(registered), urlsplit(presented)
    return (
        a.scheme == b.scheme == "http"
        and a.hostname is not None
        and is_loopback(a.hostname)
        and a.hostname == b.hostname
        and (a.path, a.query) == (b.path, b.query)
    )


def with_query(uri, values):
    parts = urlsplit(uri)
    query = parts.query + ("&" if parts.query else "") + urlencode(values)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def pkce_matches(challenge, verifier):
    if not isinstance(verifier, str) or not re.fullmatch(
        r"[A-Za-z0-9._~-]{43,128}", verifier
    ):
        return False
    computed = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return hmac.compare_digest(computed, challenge)


class Auth:
    def __init__(
        self,
        service,
        origin,
        mailer=None,
        *,
        trust_forwarded=False,
        domains=(),
        console_lifetime=CONSOLE_SESSION_DAYS * 86400,
        base_path="",
    ):
        self.service = service
        self.domains = frozenset(domains)
        self.console_lifetime = console_lifetime
        self.workspace = service.workspace
        self.origin = public_origin(origin)
        self.issuer = self.origin + base_path
        self.base_path = base_path
        self.resource = self.issuer + MCP_PATH
        self.mailer = mailer
        self.trust_forwarded = trust_forwarded
        self.limits = RateLimiter()

    @classmethod
    def from_env(cls, service, host, port, environ=os.environ, *, base_path=""):
        default = (
            f"http://{'localhost' if host in ('127.0.0.1', '::1') else host}:{port}"
        )
        url = environ.get("ORCHEO_PUBLIC_URL", default)
        try:
            public_origin(url)
        except ValueError as exc:
            raise invalid_setting("ORCHEO_PUBLIC_URL", str(exc)) from None
        return cls(
            service,
            url,
            mailer_from_env(environ),
            trust_forwarded=environ.get("ORCHEO_TRUST_PROXY") == "1",
            domains=email_domains(environ.get("ORCHEO_EMAIL_DOMAINS")),
            console_lifetime=console_session_seconds(
                environ.get("ORCHEO_CONSOLE_SESSION_DAYS")
            ),
            base_path=base_path,
        )

    def domain_allowed(self, email):
        return not self.domains or email.rpartition("@")[2] in self.domains

    # Database

    @contextmanager
    def db(self):
        """A short read-committed transaction outside the history fence."""
        conn = self.service.storage.connect()
        try:
            conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            with conn:
                yield conn
        finally:
            conn.close()

    def epoch(self, conn):
        row = conn.execute(
            "SELECT head->>'epoch' AS epoch FROM workspaces WHERE workspace_id=%s",
            (self.workspace,),
        ).fetchone()
        if not row:
            raise conflict("WORKSPACE_NOT_INITIALIZED")
        return row["epoch"]

    def client_ip(self, address, forwarded_for):
        """The address to count a request against, given the peer's address
        and the values of its X-Forwarded-For header lines, in order."""
        # Only a proxy on this host may name the client; a forwarded address
        # from anywhere else is ignored.
        if self.trust_forwarded and is_loopback(address):
            forwarded = [
                part.strip()
                for line in forwarded_for
                for part in line.split(",")
                if part.strip()
            ]
            if forwarded:
                # The trusted proxy appends the address it saw.
                return forwarded[-1]
        return address

    # Failed bearer-token checks per client address.
    DENIALS = (60, 300)

    def check_denials(self, ip):
        retry = self.limits.blocked(("denied-ip", ip), *self.DENIALS)
        if retry is not None:
            raise Diagnostic(
                "RATE_LIMITED", exit_code=3, retryAfter=RateLimited(retry).retry_after
            )

    def note_denial(self, ip):
        self.limits.record(("denied-ip", ip), self.DENIALS[1])

    def limit(self, key, limit, window):
        try:
            self.limits.check(key, limit, window)
        except RateLimited as exc:
            raise Diagnostic(
                "RATE_LIMITED", exit_code=3, retryAfter=exc.retry_after
            ) from None

    # Sessions

    def start_session(
        self,
        conn,
        actor,
        *,
        email=None,
        grant_hash=None,
        client_id=None,
        scopes=None,
        lifetime=None,
    ):
        """Start a session for a person signed in by email, or one bound to
        the grant token that approved an OAuth client."""
        if lifetime is None:
            lifetime = self.console_lifetime
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        session = secrets.token_hex(16)
        conn.execute(
            """
            INSERT INTO auth_sessions(workspace_id, id, actor, epoch, email, token_hash,
                client_id, scopes, access_hash, access_expires, refresh_hash, expires)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,
                clock_timestamp() + make_interval(secs => %s), %s,
                clock_timestamp() + make_interval(secs => %s))
            """,
            (
                self.workspace,
                session,
                actor,
                self.epoch(conn),
                email,
                grant_hash,
                client_id,
                None if scopes is None else Jsonb(scopes),
                token_hash(access),
                ACCESS_SECONDS,
                token_hash(refresh),
                lifetime,
            ),
        )
        return session, access, refresh

    def rotate(self, conn, refresh, client_id=None, scopes=None, next_tokens=None):
        """Exchange a refresh token for a new pair. Replaying an old refresh
        token ends the session, since only a copy could present it.

        `scopes` narrows the new access token only: the new refresh token
        keeps the session's scope (RFC 6749 section 6).
        """
        hashed = token_hash(refresh)
        access, new_refresh = next_tokens or (
            secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        )
        narrowed = None if scopes is None else Jsonb(scopes)
        domains = sorted(self.domains) or None
        row = conn.execute(
            """
            UPDATE auth_sessions SET access_hash=%s, refresh_hash=%s,
                access_scopes=%s,
                access_expires=LEAST(expires, clock_timestamp() + make_interval(secs => %s))
            WHERE workspace_id=%s AND refresh_hash=%s AND revoked IS NULL
              AND expires > clock_timestamp()
              AND client_id IS NOT DISTINCT FROM %s
              AND (%s::jsonb IS NULL OR scopes @> %s::jsonb)
              AND (email IS NULL OR %s::text[] IS NULL
                OR split_part(email, '@', 2) = ANY(%s::text[]))
              AND EXISTS (SELECT 1 FROM grants g WHERE g.workspace_id=auth_sessions.workspace_id
                AND g.actor=auth_sessions.actor
                AND (g.email=auth_sessions.email OR g.token_hash=auth_sessions.token_hash))
              AND epoch=(SELECT head->>'epoch' FROM workspaces WHERE workspace_id=%s)
            RETURNING id, COALESCE(access_scopes, scopes) AS scopes,
                GREATEST(0, CEIL(EXTRACT(EPOCH FROM access_expires - clock_timestamp())))::int
                    AS access_seconds
            """,
            (
                token_hash(access),
                token_hash(new_refresh),
                narrowed,
                ACCESS_SECONDS,
                self.workspace,
                hashed,
                client_id,
                narrowed,
                narrowed,
                domains,
                domains,
                self.workspace,
            ),
        ).fetchone()
        if row is None:
            # A console can lose the response after rotation. It persists its
            # proposed pair before sending, so an identical retry can recover
            # only while that pair is still current. A replay without both
            # new secrets continues to revoke the session.
            if next_tokens is not None and client_id is None:
                recovered = conn.execute(
                    """
                    SELECT s.id, COALESCE(s.access_scopes, s.scopes) AS scopes,
                        GREATEST(0, CEIL(EXTRACT(EPOCH FROM
                            s.access_expires - clock_timestamp())))::int AS access_seconds
                    FROM auth_used_refresh_tokens u
                    JOIN auth_sessions s ON s.workspace_id=u.workspace_id AND s.id=u.session_id
                    JOIN workspaces w ON w.workspace_id=s.workspace_id
                    WHERE u.workspace_id=%s AND u.refresh_hash=%s
                      AND s.client_id IS NULL AND s.revoked IS NULL
                      AND s.expires > clock_timestamp()
                      AND s.epoch=w.head->>'epoch'
                      AND s.access_hash=%s AND s.refresh_hash=%s
                      AND EXISTS (SELECT 1 FROM grants g WHERE g.workspace_id=s.workspace_id
                        AND g.actor=s.actor AND (g.email=s.email OR g.token_hash=s.token_hash))
                      AND (s.email IS NULL OR %s::text[] IS NULL
                        OR split_part(s.email, '@', 2) = ANY(%s::text[]))
                    """,
                    (
                        self.workspace,
                        hashed,
                        token_hash(access),
                        token_hash(new_refresh),
                        domains,
                        domains,
                    ),
                ).fetchone()
                if recovered:
                    return recovered, access, new_refresh
            conn.execute(
                "UPDATE auth_sessions SET revoked=clock_timestamp() "
                "WHERE workspace_id=%s AND revoked IS NULL AND client_id IS NOT DISTINCT FROM %s AND id="
                "(SELECT session_id FROM auth_used_refresh_tokens "
                "WHERE workspace_id=%s AND refresh_hash=%s)",
                (self.workspace, client_id, self.workspace, hashed),
            )
            return None
        conn.execute(
            "INSERT INTO auth_used_refresh_tokens VALUES (%s,%s,%s)",
            (self.workspace, hashed, row["id"]),
        )
        return row, access, new_refresh

    def end_session(self, conn, token, client_id=None):
        hashed = token_hash(token)
        return conn.execute(
            """
            UPDATE auth_sessions SET revoked=clock_timestamp()
            WHERE workspace_id=%s AND (access_hash=%s OR refresh_hash=%s)
              AND revoked IS NULL AND client_id IS NOT DISTINCT FROM %s
            """,
            (self.workspace, hashed, hashed, client_id),
        )

    def prune(self, conn):
        conn.execute(
            """
            DELETE FROM auth_challenges WHERE workspace_id=%s
                AND expires < clock_timestamp() - interval '1 day';
            """,
            (self.workspace,),
        )
        conn.execute(
            "DELETE FROM oauth_requests WHERE workspace_id=%s "
            "AND expires < clock_timestamp() - interval '1 day'",
            (self.workspace,),
        )
        conn.execute(
            "DELETE FROM auth_sessions WHERE workspace_id=%s "
            "AND (expires < clock_timestamp() - interval '1 day' "
            "OR revoked < clock_timestamp() - interval '1 day')",
            (self.workspace,),
        )

    # Console sign-in (API envelope)

    def options(self):
        return {"email": self.mailer is not None}

    def email_sign_in(self):
        """Whether codes can be emailed, and to which domains; all when none
        is listed."""
        return {**self.options(), "domains": sorted(self.domains)}

    def start_email(self, body, ip):
        if self.mailer is None:
            raise conflict("EMAIL_SIGN_IN_DISABLED")
        email = normalize_email(body.get("email"))
        self.limit(("start-ip", ip), 20, 900)
        self.limit(("start-email", email), 5, 900)
        challenge = secrets.token_hex(16)
        code = f"{secrets.randbelow(1_000_000):06d}"
        with self.db() as conn:
            self.prune(conn)
            grant = self.domain_allowed(email) and conn.execute(
                "SELECT actor FROM grants WHERE workspace_id=%s AND email=%s",
                (self.workspace, email),
            ).fetchone()
            # A challenge is stored either way, so that a wrong code gets the
            # same answer whether or not the address has a grant. For one
            # without, no address is kept and no code can match.
            conn.execute(
                """
                INSERT INTO auth_challenges(workspace_id, id, email, code_hash, expires)
                VALUES (%s,%s,%s,%s, clock_timestamp() + make_interval(secs => %s))
                """,
                (
                    self.workspace,
                    challenge,
                    email if grant else "",
                    challenge_hash(challenge, code if grant else secrets.token_hex(16)),
                    CODE_SECONDS,
                ),
            )
        if grant:
            # Sent in the background so that the reply takes as long whether
            # or not the address has a grant.
            threading.Thread(
                target=self.send_code, args=(email, code), daemon=True
            ).start()
        # The same answer whether or not the address has a grant.
        return {"challenge": challenge, "expiresIn": CODE_SECONDS}

    def send_code(self, email, code):
        try:
            self.mailer.send(
                email,
                f"Your Orcheo sign-in code: {code}",
                f"Your code to sign in to the Orcheo workspace {self.workspace} "
                f"at {self.origin} is:\n\n    {code}\n\nIt expires in "
                f"{CODE_SECONDS // 60} minutes and works once. If you didn't try "
                "to sign in, you can ignore this email.\n",
            )
        except Exception as exc:
            print(
                f"[orcheo] could not send a sign-in code: {type(exc).__name__}",
                file=sys.stderr,
                flush=True,
            )

    def verify_email(self, body, ip):
        challenge, code = body.get("challenge"), body.get("code")
        self.limit(("verify-ip", ip), 30, 900)
        if not (
            isinstance(challenge, str)
            and re.fullmatch(r"[0-9a-f]{32}", challenge)
            and isinstance(code, str)
            and re.fullmatch(r"[0-9]{6}", code.strip())
        ):
            raise conflict("INVALID_CODE")
        with self.db() as conn:
            row = conn.execute(
                """
                SELECT email, code_hash, attempts, consumed, expires > clock_timestamp() AS live
                FROM auth_challenges WHERE workspace_id=%s AND id=%s FOR UPDATE
                """,
                (self.workspace, challenge),
            ).fetchone()
            if (
                not row
                or row["consumed"]
                or not row["live"]
                or row["attempts"] >= CODE_ATTEMPTS
            ):
                raise conflict("INVALID_CODE")
            if not hmac.compare_digest(
                row["code_hash"], challenge_hash(challenge, code.strip())
            ):
                conn.execute(
                    "UPDATE auth_challenges SET attempts=attempts+1 WHERE workspace_id=%s AND id=%s",
                    (self.workspace, challenge),
                )
                conn.commit()
                raise conflict(
                    "INVALID_CODE", attemptsLeft=CODE_ATTEMPTS - row["attempts"] - 1
                )
            conn.execute(
                "UPDATE auth_challenges SET consumed=clock_timestamp() WHERE workspace_id=%s AND id=%s",
                (self.workspace, challenge),
            )
            # The grant is read again, since its email may have changed.
            grant = conn.execute(
                "SELECT actor FROM grants WHERE workspace_id=%s AND email=%s",
                (self.workspace, row["email"]),
            ).fetchone()
            if not grant or not self.domain_allowed(row["email"]):
                raise conflict("INVALID_CODE")
            _, access, refresh = self.start_session(
                conn, grant["actor"], email=row["email"]
            )
        return self.tokens(access, refresh)

    @staticmethod
    def tokens(access, refresh, expires_in=ACCESS_SECONDS):
        return {
            "accessToken": access,
            "refreshToken": refresh,
            "expiresIn": expires_in,
        }

    def refresh(self, body, ip):
        self.limit(("refresh-ip", ip), 120, 60)
        token = body.get("refreshToken")
        if not isinstance(token, str) or not token:
            raise conflict("ACCESS_DENIED")
        next_tokens = None
        if "nextAccessToken" in body or "nextRefreshToken" in body:
            pair = (body.get("nextAccessToken"), body.get("nextRefreshToken"))
            if (
                not all(
                    isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", t)
                    for t in pair
                )
                or pair[0] == pair[1]
                or token in pair
            ):
                raise conflict("ACCESS_DENIED")
            next_tokens = pair
        with self.db() as conn:
            rotated = self.rotate(conn, token, next_tokens=next_tokens)
        if rotated is None:
            raise conflict("ACCESS_DENIED")
        row, access, refresh = rotated
        return self.tokens(access, refresh, min(ACCESS_SECONDS, row["access_seconds"]))

    def logout(self, token):
        if not token:
            raise conflict("ACCESS_DENIED")
        with self.db() as conn:
            if not self.end_session(conn, token).rowcount:
                raise conflict("ACCESS_DENIED")
        return {"signedOut": True}

    # Consent (API envelope, first-party callers only)

    def consenter(self, token):
        """A person signed in to the console: a grant token or an email
        session, never a token issued to an OAuth client."""
        if not token or isinstance(token, MCPToken):
            raise conflict("ACCESS_DENIED")
        with self.db() as conn:
            grant = self.service.caller(conn, token)
            row = conn.execute(
                "SELECT email FROM auth_sessions WHERE workspace_id=%s AND access_hash=%s",
                (self.workspace, token_hash(token)),
            ).fetchone()
        return grant, (row["email"] if row else None)

    def pending_request(self, conn, request_id, lock=False):
        if not isinstance(request_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{16,64}", request_id
        ):
            raise conflict("OAUTH_REQUEST_NOT_FOUND")
        row = conn.execute(
            """
            SELECT r.record, r.client_id, c.record AS client
            FROM oauth_requests r JOIN oauth_clients c
                ON c.workspace_id=r.workspace_id AND c.id=r.client_id
            WHERE r.workspace_id=%s AND r.id=%s AND r.decided IS NULL
              AND r.expires > clock_timestamp()
            """
            + (" FOR UPDATE OF r" if lock else ""),
            (self.workspace, request_id),
        ).fetchone()
        if not row:
            raise conflict("OAUTH_REQUEST_NOT_FOUND")
        return row

    def describe_request(self, token, request_id):
        grant, _ = self.consenter(token)
        with self.db() as conn:
            row = self.pending_request(conn, request_id)
        record, client = row["record"], row["client"]
        redirect = urlsplit(record["redirectUri"])
        return {
            "client": {
                "id": row["client_id"],
                "name": client.get("client_name"),
                "uri": client.get("client_uri"),
                "registered": client["client_id_issued_at"],
            },
            "redirect": {
                "scheme": redirect.scheme,
                "host": redirect.hostname,
                "uri": record["redirectUri"],
            },
            "requested": record["scopes"],
            "grantable": [s for s in record["scopes"] if s in grant["permissions"]],
            "actor": grant["actor"],
            "resource": self.resource,
        }

    def decide(self, token, request_id, body):
        grant, email = self.consenter(token)
        approve = body.get("approve")
        if not isinstance(approve, bool):
            raise Diagnostic("INVALID_REQUEST")
        with self.db() as conn:
            row = self.pending_request(conn, request_id, lock=True)
            record = row["record"]
            if not approve:
                conn.execute(
                    "UPDATE oauth_requests SET decided=clock_timestamp() WHERE workspace_id=%s AND id=%s",
                    (self.workspace, request_id),
                )
                return {
                    "redirect": with_query(
                        record["redirectUri"],
                        {"error": "access_denied", **self.state(record)},
                    )
                }
            scopes = body.get("scopes", record["scopes"])
            if (
                not isinstance(scopes, list)
                or not scopes
                or not set(scopes) <= set(record["scopes"])
                or not set(scopes) <= set(grant["permissions"])
            ):
                raise conflict("SCOPE_NOT_GRANTABLE")
            code = secrets.token_urlsafe(32)
            consent = {
                "actor": grant["actor"],
                "email": email,
                "grantToken": None if email else token_hash(token),
                "scopes": [s for s in SCOPES if s in scopes],
            }
            conn.execute(
                """
                UPDATE oauth_requests SET decided=clock_timestamp(), code_hash=%s,
                    record=record || %s,
                    expires=clock_timestamp() + make_interval(secs => %s)
                WHERE workspace_id=%s AND id=%s
                """,
                (
                    token_hash(code),
                    Jsonb({"consent": consent}),
                    GRANT_CODE_SECONDS,
                    self.workspace,
                    request_id,
                ),
            )
        return {
            "redirect": with_query(
                record["redirectUri"],
                {"code": code, **self.state(record), "iss": self.issuer},
            )
        }

    @staticmethod
    def state(record):
        return {"state": record["state"]} if record.get("state") is not None else {}

    # Connected agents (API envelope, first-party callers only)

    def agents(self, token):
        """Agents connected with OAuth: the caller's own, or every actor's
        for an administrator."""
        grant, _ = self.consenter(token)
        admin = "administer" in grant["permissions"]
        with self.db() as conn:
            rows = conn.execute(
                """
                SELECT s.id, s.actor, s.scopes, s.created, s.expires, c.record AS client
                FROM auth_sessions s
                JOIN oauth_clients c ON c.workspace_id=s.workspace_id AND c.id=s.client_id
                JOIN workspaces w ON w.workspace_id=s.workspace_id
                WHERE s.workspace_id=%s AND s.revoked IS NULL
                  AND s.expires > clock_timestamp() AND s.epoch = w.head->>'epoch'
                  AND (%s OR s.actor=%s)
                ORDER BY s.created DESC LIMIT 200
                """,
                (self.workspace, admin, grant["actor"]),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "actor": row["actor"],
                "client": {
                    "id": row["client"]["client_id"],
                    "name": row["client"].get("client_name"),
                },
                "scopes": row["scopes"],
                "connected": row["created"].isoformat(),
                "expires": row["expires"].isoformat(),
            }
            for row in rows
        ]

    def disconnect(self, token, session_id):
        grant, _ = self.consenter(token)
        admin = "administer" in grant["permissions"]
        with self.db() as conn:
            ended = conn.execute(
                """
                UPDATE auth_sessions SET revoked=clock_timestamp()
                WHERE workspace_id=%s AND id=%s AND client_id IS NOT NULL
                  AND revoked IS NULL AND (%s OR actor=%s)
                """,
                (self.workspace, session_id, admin, grant["actor"]),
            ).rowcount
        if not ended:
            raise conflict("AGENT_NOT_FOUND")
        return {"disconnected": session_id}

    # OAuth endpoints (RFC formats)

    def protected_resource(self):
        return {
            "resource": self.resource,
            "authorization_servers": [self.issuer],
            "scopes_supported": list(SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": f"Orcheo workspace {self.workspace}",
        }

    def authorization_server(self):
        return {
            "issuer": self.issuer,
            "authorization_endpoint": self.issuer + "/oauth/authorize",
            "token_endpoint": self.issuer + "/oauth/token",
            "registration_endpoint": self.issuer + "/oauth/register",
            "revocation_endpoint": self.issuer + "/oauth/revoke",
            "scopes_supported": list(SCOPES),
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(AUTH_METHODS),
            "revocation_endpoint_auth_methods_supported": list(AUTH_METHODS),
            "authorization_response_iss_parameter_supported": True,
        }

    def challenge_header(self, error=None):
        value = (f'Bearer resource_metadata="{self.origin}/.well-known/'
                 f'oauth-protected-resource{self.base_path}{MCP_PATH}"')
        if error:
            value += f', error="{error}"'
        return value

    def register(self, metadata, ip):
        try:
            self.limit(("register-ip", ip), 10, 3600)
        except Diagnostic:
            raise OAuthError("slow_down", "Too many registrations", 429) from None
        if not isinstance(metadata, dict):
            raise OAuthError("invalid_client_metadata")
        uris = metadata.get("redirect_uris")
        if not isinstance(uris, list) or not 1 <= len(uris) <= 10:
            raise OAuthError("invalid_redirect_uri", "Give one to ten redirect URIs")
        for uri in uris:
            problem = redirect_uri_problem(uri)
            if problem:
                raise OAuthError("invalid_redirect_uri", problem)
        method = metadata.get("token_endpoint_auth_method", "client_secret_basic")
        if method not in AUTH_METHODS:
            raise OAuthError(
                "invalid_client_metadata",
                "Unsupported token endpoint authentication method",
            )
        grants = metadata.get("grant_types", ["authorization_code"])
        responses = metadata.get("response_types", ["code"])
        if (
            not isinstance(grants, list)
            or "authorization_code" not in grants
            or not set(grants) <= {"authorization_code", "refresh_token"}
            or not isinstance(responses, list)
            or set(responses) != {"code"}
        ):
            raise OAuthError(
                "invalid_client_metadata",
                "Only the authorization code flow is supported",
            )
        scopes = scope_list(metadata.get("scope"))
        text = {}
        for key, limit in (
            ("client_name", 200),
            ("client_uri", 2000),
            ("software_id", 200),
            ("software_version", 100),
        ):
            value = metadata.get(key)
            if value is not None:
                if not isinstance(value, str) or len(value) > limit:
                    raise OAuthError("invalid_client_metadata", f"Invalid {key}")
                text[key] = value
        client_id = "oc_" + secrets.token_urlsafe(18)
        secret = None if method == "none" else secrets.token_urlsafe(32)
        record = {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "redirect_uris": uris,
            "grant_types": [
                g for g in ("authorization_code", "refresh_token") if g in grants
            ],
            "response_types": ["code"],
            "token_endpoint_auth_method": method,
            "scope": " ".join(scopes),
            **text,
        }
        with self.db() as conn:
            self.epoch(conn)
            # A registration is unauthenticated, so drop clients nobody used.
            conn.execute(
                """
                DELETE FROM oauth_clients c WHERE workspace_id=%s
                    AND created < clock_timestamp() - make_interval(secs => %s)
                    AND NOT EXISTS (SELECT 1 FROM oauth_requests r
                        WHERE r.workspace_id=c.workspace_id AND r.client_id=c.id)
                    AND NOT EXISTS (SELECT 1 FROM auth_sessions s
                        WHERE s.workspace_id=c.workspace_id AND s.client_id=c.id)
                """,
                (self.workspace, UNUSED_CLIENT_SECONDS),
            )
            conn.execute(
                "INSERT INTO oauth_clients(workspace_id, id, record, secret_hash) VALUES (%s,%s,%s,%s)",
                (
                    self.workspace,
                    client_id,
                    Jsonb(record),
                    secret and token_hash(secret),
                ),
            )
        if secret:
            return {**record, "client_secret": secret, "client_secret_expires_at": 0}
        return record

    def client(self, conn, client_id):
        if not isinstance(client_id, str) or not re.fullmatch(
            r"oc_[A-Za-z0-9_-]{24}", client_id
        ):
            return None
        row = conn.execute(
            "SELECT record, secret_hash FROM oauth_clients WHERE workspace_id=%s AND id=%s",
            (self.workspace, client_id),
        ).fetchone()
        return row

    def authorize(self, query, ip):
        """Validate an authorization request and send the browser to consent.

        Returns (redirect URL, None) or (None, OAuthError) when the error
        can't be sent to the client's redirect URI.
        """
        try:
            self.limit(("authorize-ip", ip), *AUTHORIZATIONS)
        except Diagnostic:
            return None, OAuthError(
                "slow_down", "Too many authorization requests", 429
            )
        try:
            params = {
                k: v[0]
                for k, v in parse_qs(query, keep_blank_values=True).items()
                if len(v) == 1
            }
        except ValueError:
            return None, OAuthError("invalid_request")
        with self.db() as conn:
            self.epoch(conn)
            row = self.client(conn, params.get("client_id"))
            if not row:
                return None, OAuthError("invalid_client", "Unknown client")
            record = row["record"]
            redirect = params.get("redirect_uri")
            if redirect is None and len(record["redirect_uris"]) == 1:
                redirect = record["redirect_uris"][0]
            # The presented URI, not only the registered ones, ends up shown
            # on the consent page and used for the final redirect, so it
            # must pass the same checks even when it only loopback-matches
            # a registered one.
            if redirect is not None and redirect_uri_problem(redirect):
                return None, OAuthError("invalid_request", "Invalid redirect URI")
            if not any(
                redirect_matches(r, redirect)
                for r in record["redirect_uris"]
                if redirect
            ):
                return None, OAuthError("invalid_request", "Unregistered redirect URI")

            def fail(error, description):
                values = {
                    "error": error,
                    "error_description": description,
                    "iss": self.issuer,
                }
                if params.get("state") is not None:
                    values["state"] = params["state"]
                return with_query(redirect, values), None

            if params.get("response_type") != "code":
                return fail("unsupported_response_type", "Use response_type=code")
            challenge = params.get("code_challenge")
            if (
                params.get("code_challenge_method") != "S256"
                or not challenge
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge)
            ):
                return fail("invalid_request", "PKCE with S256 is required")
            resource = params.get("resource")
            if resource is not None and resource.rstrip("/") != self.resource:
                return fail("invalid_target", f"The only resource is {self.resource}")
            try:
                scopes = scope_list(params.get("scope"), record["scope"].split())
            except OAuthError as exc:
                return fail(exc.error, exc.description)
            if not set(scopes) <= set(record["scope"].split()):
                return fail("invalid_scope", "The client didn't register these scopes")
            # Here rather than only at email sign-in, which a workspace may
            # not use.
            self.prune(conn)
            # The new request takes the place of the client's oldest
            # unanswered one once it has as many as it may.
            conn.execute(
                """
                DELETE FROM oauth_requests WHERE workspace_id=%s AND id IN (
                    SELECT id FROM oauth_requests
                    WHERE workspace_id=%s AND client_id=%s AND decided IS NULL
                    ORDER BY created DESC, id OFFSET %s
                )
                """,
                (
                    self.workspace,
                    self.workspace,
                    record["client_id"],
                    PENDING_REQUESTS - 1,
                ),
            )
            request_id = secrets.token_urlsafe(24)
            conn.execute(
                """
                INSERT INTO oauth_requests(workspace_id, id, client_id, record, expires)
                VALUES (%s,%s,%s,%s, clock_timestamp() + make_interval(secs => %s))
                """,
                (
                    self.workspace,
                    request_id,
                    record["client_id"],
                    Jsonb(
                        {
                            "redirectUri": redirect,
                            "state": params.get("state"),
                            "challenge": challenge,
                            "scopes": scopes,
                        }
                    ),
                    REQUEST_SECONDS,
                ),
            )
        return f"{self.issuer}{CONSENT_PATH}?{urlencode({'request': request_id})}", None

    def authenticate_client(self, conn, form, authorization):
        client_id, secret = form.get("client_id"), form.get("client_secret")
        method = "client_secret_post" if secret is not None else "none"
        if authorization.startswith("Basic "):
            try:
                pair = base64.b64decode(authorization[6:], validate=True).decode()
            except (ValueError, UnicodeDecodeError):
                raise OAuthError("invalid_client", status=401) from None
            if ":" not in pair:
                raise OAuthError("invalid_client", status=401)
            # RFC 6749 section 2.3.1 form-encodes both parts.
            basic_id, basic_secret = (unquote_plus(part) for part in pair.split(":", 1))
            if client_id is not None and client_id != basic_id:
                raise OAuthError("invalid_request", "Conflicting client IDs")
            client_id, secret, method = basic_id, basic_secret, "client_secret_basic"
        row = self.client(conn, client_id)
        if not row:
            raise OAuthError("invalid_client", status=401)
        registered = row["record"]["token_endpoint_auth_method"]
        if registered == "none":
            if method != "none":
                raise OAuthError("invalid_client", status=401)
        elif method == "none" or not hmac.compare_digest(
            row["secret_hash"] or "", token_hash(secret or "")
        ):
            raise OAuthError("invalid_client", status=401)
        return row["record"]

    def token(self, form, authorization, ip):
        try:
            self.limit(("token-ip", ip), 120, 60)
        except Diagnostic:
            raise OAuthError("slow_down", status=429) from None
        grant_type = form.get("grant_type")
        with self.db() as conn:
            client = self.authenticate_client(conn, form, authorization)
            if grant_type == "authorization_code":
                return self.exchange_code(conn, client, form)
            if grant_type == "refresh_token":
                if "refresh_token" not in client["grant_types"]:
                    raise OAuthError("unauthorized_client")
                scopes = scope_list(form["scope"]) if form.get("scope") else None
                rotated = self.rotate(
                    conn, form.get("refresh_token") or "", client["client_id"], scopes
                )
                if rotated is None:
                    # Keep a revocation caused by a replayed token.
                    conn.commit()
                    raise OAuthError("invalid_grant")
                row, access, refresh = rotated
                return self.token_body(access, refresh, row["scopes"])
        raise OAuthError("unsupported_grant_type")

    def exchange_code(self, conn, client, form):
        code = form.get("code")
        if not isinstance(code, str) or not code:
            raise OAuthError("invalid_grant")
        row = conn.execute(
            """
            SELECT id, client_id, record, consumed, session_id,
                expires > clock_timestamp() AS live
            FROM oauth_requests WHERE workspace_id=%s AND code_hash=%s FOR UPDATE
            """,
            (self.workspace, token_hash(code)),
        ).fetchone()
        if not row or row["client_id"] != client["client_id"]:
            raise OAuthError("invalid_grant")
        if row["consumed"]:
            # A code presented twice was copied: end what it started.
            conn.execute(
                "UPDATE auth_sessions SET revoked=clock_timestamp() WHERE workspace_id=%s AND id=%s",
                (self.workspace, row["session_id"]),
            )
            conn.commit()
            raise OAuthError("invalid_grant")
        record = row["record"]
        if (
            not row["live"]
            or form.get("redirect_uri", record["redirectUri"]) != record["redirectUri"]
            or not pkce_matches(record["challenge"], form.get("code_verifier"))
            or (
                form.get("resource") not in (None, "")
                and form["resource"].rstrip("/") != self.resource
            )
        ):
            raise OAuthError("invalid_grant")
        consent = record["consent"]
        refresh_allowed = "refresh_token" in client["grant_types"]
        session, access, refresh = self.start_session(
            conn,
            consent["actor"],
            email=consent["email"],
            grant_hash=consent["grantToken"],
            client_id=client["client_id"],
            scopes=consent["scopes"],
            lifetime=CLIENT_SESSION_SECONDS if refresh_allowed else ACCESS_SECONDS,
        )
        conn.execute(
            "UPDATE oauth_requests SET consumed=clock_timestamp(), session_id=%s WHERE workspace_id=%s AND id=%s",
            (session, self.workspace, row["id"]),
        )
        return self.token_body(
            access, refresh if refresh_allowed else None, consent["scopes"]
        )

    @staticmethod
    def token_body(access, refresh, scopes):
        body = {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": ACCESS_SECONDS,
            "scope": " ".join(scopes or []),
        }
        if refresh:
            body["refresh_token"] = refresh
        return body

    def revoke(self, form, authorization):
        with self.db() as conn:
            client = self.authenticate_client(conn, form, authorization)
            token = form.get("token")
            if isinstance(token, str) and token:
                self.end_session(conn, token, client["client_id"])
        return {}


def form_fields(data):
    """Parse an application/x-www-form-urlencoded body. Repeated fields are
    an error, as RFC 6749 requires."""
    try:
        values = parse_qs(
            data.decode(), keep_blank_values=True, strict_parsing=bool(data)
        )
    except (UnicodeDecodeError, ValueError):
        raise OAuthError("invalid_request") from None
    if any(len(v) != 1 for v in values.values()):
        raise OAuthError("invalid_request", "Repeated parameters")
    return {k: v[0] for k, v in values.items()}
