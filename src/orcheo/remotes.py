"""Remote connections: adding them, signing in, tool snapshots and tokens.

An administrator adds a remote server in the console or through MCP. Orcheo lists its tools
into an immutable snapshot, a generated package that recipes compile
against, and signs in with OAuth as the client or stores a static token.

Snapshots are workspace history: they sit in the fenced history beside the
connections they describe. Tokens and sign-ins in progress do not. Like
console sessions, they are written outside the fence, so refreshing a token
never advances the history head. They are encrypted with
ORCHEO_CREDENTIAL_KEY, a key kept apart from the payload key, and no
response, lock, log, event or run record contains one.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

import psycopg
from cryptography.fernet import Fernet, InvalidToken
from psycopg.types.json import Jsonb

from . import bundled
from . import github_pr
from . import mailbox_integration, stalwart
from .compiler import flat_steps
from .core import Diagnostic, canonical, conflict, digest, new_id, parse_json
from .remote import (
    DEFAULT_TIMEOUT,
    PACKAGE,
    HTTPSession,
    canonical_connection_url,
    check_provider_url,
    fetch,
    manifest,
    probe,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS stalwart_claims (
    workspace_id text REFERENCES workspaces, mailbox_id text, operation text, key text,
    fingerprint text NOT NULL, result text,
    PRIMARY KEY(workspace_id, mailbox_id, operation, key)
);
CREATE TABLE IF NOT EXISTS remote_snapshots (
    workspace_id text REFERENCES workspaces, connection_id text, version text,
    record jsonb NOT NULL, listed timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, connection_id, version)
);
CREATE TABLE IF NOT EXISTS remote_credentials (
    workspace_id text REFERENCES workspaces, connection_id text,
    sealed text NOT NULL, status text NOT NULL,
    updated timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, connection_id)
);
CREATE TABLE IF NOT EXISTS remote_sign_ins (
    workspace_id text REFERENCES workspaces, state_hash text,
    connection_id text NOT NULL, binding text NOT NULL, sealed text NOT NULL,
    expires timestamptz NOT NULL, consumed timestamptz,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, state_hash)
);
"""

SIGN_IN_SECONDS = 600
# Refresh an access token that expires within this many seconds before use.
REFRESH_MARGIN = 60
# The least a token needs left to be used when that early refresh can't happen.
# A write refused for an expired token would end with its outcome unknown.
USABLE_SECONDS = 10
# Background polling is bounded independently of provider lifetimes. Very short
# tokens stay on the on-demand path to avoid continuously rotating them.
BACKGROUND_MARGIN = 300
BACKGROUND_MIN_LIFETIME = 30
REFRESH_BATCH = 5
RETRY_BASE = 30
RETRY_MAX = 900
ALIAS = re.compile(r"[a-z][a-z0-9_-]{0,39}")
CALLBACK_PATH = "/connections/oauth/callback"
METADATA_PATH = "/oauth/client-metadata.json"
# GitHub offers no way for a client to register itself, so an operator
# registers a GitHub App and sets its client in the environment.
GITHUB_SERVER = "https://api.githubcopilot.com"
GITHUB_ISSUER = "https://github.com/login/oauth"


def configured_clients(environ):
    """The OAuth clients an operator registered by hand. Each is used only for
    the server and the authorization server it names."""
    client_id = environ.get("ORCHEO_GITHUB_CLIENT_ID")
    secret = environ.get("ORCHEO_GITHUB_CLIENT_SECRET")
    if not client_id and not secret:
        return ()
    if not (client_id and secret):
        raise ValueError(
            "Set both ORCHEO_GITHUB_CLIENT_ID and ORCHEO_GITHUB_CLIENT_SECRET"
        )
    return (
        {
            "server": GITHUB_SERVER,
            "issuer": GITHUB_ISSUER,
            "id": client_id,
            "secret": secret,
        },
    )
SAFE_ERROR = re.compile(r"[a-z_]{1,40}")
# What a `connections apply` entry for a remote connection holds, besides an
# optional disabledTools. It never holds a credential.
DECLARATION = {"id", "kind", "alias", "package", "url", "auth", "enabled"}


def is_remote(record):
    return isinstance(record, dict) and record.get("kind") == "remote"


def safe_remote(record):
    result = {
        key: record[key]
        for key in (
            "id",
            "kind",
            "package",
            "url",
            "auth",
            "policyVersion",
            "enabled",
            "disabledTools",
        )
    }
    # Show only options that pass the current provider policy. Older URLs may
    # contain credentials; keep those queries out of every view.
    parts = urlsplit(result["url"])
    try:
        result["url"] = canonical_connection_url(result["url"])
    except Diagnostic:
        result["url"] = parts._replace(
            netloc=parts.netloc.rsplit("@", 1)[-1], query="", fragment=""
        ).geturl()
    if "mailbox" in record:
        result["mailbox"] = record["mailbox"]
    if "directMailbox" in record:
        result["directMailbox"] = record["directMailbox"]
    if record.get("mailboxPending"):
        result["mailboxPending"] = True
    return result


def stalwart_display(record, workspace):
    """Project only a confirmed mailbox address, never its subject or credentials."""
    if "directMailbox" not in record:
        return None
    if not record.get("stalwartSubject"):
        return {"email": None, "pending": True}
    try:
        profile = stalwart.checked(record, workspace)
    except Diagnostic:
        # A retired or changed profile must not prevent listing other connections.
        return {"email": None, "pending": False}
    if not profile.get("address"):
        return {"email": None, "pending": True}
    return {"email": profile["address"], "pending": False}


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def hashed(value):
    return hashlib.sha256(value.encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def propose(name, host, taken):
    """A package name from the server's reported name or its host."""
    candidates = []
    if isinstance(name, str):
        candidates.append(name)
    labels = [
        label
        for label in (host or "").lower().split(".")
        if label not in ("mcp", "www", "api", "app", "com", "io", "dev", "ai", "net", "org")
    ]
    candidates.extend(labels[:1])
    for candidate in candidates:
        base = re.sub(r"[^a-z0-9_-]+", "-", candidate.lower()).strip("-_")
        base = re.sub(r"^[^a-z]+", "", base)[:36]
        if not base:
            continue
        for suffix in [""] + [f"-{n}" for n in range(2, 10)]:
            if base + suffix not in taken:
                return base + suffix
    return None


class StaticAuth:
    """A static token while a connection is being added."""

    def __init__(self, token):
        self.token = token

    def header(self):
        return "Bearer " + self.token

    def refresh(self):
        return False

    def required(self):
        pass


class Credentials:
    """A connection's stored sign-in, for one transport session.

    The access token is refreshed when it expires within a minute and once
    after a refused request. Refreshes are serialized for each connection
    across processes, because refresh tokens may rotate. A token with time
    left stays in use when it has no refresh token, or while the provider is
    unavailable.
    """

    def __init__(self, remotes, connection_id):
        self.remotes = remotes
        self.id = connection_id
        self.value = None
        # The token whose early refresh failed: don't ask again for it while
        # it is usable.
        self.put_off = None
        self.lock = threading.Lock()

    def header(self):
        return self.header_with_version()[0]

    def header_with_version(self):
        """Capture the version used by this request, even if another updates the cache."""
        with self.lock:
            current = self.remotes.load_credentials(self.id)
            if self.value is None or self.value["_credentialVersion"] != current["_credentialVersion"]:
                self.value = current
            if self.remotes.expiring(self.value) and not self.keep():
                self.refresh_early()
            return "Bearer " + self.value["access"], self.value["_credentialVersion"]

    def validate_header(self, authorization, version=...):
        """Check the exact prepared credential against the current sign-in."""
        current = self.remotes.load_credentials(self.id)
        if (authorization != "Bearer " + current["access"]
                or (version is not ... and version != current["_credentialVersion"])):
            raise Diagnostic("MCP_VERIFICATION_INVALIDATED")

    def keep(self):
        """Whether to go on using an expiring token without asking for
        another: it has time left, and none can be had or asking just
        failed."""
        return self.remotes.usable(self.value) and (
            not self.value.get("refresh") or self.put_off == self.value["_credentialVersion"]
        )

    def refresh_early(self):
        try:
            value = self.remotes.renew(self.id, self.value["_credentialVersion"])
        except Diagnostic as exc:
            # Checked after the attempt, which may have taken a while.
            if exc.data["code"] != "PROVIDER_UNAVAILABLE" or not self.remotes.usable(
                self.value
            ):
                raise
            self.put_off = self.value["_credentialVersion"]
            return
        if value is None:
            raise Diagnostic("SIGN_IN_REQUIRED")
        self.value = value

    def refresh(self, version=None):
        with self.lock:
            stale = version if version is not None else (self.value or {}).get("_credentialVersion")
            value = self.remotes.renew(self.id, stale)
            if value is None:
                return False
            self.value = value
            return True

    def required(self, version=None):
        with self.lock:
            stale = version if version is not None else (self.value or {}).get("_credentialVersion")
            self.remotes.mark_required(self.id, stale)


class Remotes:
    def __init__(self, service, key=None, public_url=None, clock=time.time, clients=()):
        self.clients = tuple(clients)
        self.service = service
        self.storage = service.storage
        self.workspace = service.workspace
        self.cipher = Fernet(key) if key else None
        self.public_url = public_url.rstrip("/") if public_url else None
        self.clock = clock

    # Storage outside the fence

    @contextmanager
    def db(self):
        """A short read-committed transaction outside the history fence."""
        conn = self.storage.connect()
        try:
            conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            with conn:
                yield conn
        finally:
            conn.close()

    def seal(self, value):
        if self.cipher is None:
            raise Diagnostic("CREDENTIAL_KEY_REQUIRED", exit_code=1)
        return self.cipher.encrypt(canonical(value)).decode()

    def unseal(self, text):
        if self.cipher is None:
            raise Diagnostic("CREDENTIAL_KEY_REQUIRED", exit_code=1)
        try:
            return parse_json(self.cipher.decrypt(text.encode()))
        except (InvalidToken, ValueError):
            raise Diagnostic("CREDENTIAL_KEY_MISMATCH", exit_code=1) from None

    def readable(self, text):
        """Inspect a stored credential without letting one bad key block a list.

        The doctor still checks every ciphertext and reports key failures.
        Replacement and token exchange must read the old grant strictly.
        """
        try:
            return self.unseal(text)
        except Diagnostic as exc:
            if exc.data["code"] in ("CREDENTIAL_KEY_REQUIRED", "CREDENTIAL_KEY_MISMATCH"):
                return None
            raise

    def write_credentials(self, conn, connection_id, sealed):
        conn.execute(
            """
            INSERT INTO remote_credentials(workspace_id,connection_id,sealed,status)
            VALUES (%s,%s,%s,'active')
            ON CONFLICT(workspace_id,connection_id) DO UPDATE
            SET sealed=excluded.sealed, status='active', updated=clock_timestamp()
            """,
            (self.workspace, connection_id, sealed),
        )

    def write_pending_grants(self, conn, connection_id, value):
        """Keep unconfirmed grants available for revocation, never for dispatch."""
        conn.execute(
            "INSERT INTO remote_credentials(workspace_id,connection_id,sealed,status) "
            "VALUES (%s,%s,%s,'sign_in_required') ON CONFLICT(workspace_id,connection_id) "
            "DO UPDATE SET sealed=excluded.sealed,status='sign_in_required',updated=clock_timestamp()",
            (self.workspace, connection_id, self.seal(value)),
        )

    def load_credentials(self, connection_id):
        with self.db() as conn:
            row = conn.execute(
                """SELECT sealed,status,n.record FROM remote_credentials c
                   JOIN connections n ON n.workspace_id=c.workspace_id AND n.id=c.connection_id
                   WHERE c.workspace_id=%s AND c.connection_id=%s""",
                (self.workspace, connection_id),
            ).fetchone()
        if not row or row["status"] != "active" or row["record"].get("removed"):
            raise Diagnostic("SIGN_IN_REQUIRED")
        value = self.unseal(row["sealed"])
        if value.get("_signInGeneration") != row["record"].get("signInGeneration"):
            raise Diagnostic("SIGN_IN_REQUIRED")
        if "directMailbox" in row["record"] and not stalwart.credential_matches(row["record"], value):
            raise Diagnostic("SIGN_IN_REQUIRED")
        return {**value, "_credentialVersion": self.credential_version(value)}

    @staticmethod
    def credential_version(value):
        """Identify the grant used by a request, excluding background retry state.

        The stored ciphertext still fences every update. A fresh credential ID
        on issuance distinguishes replacements even when all tokens are reused.
        """
        return digest({k: v for k, v in value.items()
                       if k not in ("_refreshRetry", "_discarded", "_credentialVersion")})

    @contextmanager
    def refresh_lock(self, connection_id):
        """A session lock serializes provider calls without a workspace transaction."""
        conn = self.storage.connect()
        try:
            conn.autocommit = True
            # A callback can hold this lock during a provider exchange and
            # best-effort revocation. Allow waiters longer than either request.
            conn.execute("SET statement_timeout = '90000'")
            conn.execute("SET lock_timeout = '90000'")
            conn.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                (f"orcheo-remote-refresh:{self.workspace}:{connection_id}",),
            )
            yield
        finally:
            conn.close()

    def mark_required(self, connection_id, stale):
        # A late 401 must not invalidate a newer sign-in or refresh.
        with self.refresh_lock(connection_id):
            with self.db() as conn:
                row = conn.execute(
                    "SELECT sealed,status FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s FOR UPDATE",
                    (self.workspace, connection_id),
                ).fetchone()
                if (row and row["status"] == "active"
                        and self.credential_version(self.unseal(row["sealed"])) == stale):
                    conn.execute(
                        "UPDATE remote_credentials SET status='sign_in_required', updated=clock_timestamp() WHERE workspace_id=%s AND connection_id=%s AND sealed=%s AND status='active'",
                        (self.workspace, connection_id, row["sealed"]),
                    )

    def statuses(self, conn):
        """Report active sign-ins only when they belong to the current generation."""
        result = {}
        for row in conn.execute(
            """SELECT c.connection_id,c.status,c.sealed,n.record FROM remote_credentials c
               JOIN connections n ON n.workspace_id=c.workspace_id AND n.id=c.connection_id
               WHERE c.workspace_id=%s""",
            (self.workspace,),
        ):
            status = row["status"]
            if status == "active":
                value = self.readable(row["sealed"])
                if (value is None or value.get("_signInGeneration")
                        != row["record"].get("signInGeneration")):
                    status = "sign_in_required"
            result[row["connection_id"]] = status
        return result

    def expiring(self, value):
        """Whether to refresh before use: within a minute of expiry, or within
        half the token's lifetime when a provider issues short-lived tokens,
        so they aren't refreshed before every request."""
        expires = value.get("expiresAt")
        lifetime = value.get("lifetime")
        margin = REFRESH_MARGIN
        if isinstance(lifetime, (int, float)) and lifetime > 0:
            margin = min(margin, lifetime / 2)
        return (
            value.get("kind") == "oauth"
            and isinstance(expires, (int, float))
            and expires - self.clock() < margin
        )

    def usable(self, value):
        """Whether the token has long enough left to send a request with."""
        expires = value.get("expiresAt")
        return (
            isinstance(expires, (int, float))
            and expires - self.clock() >= USABLE_SECONDS
        )

    def configured_client(self, url, issuer):
        """The client registered by hand for this server, if any. Both have to
        match, so that no other server can borrow it."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}".lower()
        for client in self.clients:
            if (client["server"], client["issuer"]) == (origin, issuer):
                return client
        return None

    def client_auth(self, client, form):
        """Add the client's authentication to a token request."""
        headers = {}
        form["client_id"] = client["id"]
        secret = client.get("secret")
        if client.get("kind") in ("stalwart", "stalwart-enrollment"):
            if client["kind"] == "stalwart":
                p = stalwart.profile(self.workspace, client["mailbox"])
            else:
                resolver = stalwart.default_profile if client.get("defaults") in (2, 3) else stalwart.enrollment_profile
                p = resolver(self.workspace, client["issuer"])
            if digest(p) != client["policy"] or p["clientId"] != client["id"]:
                stalwart.denied()
            secret = os.environ.get(p.get("clientSecretEnv", "")) if p.get("clientSecretEnv") else None
            if p.get("clientSecretEnv") and not secret:
                setting = ("ORCHEO_STALWART_MAILBOXES" if client["kind"] == "stalwart"
                           else "ORCHEO_STALWART_POLICIES")
                raise Diagnostic("SERVICE_CONFIGURATION_REQUIRED", exit_code=1, setting=setting)
        if client.get("kind") == "configured":
            # Its secret is never stored: read it from the settings.
            secret = next(
                (c["secret"] for c in self.clients if c["id"] == client["id"]), None
            )
            if secret is None:
                raise Diagnostic(
                    "SERVICE_CONFIGURATION_REQUIRED",
                    exit_code=1,
                    setting="ORCHEO_GITHUB_CLIENT_ID",
                )
        if secret and client.get("auth") == "client_secret_basic":
            pair = f"{client['id']}:{secret}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
        elif secret:
            form["client_secret"] = secret
        return headers

    def background_due(self, value):
        """Refresh in the latter half of a useful lifetime, at most five minutes early."""
        expires, lifetime = value.get("expiresAt"), value.get("lifetime")
        if (value.get("kind") != "oauth" or not value.get("refresh")
                or not isinstance(expires, (int, float))
                or not isinstance(lifetime, (int, float))
                or lifetime <= BACKGROUND_MIN_LIFETIME):
            return False
        retry = value.get("_refreshRetry", {})
        now = self.clock()
        return (now >= expires - min(BACKGROUND_MARGIN, lifetime / 2)
                and now >= retry.get("after", 0))

    def refresh_candidates(self):
        """Find due enabled sign-ins. Credentials remain on the host."""
        with self.db() as conn:
            rows = conn.execute(
                """SELECT c.connection_id,c.sealed,n.record FROM remote_credentials c
                   JOIN connections n ON n.workspace_id=c.workspace_id AND n.id=c.connection_id
                   WHERE c.workspace_id=%s AND c.status='active'
                   AND n.record->>'kind'='remote' AND n.record->>'enabled'='true'
                   AND COALESCE(n.record->>'removed','false') <> 'true'""",
                (self.workspace,),
            ).fetchall()
        due = []
        for row in rows:
            value = self.readable(row["sealed"])
            if (value is not None and value.get("_signInGeneration")
                    == row["record"].get("signInGeneration")
                    and self.background_due(value)):
                due.append((value["expiresAt"], row["connection_id"]))
        return [connection for _, connection in sorted(due)[:REFRESH_BATCH]]

    def refresh_background(self):
        """Process a bounded batch. Duplicate deliveries recheck eligibility under the lock."""
        for connection_id in self.refresh_candidates():
            self.renew(connection_id, None, background=True)

    def save_refresh(self, connection_id, sealed, *, value=None, required=False):
        """Compare and swap so a newer sign-in or deletion always wins."""
        with self.db() as conn:
            replacement = None if required else self.seal(value)
            if required:
                result = conn.execute(
                    """UPDATE remote_credentials SET status='sign_in_required', updated=clock_timestamp()
                       WHERE workspace_id=%s AND connection_id=%s AND sealed=%s AND status='active'""",
                    (self.workspace, connection_id, sealed),
                )
            else:
                result = conn.execute(
                    """UPDATE remote_credentials SET sealed=%s, updated=clock_timestamp()
                       WHERE workspace_id=%s AND connection_id=%s AND sealed=%s AND status='active'""",
                    (replacement, self.workspace, connection_id, sealed),
                )
            return (sealed if required else replacement) if result.rowcount == 1 else None

    def renew(self, connection_id, stale, *, background=False):
        """Serialize refreshes across processes. Network I/O holds no transaction.

        An encrypted compare-and-swap fences replacements and deletions. A
        disconnect disables the connection before waiting for this lock, then
        revokes the latest rotated credentials.
        """
        with self.refresh_lock(connection_id):
            with self.db() as conn:
                row = conn.execute(
                    """SELECT c.sealed,c.status,n.record FROM remote_credentials c
                       JOIN connections n ON n.workspace_id=c.workspace_id AND n.id=c.connection_id
                       WHERE c.workspace_id=%s AND c.connection_id=%s""",
                    (self.workspace, connection_id),
                ).fetchone()
            if (not row or row["status"] != "active" or not row["record"].get("enabled")
                    or row["record"].get("removed")):
                return None
            value = self.readable(row["sealed"]) if background else self.unseal(row["sealed"])
            if value is None:
                return None
            if value.get("_signInGeneration") != row["record"].get("signInGeneration"):
                return None
            if "directMailbox" in row["record"] and not stalwart.credential_matches(row["record"], value):
                return None
            if background and not self.background_due(value):
                return value
            version = self.credential_version(value)
            if not background and version != stale:
                # A refusal for an older request must never refresh or mark a
                # replacement sign-in, even when its access token is identical.
                if self.expiring(value) and not self.usable(value):
                    return None
                return {**value, "_credentialVersion": version}
            if value.get("kind") != "oauth" or not value.get("refresh"):
                if not background:
                    self.save_refresh(connection_id, row["sealed"], required=True)
                return None
            form = {
                "grant_type": "refresh_token",
                "refresh_token": value["refresh"],
                "resource": value["resource"],
            }
            if value.get("client", {}).get("kind") == "stalwart":
                form.pop("resource", None)
            try:
                headers = self.client_auth(value["client"], form)
                status, answer = fetch(
                    "POST", value["tokenEndpoint"], server=value["resource"],
                    form=form, headers=headers, timeout=10,
                )
                refused = (status in (400, 401) and isinstance(answer, dict)
                           and answer.get("error") in
                           ("invalid_grant", "invalid_client", "unauthorized_client"))
                if refused:
                    self.save_refresh(connection_id, row["sealed"], required=True)
                    return None
                tokens = self.tokens(status, answer)
                if (tokens is not None and value.get("client", {}).get("kind") == "stalwart"
                        and tokens.get("scope") and stalwart.SCOPE not in tokens["scope"].split()):
                    self.save_refresh(connection_id, row["sealed"], required=True)
                    return None
                if tokens is None:
                    raise Diagnostic("PROVIDER_UNAVAILABLE")
            except Diagnostic:
                if background:
                    previous = value.get("_refreshRetry", {}).get("attempt", 0)
                    attempt = min(previous + 1, 10)
                    delay = min(RETRY_MAX, RETRY_BASE * 2 ** (attempt - 1))
                    value["_refreshRetry"] = {"attempt": attempt, "after": self.clock() + delay}
                    self.save_refresh(connection_id, row["sealed"], value=value)
                    return None
                raise
            value.pop("_refreshRetry", None)
            value.update(
                _credentialId=new_id(),
                access=tokens["access"],
                refresh=tokens.get("refresh") or value["refresh"],
                expiresAt=tokens.get("expiresAt"),
                lifetime=tokens.get("lifetime"),
                scope=tokens.get("scope", value.get("scope")),
            )
            saved = self.save_refresh(connection_id, row["sealed"], value=value)
            if saved:
                return {**value, "_credentialVersion": self.credential_version(value)}
            # A sign-in replaced this credential, or it was deleted.
            try:
                return self.load_credentials(connection_id)
            except Diagnostic as exc:
                if exc.data["code"] == "SIGN_IN_REQUIRED":
                    return None
                raise

    def tokens(self, status, answer):
        if (
            status != 200
            or not isinstance(answer, dict)
            or not isinstance(answer.get("access_token"), str)
            or not answer["access_token"]
            or str(answer.get("token_type", "bearer")).lower() != "bearer"
        ):
            return None
        tokens = {"access": answer["access_token"]}
        if isinstance(answer.get("refresh_token"), str) and answer["refresh_token"]:
            tokens["refresh"] = answer["refresh_token"]
        lifetime = answer.get("expires_in")
        if isinstance(lifetime, (int, float)) and lifetime > 0:
            tokens["expiresAt"] = self.clock() + lifetime
            tokens["lifetime"] = lifetime
        if isinstance(answer.get("scope"), str):
            tokens["scope"] = answer["scope"]
        return tokens

    # Sessions

    def session(self, record, *, lifetime=120):
        if "directMailbox" in record:
            return stalwart.DirectSession(self, record, lifetime)
        auth = None if record["auth"] == "none" else Credentials(self, record["id"])
        return HTTPSession(
            record["url"],
            auth,
            timeout=record.get("timeout", DEFAULT_TIMEOUT),
            lifetime=lifetime,
        )

    def listing(self, record, alias, auth=None):
        """List the server's tools now. Returns a snapshot record."""
        session = (
            self.session(record) if "directMailbox" in record else
            HTTPSession(record["url"], auth, timeout=record.get("timeout", DEFAULT_TIMEOUT))
            if auth is not None or record["auth"] == "none"
            else self.session(record)
        )
        try:
            tools = session.list_tools()
            return self.snapshot(record, alias, tools, session)
        finally:
            session.close()

    @staticmethod
    def snapshot(record, alias, tools, session):
        mailbox_integration.check_session(record, session)
        generated = manifest(
            record["package"], alias, tools,
            github_triage=github_pr.oauth_connection(record),
        )
        return {
            "connection": record["id"],
            "package": record["package"],
            "version": generated["version"],
            "manifest": generated,
            "tools": [tools[name] for name in sorted(tools)],
            "protocol": session.version,
            "serverInfo": {
                key: session.server_info[key]
                for key in ("name", "title", "version")
                if isinstance(session.server_info.get(key), str)
            },
        }

    def save_snapshot(self, conn, snapshot):
        # A listing may have completed after removal started. Never restore
        # snapshots for a removed connection.
        self.remote(conn, snapshot["connection"])
        conn.execute(
            """
            INSERT INTO remote_snapshots(workspace_id,connection_id,version,record)
            VALUES (%s,%s,%s,%s)
            ON CONFLICT(workspace_id,connection_id,version)
            DO UPDATE SET listed=clock_timestamp()
            """,
            (self.workspace, snapshot["connection"], snapshot["version"], Jsonb(snapshot)),
        )

    def latest(self, conn, connection_id):
        row = conn.execute(
            "SELECT record, listed FROM remote_snapshots WHERE workspace_id=%s AND connection_id=%s ORDER BY listed DESC LIMIT 1",
            (self.workspace, connection_id),
        ).fetchone()
        if not row:
            return None
        return {**row["record"], "listed": row["listed"].isoformat()}

    def catalog(self, conn, catalog):
        """Add every snapshot to a catalog, recommending each connection's
        latest listing. A removed connection's listings stay resolvable,
        since old locks name them, but are never recommended. An earlier
        release let a connection take the package `browser`: its listing is
        recommended only while the connection also has that alias, since
        otherwise the alias is the bundled server's."""
        holders = {row["alias"]: row["connection_id"] for row in conn.execute(
            "SELECT alias,connection_id FROM aliases WHERE workspace_id=%s", (self.workspace,)
        )}
        for row in conn.execute(
            """
            SELECT s.connection_id, s.record->'manifest' AS manifest,
                c.record->'removed' AS removed
            FROM remote_snapshots s JOIN connections c
                ON c.workspace_id=s.workspace_id AND c.id=s.connection_id
            WHERE s.workspace_id=%s ORDER BY s.listed
            """,
            (self.workspace,),
        ):
            generated = row["manifest"]
            catalog.register(generated)
            catalog.remote_bindings[row["connection_id"]] = digest(generated)
            # A legacy remote may own a reserved alias even if its package
            # has another name. Its tools take the default alias until it is
            # renamed; do not advertise the shadowed built-in meanwhile.
            for name in bundled.SERVERS:
                if holders.get(name) == row["connection_id"] and not row["removed"]:
                    catalog.hidden_builtin_packages.add(name)
            if row["removed"] or (
                bundled.reserved(generated["package"])
                and holders.get(generated["package"]) != row["connection_id"]
            ):
                continue
            catalog.recommended[generated["package"]] = generated["version"]
        return catalog

    def observe(self, connection_ids):
        """List these connections now and keep any listing that differs
        from the latest snapshot. Lists outside every transaction."""
        with self.storage.transaction() as (conn, _, _):
            targets = []
            for connection_id in connection_ids:
                record = self.remote(conn, connection_id)
                latest = self.latest(conn, connection_id)
                targets.append(
                    (record, self.alias(conn, connection_id), latest and latest["version"])
                )
        changed = []
        for record, alias, version in targets:
            try:
                snapshot = self.listing(record, alias)
            except Diagnostic as exc:
                raise Diagnostic(
                    exc.data["code"], exit_code=exc.exit_code, connection=alias
                ) from None
            if snapshot["version"] != version:
                changed.append(snapshot)
        if changed:
            with self.storage.transaction(write=True) as (conn, _, _):
                for snapshot in changed:
                    self.save_snapshot(conn, snapshot)

    # Administration

    @staticmethod
    def person(token):
        from .service import MCPToken

        if isinstance(token, MCPToken):
            raise conflict("REMOTE_REQUIRES_CONSOLE")

    def binding(self, conn, token):
        """What a sign-in's `state` is bound to: the caller's console session,
        or the grant token they signed in with."""
        from .service import token_hash

        value = token_hash(token)
        if conn.execute(
            "SELECT 1 FROM api_keys WHERE workspace_id=%s AND token_hash=%s AND revoked IS NULL",
            (self.workspace, value),
        ).fetchone():
            return "grant:" + value
        row = conn.execute(
            "SELECT id FROM auth_sessions WHERE workspace_id=%s AND access_hash=%s",
            (self.workspace, value),
        ).fetchone()
        if not row:
            raise conflict("ACCESS_DENIED")
        return "session:" + row["id"]

    def alias(self, conn, connection_id):
        row = conn.execute(
            "SELECT alias FROM aliases WHERE workspace_id=%s AND connection_id=%s ORDER BY alias LIMIT 1",
            (self.workspace, connection_id),
        ).fetchone()
        return row["alias"] if row else None

    def remote(self, conn, connection_id):
        record = self.service.connection(conn, connection_id)
        if record.get("removed"):
            raise conflict("CONNECTION_REMOVED", connection=connection_id)
        if not is_remote(record):
            raise conflict("REMOTE_CONNECTION_REQUIRED")
        return record

    def taken_packages(self, conn):
        catalog = self.service.catalog(conn, remote=False)
        names = {package for package, _ in catalog.manifests}
        names |= {
            row["record"]["package"]
            for row in conn.execute(
                "SELECT record FROM connections WHERE workspace_id=%s", (self.workspace,)
            )
            if not row["record"].get("removed")
        }
        return names

    def view(self, conn, record, statuses=None):
        statuses = self.statuses(conn) if statuses is None else statuses
        latest = self.latest(conn, record["id"])
        sign_in = (
            "none"
            if record["auth"] == "none"
            else "active"
            if statuses.get(record["id"]) == "active"
            else "required"
        )
        # Older direct connections may have a stored grant without a verified
        # subject. They must sign in again before the grant can be used.
        if "directMailbox" in record and not record.get("stalwartSubject"):
            sign_in = "required"
        return {
            **safe_remote(record),
            **({"stalwartMailbox": stalwart_display(record, self.workspace)}
               if "directMailbox" in record else {}),
            "alias": self.alias(conn, record["id"]),
            "signIn": sign_in,
            "snapshot": latest
            and {
                "version": latest["version"],
                "listed": latest["listed"],
                "tools": len(latest["tools"]),
                "serverInfo": latest.get("serverInfo", {}),
                "protocol": latest.get("protocol"),
            },
        }

    def pinned(self, conn, connection_id):
        """Revisions with a step pinned to this connection."""
        found = set()
        for record in self.service.revisions(conn):
            for step in flat_steps(record["lock"]["plan"]).values():
                if step["pin"]["connectionId"] == connection_id:
                    found.add(
                        (
                            record["recipe"],
                            record["revision"],
                            self.service.head(conn, record["recipe"]) == record["revision"],
                        )
                    )
        return [
            {"recipe": recipe, "revision": revision, "head": head}
            for recipe, revision, head in sorted(found)
        ]

    def probe(self, token, url):
        """What adding this server needs: sign-in with OAuth, a static token,
        or nothing, and a proposed package name."""
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "administer")
            taken = self.taken_packages(conn)
        url = canonical_connection_url(url)
        if mailbox_integration.protected(url):
            offered = self.protected_resource(url, {}) is not None
            return {"url": url, "signIn": "oauth" if offered else "token",
                    "package": propose(None, urlsplit(url).hostname, taken)}
        kind, value = probe(url)
        host = urlsplit(url).hostname
        if kind == "oauth":
            mailbox_integration.check_challenge(value)
            offered = self.protected_resource(url, value) is not None
            return {
                "url": url,
                "signIn": "oauth" if offered else "token",
                "package": propose(None, host, taken),
            }
        try:
            mailbox_integration.check_session({}, value)
            name = value.server_info.get("name")
            tools = len(value.tools)
        finally:
            value.close()
        return {
            "url": url,
            "signIn": "none",
            "package": propose(name, host, taken),
            "tools": tools,
        }

    def check_names(self, conn, package, alias):
        if not isinstance(package, str) or not PACKAGE.fullmatch(package):
            raise Diagnostic("INVALID_PACKAGE_NAME")
        if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
            raise Diagnostic("INVALID_ALIAS")
        if package in self.taken_packages(conn):
            raise conflict("PACKAGE_NAME_IN_USE", package=package)
        if alias in self.service.aliases(conn):
            raise conflict("ALIAS_IN_USE", alias=alias)

    @staticmethod
    def check_token(static):
        if (
            not isinstance(static, str)
            or not 1 <= len(static) <= 4096
            or any(c.isspace() or ord(c) < 32 for c in static)
        ):
            raise Diagnostic("INVALID_TOKEN")

    def declared(self, conn, item, current, aliases):
        """The record that a `connections apply` entry declares, with no
        credential and no tool list until someone signs in on the console.
        None when the entry matches an existing remote connection, which
        apply never changes."""
        disabled = item.get("disabledTools", [])
        if (
            set(item) - {"disabledTools"} != DECLARATION
            or item["auth"] not in ("oauth", "token")
            or not isinstance(item["enabled"], bool)
            or not isinstance(item["package"], str)
            or not isinstance(disabled, list)
            or not all(
                isinstance(tool, str) and tool.startswith(item["package"] + ".")
                for tool in disabled
            )
        ):
            raise Diagnostic("INVALID_CONNECTION_CONFIG")
        url = canonical_connection_url(item["url"])
        if mailbox_integration.protected(item["url"]):
            mailbox_integration.denied()
        record = {
            "id": item["id"],
            "kind": "remote",
            "package": item["package"],
            "url": url,
            "auth": item["auth"],
            "enabled": item["enabled"],
            "disabledTools": sorted(set(disabled)),
            "timeout": DEFAULT_TIMEOUT,
        }
        old = current.get(item["id"])
        if old is None:
            self.check_names(conn, record["package"], item["alias"])
            return record
        if not is_remote(old):
            raise conflict("INVALID_NEW_CONNECTION_ID")
        if aliases.get(item["alias"]) != item["id"] or any(
            old[key] != record[key] for key in record if key != "timeout"
        ):
            raise conflict("REMOTE_CONNECTION_IN_CONSOLE", connection=item["id"])
        return None

    def audit_added(self, conn, actor, record, alias):
        self.storage.audit(
            conn,
            actor,
            "remote-connection-add",
            connection=record["id"],
            alias=alias,
            package=record["package"],
            host=urlsplit(record["url"]).hostname,
            auth=record["auth"],
        )

    def direct_profiles(self, token):
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "administer")
        return {"mailboxes": sorted(stalwart.profiles(self.workspace))}

    def add_stalwart_issuer(self, token, issuer):
        """Create an unbound connection. OAuth confirmation establishes its identity."""
        from .mailbox_binding import _origin

        self.person(token)
        issuer = _origin(issuer)
        policy = stalwart.discovery_policy(self.workspace, issuer)
        self.callback_url()
        if self.cipher is None:
            raise Diagnostic("CREDENTIAL_KEY_REQUIRED", exit_code=1)
        with self.storage.transaction(write=True) as (conn, state, _):
            actor = self.service.authorize(conn, token, "administer")
            taken = self.taken_packages(conn) | set(self.service.aliases(conn))
            name = propose("stalwart", None, taken)
            if name is None:
                raise conflict("PACKAGE_NAME_IN_USE", package="stalwart")
            self.check_names(conn, name, name)
            record = {
                "id": "conn_" + state["committed"]["epoch"] + "_" + new_id(),
                "kind": "remote", "package": name, "url": issuer,
                "auth": "oauth", "enabled": True, "disabledTools": [],
                "timeout": DEFAULT_TIMEOUT, "policyVersion": new_id(),
                "directMailbox": {"workspaceId": self.workspace, "mailboxId": "mbx_" + new_id(),
                                  "policy": policy,
                                  "enrollment": new_id()},
                "stalwartEnrollment": {"issuer": issuer, "defaults": 3},
            }
            conn.execute("INSERT INTO connections VALUES (%s,%s,%s)",
                         (self.workspace, record["id"], Jsonb(record)))
            conn.execute("INSERT INTO aliases VALUES (%s,%s,%s)",
                         (self.workspace, name, record["id"]))
            self.storage.audit(conn, actor, "stalwart-connection-add",
                               connection=record["id"], alias=name)
            return self.view(conn, record)

    def add(self, token, url, package, alias, static=None):
        if static is not None:
            self.person(token)
        url = canonical_connection_url(url)
        if static is not None:
            self.check_token(static)
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "administer")
            self.check_names(conn, package, alias)
        # Seal the token before anything is stored, so a missing credential
        # key leaves no connection behind.
        sealed = None if static is None else self.seal({
            "kind": "token", "access": static, "_credentialId": new_id(),
        })
        record = {
            "id": None,
            "kind": "remote",
            "package": package,
            "url": url,
            "enabled": True,
            "disabledTools": [],
            "timeout": DEFAULT_TIMEOUT,
        }
        protected_mail = mailbox_integration.protected(url)
        if protected_mail and static is not None:
            record["mailbox"] = mailbox_integration.enroll(
                url, "Bearer " + static, self.workspace
            )
        snapshot = None
        if static is not None:
            record["auth"] = "token"
            snapshot = self.listing(record, alias, StaticAuth(static))
        elif protected_mail:
            if self.protected_resource(url, {}) is None:
                mailbox_integration.denied()
            # Remember the protected origin even if the allowlist changes
            # while the browser is completing sign-in.
            record["auth"] = "oauth"
            record["mailboxPending"] = True
        else:
            kind, value = probe(url)
            if kind == "oauth":
                mailbox_integration.check_challenge(value)
                if self.protected_resource(url, value) is None:
                    raise Diagnostic("TOKEN_REQUIRED")
                record["auth"] = "oauth"
            else:
                record["auth"] = "none"
                try:
                    snapshot = self.snapshot(record, alias, value.tools, value)
                finally:
                    value.close()
        with self.storage.transaction(write=True) as (conn, state, _):
            actor = self.service.authorize(conn, token, "administer")
            self.check_names(conn, package, alias)
            record["id"] = "conn_" + state["committed"]["epoch"] + "_" + new_id()
            record["policyVersion"] = new_id()
            conn.execute(
                "INSERT INTO connections VALUES (%s,%s,%s)",
                (self.workspace, record["id"], Jsonb(record)),
            )
            conn.execute(
                "INSERT INTO aliases VALUES (%s,%s,%s)",
                (self.workspace, alias, record["id"]),
            )
            if snapshot is not None:
                snapshot["connection"] = record["id"]
                self.save_snapshot(conn, snapshot)
            if sealed is not None:
                # Stored with the connection, so neither exists without the other.
                self.write_credentials(conn, record["id"], sealed)
            self.audit_added(conn, actor, record, alias)
        with self.storage.transaction() as (conn, _, _):
            return self.view(conn, record)

    def tools(self, token, connection_id):
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "read")
            record = self.remote(conn, connection_id)
            latest = self.latest(conn, connection_id)
            used = {}
            for revision in self.pinned(conn, connection_id):
                lock = self.service.revision(conn, revision["recipe"], revision["revision"])["lock"]
                for step in flat_steps(lock["plan"]).values():
                    if step["pin"]["connectionId"] == connection_id:
                        used.setdefault(step["tool"], []).append(
                            {**revision, "fingerprint": step["pin"]["contractFingerprint"]}
                        )
            view = self.view(conn, record)
        tools = []
        listed = {tool["name"]: tool for tool in (latest or {}).get("tools", [])}
        for name, contract in (latest or {}).get("manifest", {}).get("tools", {}).items():
            tool = listed.get(name, {})
            qualified = f"{record['package']}.{name}"
            tools.append(
                {
                    "tool": qualified,
                    "title": tool.get("title"),
                    "summary": contract["summary"],
                    "effect": contract["effect"],
                    "fingerprint": contract["upstreamFingerprint"],
                    "disabled": github_pr.oauth_disabled(record, qualified),
                    "revisions": used.get(qualified, []),
                }
            )
        return {"connection": view, "tools": tools}

    # OAuth

    def protected_resource(self, url, challenge):
        """The server's protected resource metadata, or None."""
        candidates = []
        if challenge.get("resource_metadata"):
            candidates.append(challenge["resource_metadata"])
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        path = parts.path.rstrip("/")
        if path:
            candidates.append(base + "/.well-known/oauth-protected-resource" + path)
        candidates.append(base + "/.well-known/oauth-protected-resource")
        for candidate in candidates:
            try:
                status, value = fetch("GET", candidate, server=url)
            except Diagnostic:
                continue
            if (
                status == 200
                and isinstance(value, dict)
                and isinstance(value.get("authorization_servers"), list)
                and value["authorization_servers"]
                and all(isinstance(item, str) for item in value["authorization_servers"])
            ):
                return value
        return None

    def authorization_server(self, issuer, server):
        parts = urlsplit(issuer)
        base = f"{parts.scheme}://{parts.netloc}"
        path = parts.path.rstrip("/")
        candidates = (
            [
                base + "/.well-known/oauth-authorization-server" + path,
                base + "/.well-known/openid-configuration" + path,
                base + path + "/.well-known/openid-configuration",
            ]
            if path
            else [
                base + "/.well-known/oauth-authorization-server",
                base + "/.well-known/openid-configuration",
            ]
        )
        for candidate in candidates:
            try:
                status, value = fetch("GET", candidate, server=server)
            except Diagnostic:
                continue
            if (
                status == 200
                and isinstance(value, dict)
                and value.get("issuer") == issuer
                and isinstance(value.get("authorization_endpoint"), str)
                and isinstance(value.get("token_endpoint"), str)
            ):
                check_provider_url(value["authorization_endpoint"], server)
                check_provider_url(value["token_endpoint"], server)
                return value
        raise Diagnostic("AUTHORIZATION_SERVER_UNAVAILABLE")

    def callback_url(self):
        if not self.public_url:
            raise Diagnostic("PUBLIC_URL_REQUIRED", exit_code=1)
        return self.public_url + CALLBACK_PATH

    def metadata_url(self):
        if not self.public_url:
            raise Diagnostic("PUBLIC_URL_REQUIRED", exit_code=1)
        return self.public_url + METADATA_PATH

    def client_metadata(self):
        """The client ID metadata document served at METADATA_PATH."""
        return {
            "client_id": self.metadata_url(),
            "client_name": "Orcheo",
            "redirect_uris": [self.callback_url()],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    def register(self, metadata, previous, server):
        redirect = self.callback_url()
        parts = urlsplit(self.public_url)
        loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
        # A remote authorization server cannot fetch a loopback metadata URL.
        # Prefer dynamic registration when it is available for local deployments.
        if metadata.get("client_id_metadata_document_supported") is True and (
            (parts.scheme == "https" and not loopback)
            or (loopback and not isinstance(metadata.get("registration_endpoint"), str))
        ):
            return {"id": self.metadata_url(), "auth": "none", "kind": "metadata"}
        endpoint = metadata.get("registration_endpoint")
        if not isinstance(endpoint, str):
            raise Diagnostic("CLIENT_REGISTRATION_UNSUPPORTED")
        if (
            previous
            and previous.get("kind") == "registered"
            and previous.get("registration") == endpoint
            and previous.get("redirect") == redirect
        ):
            return previous
        status, value = fetch(
            "POST",
            endpoint,
            server=server,
            body={
                "client_name": "Orcheo",
                "redirect_uris": [redirect],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        if (
            status not in (200, 201)
            or not isinstance(value, dict)
            or not isinstance(value.get("client_id"), str)
        ):
            raise Diagnostic("CLIENT_REGISTRATION_FAILED")
        secret = value.get("client_secret") if isinstance(value.get("client_secret"), str) else None
        method = value.get("token_endpoint_auth_method")
        if method not in ("none", "client_secret_post", "client_secret_basic"):
            method = "client_secret_basic" if secret else "none"
        return {
            "id": value["client_id"],
            "secret": secret,
            "auth": method,
            "kind": "registered",
            "registration": endpoint,
            "redirect": redirect,
        }

    def existing(self, connection_id):
        with self.db() as conn:
            row = conn.execute(
                "SELECT sealed FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                (self.workspace, connection_id),
            ).fetchone()
        return self.unseal(row["sealed"]) if row else None

    def begin_sign_in(self, token, connection_id):
        """Start OAuth for a connection. Returns the URL to send the
        administrator's browser to."""
        self.person(token)
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "administer")
            record = self.remote(conn, connection_id)
            binding = self.binding(conn, token)
        if record["auth"] != "oauth":
            raise conflict("SIGN_IN_NOT_OFFERED")
        if self.cipher is None:
            raise Diagnostic("CREDENTIAL_KEY_REQUIRED", exit_code=1)
        # A grant we cannot read cannot safely be replaced or revoked. Require
        # explicit disconnect before starting a new authorization.
        previous = self.existing(connection_id)
        redirect = self.callback_url()
        direct = "directMailbox" in record
        if direct:
            p = stalwart.checked(record, self.workspace)
            issuer = p["issuer"]
            metadata = {
                "authorization_endpoint": issuer + "/login",
                "token_endpoint": issuer + "/auth/token",
                "revocation_endpoint": issuer + "/auth/revoke",
                "authorization_response_iss_parameter_supported": True,
            }
            if "stalwartEnrollment" in record:
                resolver = (stalwart.default_profile if record["stalwartEnrollment"].get("defaults") in (2, 3)
                            else stalwart.enrollment_profile)
                policy = resolver(self.workspace, issuer)
                client = {"kind": "stalwart-enrollment", "id": policy["clientId"],
                          "issuer": issuer, "policy": digest(policy),
                          "defaults": record["stalwartEnrollment"].get("defaults")}
            else:
                client = {"kind": "stalwart", "id": p["clientId"],
                          "mailbox": record["directMailbox"]["mailboxId"],
                          "policy": record["directMailbox"]["policy"]}
            challenge = {}
            resource = {}
            configured = None
        else:
            kind, value = probe(record["url"])
            challenge = value if kind == "oauth" else {}
            if kind != "oauth":
                value.close()
            resource = self.protected_resource(record["url"], challenge)
            if resource is None:
                raise conflict("SIGN_IN_NOT_OFFERED")
            issuer = resource["authorization_servers"][0]
            check_provider_url(issuer, record["url"])
            metadata = self.authorization_server(issuer, record["url"])
            if "S256" not in (metadata.get("code_challenge_methods_supported") or []):
                raise Diagnostic("PKCE_UNSUPPORTED")
            configured = self.configured_client(record["url"], issuer)
            if configured:
                client = {
                    "id": configured["id"],
                    "auth": "client_secret_post",
                    "kind": "configured",
                }
            else:
                client = self.register(
                    metadata, previous and previous.get("client"), record["url"]
                )
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(32)
        scopes = challenge.get("scope") or " ".join(
            item for item in resource.get("scopes_supported") or [] if isinstance(item, str)
        )
        params = {
            "response_type": "code",
            "client_id": client["id"],
            "redirect_uri": redirect,
            "code_challenge": b64(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
            "state": state,
            "resource": record["url"],
        }
        if direct:
            params.pop("resource", None)
            params["prompt"] = "consent"
            scopes = stalwart.SCOPE + " openid"
        if configured:
            # A GitHub App's permissions are set on the app, not by scopes.
            scopes = ""
        if scopes:
            params["scope"] = scopes
        pending = {
            "verifier": verifier,
            "client": client,
            "issuer": issuer,
            "issuerParameter": metadata.get("authorization_response_iss_parameter_supported") is True,
            "tokenEndpoint": metadata["token_endpoint"],
            "revocationEndpoint": metadata.get("revocation_endpoint"),
            "redirect": redirect,
            "resource": record["url"],
            "scope": scopes or None,
        }
        # Discovery can outlive a disconnect or removal. Publish the attempt
        # only while the connection still has the generation we observed.
        with self.storage.lock():
            with self.db() as conn:
                self.service.authorize(conn, token, "administer")
                current = self.remote(conn, connection_id)
                if current.get("signInGeneration") != record.get("signInGeneration"):
                    raise conflict("SIGN_IN_EXPIRED")
                conn.execute(
                    "DELETE FROM remote_sign_ins WHERE workspace_id=%s AND "
                    "(connection_id=%s OR expires < clock_timestamp())",
                    (self.workspace, connection_id),
                )
                conn.execute(
                    """
                    INSERT INTO remote_sign_ins(workspace_id,state_hash,connection_id,binding,sealed,expires)
                    VALUES (%s,%s,%s,%s,%s,clock_timestamp() + make_interval(secs => %s))
                    """,
                    (
                        self.workspace,
                        hashed(state),
                        connection_id,
                        binding,
                        self.seal(pending),
                        SIGN_IN_SECONDS,
                    ),
                )
        endpoint = metadata["authorization_endpoint"]
        separator = "&" if urlsplit(endpoint).query else "?"
        return {
            "connection": connection_id,
            "authorizationUrl": endpoint + separator + urlencode(params),
            "expiresIn": SIGN_IN_SECONDS,
        }

    def finish_sign_in(self, token, state, code=None, error=None, iss=None):
        """Complete OAuth with the code the provider returned to the
        administrator's browser, which the console forwards from the same
        session that started it."""
        self.person(token)
        if not isinstance(state, str) or not state:
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction() as (conn, _, _):
            actor = self.service.authorize(conn, token, "administer")
            binding = self.binding(conn, token)
        with self.storage.lock():
            with self.db() as conn:
                row = conn.execute(
                    """
                    SELECT connection_id, binding, sealed,
                        consumed IS NULL AND expires > clock_timestamp() AS usable
                    FROM remote_sign_ins WHERE workspace_id=%s AND state_hash=%s FOR UPDATE
                    """,
                    (self.workspace, hashed(state)),
                ).fetchone()
                if not row or not row["usable"]:
                    raise conflict("SIGN_IN_EXPIRED")
                if row["binding"] != binding:
                    raise conflict("SIGN_IN_STATE_MISMATCH")
                if self.unseal(row["sealed"]).get("kind") == "stalwart-confirmation":
                    raise conflict("SIGN_IN_EXPIRED")
                conn.execute(
                    "UPDATE remote_sign_ins SET consumed=clock_timestamp() WHERE workspace_id=%s AND state_hash=%s",
                    (self.workspace, hashed(state)),
                )
        connection_id = row["connection_id"]
        pending = self.unseal(row["sealed"])
        if error is not None:
            raise Diagnostic(
                "SIGN_IN_DENIED",
                error=error if isinstance(error, str) and SAFE_ERROR.fullmatch(error) else "denied",
            )
        if not isinstance(code, str) or not code:
            raise Diagnostic("INVALID_REQUEST")
        if (iss is not None or pending["issuerParameter"]) and iss != pending["issuer"]:
            raise conflict("SIGN_IN_ISSUER_MISMATCH")
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending["redirect"],
            "code_verifier": pending["verifier"],
            "resource": pending["resource"],
        }
        if pending["client"].get("kind") in ("stalwart", "stalwart-enrollment"):
            form.pop("resource", None)
        headers = self.client_auth(pending["client"], form)
        # Serialize with refresh and disconnect. The pending row is the
        # single-use fence: disconnect or a newer attempt removes it even
        # while the provider is exchanging this code.
        # Hold the session lock across the exchange so a disconnect's
        # revocation cannot race a newer provider exchange. No workspace
        # transaction is held during the network request.
        with self.refresh_lock(connection_id):
            with self.db() as conn:
                attempt = conn.execute(
                    "SELECT 1 FROM remote_sign_ins WHERE workspace_id=%s AND state_hash=%s "
                    "AND connection_id=%s AND consumed IS NOT NULL",
                    (self.workspace, hashed(state), connection_id),
                ).fetchone()
            if not attempt:
                raise conflict("SIGN_IN_EXPIRED")
            # Recheck before exchanging the code: the stored grant may have
            # changed since discovery. Do not issue tokens we cannot safely
            # reconcile with an unreadable previous grant.
            previous = self.existing(connection_id)
            status, answer = fetch(
                "POST",
                pending["tokenEndpoint"],
                server=pending["resource"],
                form=form,
                headers=headers,
            )
            tokens = self.tokens(status, answer)
            if tokens is None:
                raise Diagnostic("SIGN_IN_FAILED")
            value = {
                "kind": "oauth",
                **tokens,
                "client": pending["client"],
                "issuer": pending["issuer"],
                "tokenEndpoint": pending["tokenEndpoint"],
                "revocationEndpoint": pending["revocationEndpoint"],
                "resource": pending["resource"],
            }
            try:
                if pending["client"].get("kind") in ("stalwart", "stalwart-enrollment"):
                    if pending["client"]["kind"] == "stalwart":
                        p = stalwart.profile(self.workspace, pending["client"]["mailbox"])
                    else:
                        with self.storage.transaction() as (conn, _, _):
                            current = self.remote(conn, connection_id)
                        p = stalwart.checked(current, self.workspace)
                        expected_policy = (digest(stalwart.default_profile(self.workspace, p["issuer"]))
                                           if current["stalwartEnrollment"].get("defaults") == 3
                                           else current["directMailbox"]["policy"])
                        if (p["issuer"] != pending["issuer"]
                                or expected_policy != pending["client"]["policy"]):
                            stalwart.denied()
                    if (len(tokens["access"]) > 8192 or any(
                        ord(c) < 33 or ord(c) > 126 for c in tokens["access"]
                    )):
                        raise Diagnostic("SIGN_IN_FAILED")
                    if tokens.get("scope") and stalwart.SCOPE not in tokens["scope"].split():
                        raise Diagnostic("SIGN_IN_FAILED")
                    status, identity = fetch(
                        "GET", p["issuer"] + "/auth/userinfo", server=p["issuer"],
                        headers={"Authorization": "Bearer " + tokens["access"]},
                    )
                    if status != 200:
                        raise Diagnostic("SIGN_IN_FAILED")
                    subject = stalwart.subject_binding(p, identity, self.service.lock_key)
                    if pending["client"]["kind"] == "stalwart-enrollment" and "address" not in p:
                        # Keep the exchanged grant encrypted and unusable until the
                        # same administrator confirms the detected address.
                        confirmation = secrets.token_urlsafe(32)
                        value["_credentialId"] = new_id()
                        staged = {"kind": "stalwart-confirmation", "value": value,
                                  "subject": subject, "address": stalwart.address(identity["email"])}
                        with self.storage.lock():
                            with self.db() as conn:
                                changed = conn.execute(
                                    "UPDATE remote_sign_ins SET state_hash=%s,sealed=%s,consumed=NULL "
                                    "WHERE workspace_id=%s AND state_hash=%s AND connection_id=%s "
                                    "AND consumed IS NOT NULL AND expires > clock_timestamp() RETURNING state_hash",
                                    (hashed(confirmation), self.seal(staged), self.workspace, hashed(state), connection_id),
                                ).fetchone()
                                if not changed:
                                    raise conflict("SIGN_IN_EXPIRED")
                                saved = previous.copy() if previous else {"kind": "discarded"}
                                saved.setdefault("_discarded", []).append(value)
                                self.write_pending_grants(conn, connection_id, saved)
                        return {"confirmation": {"email": staged["address"], "token": confirmation}}
                # Verify mailbox authority outside the workspace transaction.
                with self.storage.transaction() as (conn, _, _):
                    enrollment_record = self.remote(conn, connection_id)
                if "directMailbox" in enrollment_record:
                    stalwart.checked(enrollment_record, self.workspace)
                protected_mail = (None if "directMailbox" in enrollment_record else
                                  mailbox_integration.protected(enrollment_record["url"]))
                if enrollment_record.get("mailboxPending") and not protected_mail:
                    mailbox_integration.denied()
                authority = None
                if protected_mail:
                    authority = mailbox_integration.enroll(
                        enrollment_record["url"], "Bearer " + value["access"], self.workspace
                    )
                    if "mailbox" in enrollment_record and enrollment_record["mailbox"] != authority:
                        mailbox_integration.denied()
                with self.storage.transaction(write=True) as (conn, _, _):
                    actor = self.service.authorize(conn, token, "administer")
                    record = self.remote(conn, connection_id)
                    if record != enrollment_record:
                        raise conflict("SIGN_IN_STATE_MISMATCH")
                    if "directMailbox" in record:
                        if record.get("stalwartSubject") not in (None, subject):
                            raise Diagnostic("SIGN_IN_FAILED")
                        record = {**record, "stalwartSubject": subject}
                        value["_stalwartSubject"] = subject
                        value["_stalwartEnrollment"] = record["directMailbox"]["enrollment"]
                        conn.execute(
                            "UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                            (Jsonb(record), self.workspace, connection_id),
                        )
                    attempt = conn.execute(
                        "DELETE FROM remote_sign_ins WHERE workspace_id=%s AND state_hash=%s "
                        "AND connection_id=%s AND consumed IS NOT NULL RETURNING state_hash",
                        (self.workspace, hashed(state), connection_id),
                    ).fetchone()
                    if not attempt:
                        raise conflict("SIGN_IN_EXPIRED")
                    if authority is not None and "mailbox" not in record:
                        record = {**record, "mailbox": authority}
                        record.pop("mailboxPending", None)
                        conn.execute(
                            "UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                            (Jsonb(record), self.workspace, connection_id),
                        )
                    alias = self.alias(conn, connection_id)
                    value["_signInGeneration"] = record.get("signInGeneration")
                    value["_credentialId"] = new_id()
                    # Preserve previous grants as well as canceled exchanges.
                    # Revoking here could end the provider's new grant.
                    if previous:
                        old = previous.copy()
                        discarded = list(old.pop("_discarded", []))
                        if old.get("kind") == "oauth":
                            discarded.append(old)
                        if discarded:
                            value["_discarded"] = discarded
                    self.write_credentials(conn, connection_id, self.seal(value))
                    self.storage.audit(
                        conn, actor, "remote-sign-in", connection=connection_id, alias=alias
                    )
            except Diagnostic:
                self.discard_exchange(connection_id, state, value, previous)
                raise
        listing = None
        snapshot = None
        try:
            snapshot = self.listing(record, alias)
        except Diagnostic as exc:
            listing = {"code": exc.data["code"]}
        with self.storage.transaction(write=True) as (conn, _, _):
            current = self.remote(conn, connection_id)
            if current.get("signInGeneration") != record.get("signInGeneration"):
                raise conflict("SIGN_IN_EXPIRED")
            if snapshot is not None:
                self.save_snapshot(conn, snapshot)
            result = {"connection": self.view(conn, current)}
        if listing:
            result["listing"] = listing
        return result

    def confirm_stalwart(self, token, confirmation, accept):
        """Confirm or discard a session-bound, encrypted enrollment exchange."""
        self.person(token)
        if not isinstance(confirmation, str) or not confirmation or type(accept) is not bool:
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "administer")
            binding = self.binding(conn, token)
            row = conn.execute(
                "SELECT connection_id FROM remote_sign_ins WHERE workspace_id=%s AND state_hash=%s "
                "AND binding=%s AND consumed IS NULL AND expires > clock_timestamp()",
                (self.workspace, hashed(confirmation), binding),
            ).fetchone()
        if not row:
            raise conflict("SIGN_IN_EXPIRED")
        connection_id = row["connection_id"]
        with self.refresh_lock(connection_id):
            previous = self.existing(connection_id)
            endpoints = None
            observed = None
            observed_address = None
            if accept:
                # Read the session-bound confirmation first. Discovery uses only
                # the verified address, outside the workspace transaction.
                with self.storage.transaction() as (conn, _, _):
                    self.service.authorize(conn, token, "administer")
                    row = conn.execute(
                        "SELECT sealed FROM remote_sign_ins WHERE workspace_id=%s AND state_hash=%s "
                        "AND connection_id=%s AND binding=%s AND consumed IS NULL "
                        "AND expires > clock_timestamp()",
                        (self.workspace, hashed(confirmation), connection_id, binding),
                    ).fetchone()
                    if not row:
                        raise conflict("SIGN_IN_EXPIRED")
                    staged = self.unseal(row["sealed"])
                    observed = self.remote(conn, connection_id)
                    if (staged.get("kind") != "stalwart-confirmation" or not observed.get("enabled")
                            or "stalwartEnrollment" not in observed
                            or "address" in observed["stalwartEnrollment"] or observed.get("stalwartSubject")):
                        raise conflict("SIGN_IN_STATE_MISMATCH")
                    stalwart.checked(observed, self.workspace)
                    observed_address = staged["address"]
                if observed["stalwartEnrollment"].get("defaults") == 3:
                    endpoints = stalwart.discover_endpoints(
                        self.workspace, observed["url"], staged["address"])
            with self.storage.transaction(write=True) as (conn, _, _):
                actor = self.service.authorize(conn, token, "administer")
                row = conn.execute(
                    "SELECT sealed FROM remote_sign_ins WHERE workspace_id=%s AND state_hash=%s "
                    "AND connection_id=%s AND binding=%s AND consumed IS NULL "
                    "AND expires > clock_timestamp() FOR UPDATE",
                    (self.workspace, hashed(confirmation), connection_id, binding),
                ).fetchone()
                if not row:
                    raise conflict("SIGN_IN_EXPIRED")
                staged = self.unseal(row["sealed"])
                if staged.get("kind") != "stalwart-confirmation":
                    raise conflict("SIGN_IN_EXPIRED")
                record = self.remote(conn, connection_id)
                if observed is not None and record != observed:
                    raise conflict("SIGN_IN_STATE_MISMATCH")
                if (not record.get("enabled") or "stalwartEnrollment" not in record
                        or "address" in record["stalwartEnrollment"] or record.get("stalwartSubject")):
                    raise conflict("SIGN_IN_STATE_MISMATCH")
                stalwart.checked(record, self.workspace)
                if record["stalwartEnrollment"].get("defaults") == 3 and accept:
                    if endpoints is None or staged["address"] != observed_address:
                        raise conflict("SIGN_IN_STATE_MISMATCH")
                conn.execute("DELETE FROM remote_sign_ins WHERE workspace_id=%s AND state_hash=%s",
                             (self.workspace, hashed(confirmation)))
                if accept:
                    if endpoints is not None:
                        record = {**record, "directMailbox": {
                            **record["directMailbox"], "policy": stalwart.discovery_policy(
                                self.workspace, record["url"], endpoints)}}
                    record = {**record, "stalwartEnrollment": {
                        **record["stalwartEnrollment"], "address": staged["address"],
                        **({"endpoints": endpoints} if endpoints is not None else {})},
                        "directMailbox": {**record["directMailbox"],
                                          "mailboxId": "mbx_" + staged["subject"][:32]},
                        "stalwartSubject": staged["subject"]}
                    value = {**staged["value"], "_stalwartSubject": staged["subject"],
                             "_stalwartEnrollment": record["directMailbox"]["enrollment"],
                             "_signInGeneration": record.get("signInGeneration"), "_credentialId": new_id()}
                    if previous:
                        old = previous.copy()
                        discarded = [grant for grant in old.pop("_discarded", [])
                                     if grant.get("_credentialId") != staged["value"].get("_credentialId")]
                        if old.get("kind") == "oauth":
                            discarded.append(old)
                        if discarded:
                            value["_discarded"] = discarded
                    conn.execute("UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                                 (Jsonb(record), self.workspace, connection_id))
                    self.write_credentials(conn, connection_id, self.seal(value))
                    self.storage.audit(conn, actor, "remote-sign-in", connection=connection_id,
                                       alias=self.alias(conn, connection_id))
                else:
                    # Remove this pending copy before disposing of the exchange.
                    # Other deferred grants remain available for disconnect.
                    if previous and previous.get("kind") == "discarded":
                        remaining = [grant for grant in previous.get("_discarded", [])
                                     if grant.get("_credentialId") != staged["value"].get("_credentialId")]
                        previous = {"kind": "discarded", "_discarded": remaining} if remaining else None
                        if previous:
                            self.write_pending_grants(conn, connection_id, previous)
                        else:
                            conn.execute("DELETE FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                                         (self.workspace, connection_id))
            if not accept:
                self.discard_exchange(connection_id, confirmation, staged["value"], previous)
                return {"cancelled": True}
        # The catalog is local and reviewed. No provider request is needed.
        with self.storage.transaction() as (conn, _, _):
            alias = self.alias(conn, connection_id)
        snapshot = self.listing(record, alias)
        with self.storage.transaction(write=True) as (conn, _, _):
            current = self.remote(conn, connection_id)
            if current.get("signInGeneration") != record.get("signInGeneration"):
                raise conflict("SIGN_IN_EXPIRED")
            self.save_snapshot(conn, snapshot)
            return {"connection": self.view(conn, current)}

    def discard_exchange(self, connection_id, state, value, previous):
        """Dispose of a canceled exchange while holding the connection session lock.

        A disconnected credential can still be present until cleanup acquires
        this lock. It is not a replacement. A valid credential or pending
        attempt may share the provider grant, so defer revocation in that case.
        """
        with self.storage.lock():
            with self.db() as conn:
                try:
                    record = self.service.connection(conn, connection_id)
                except Diagnostic as exc:
                    if exc.data["code"] not in ("CONNECTION_REMOVED", "CONNECTION_UNAVAILABLE"):
                        raise
                    record = {"removed": True}
                row = conn.execute(
                    "SELECT sealed,status FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                    (self.workspace, connection_id),
                ).fetchone()
                valid = (previous and row and row["status"] == "active" and not record.get("removed")
                         and previous.get("_signInGeneration") == record.get("signInGeneration"))
                pending = conn.execute(
                    "SELECT 1 FROM remote_sign_ins WHERE workspace_id=%s AND connection_id=%s "
                    "AND state_hash <> %s AND expires > clock_timestamp() LIMIT 1",
                    (self.workspace, connection_id, hashed(state)),
                ).fetchone()
                if valid or (pending and not record.get("removed")):
                    # An inactive placeholder holds only deferred grants when
                    # there is no credential. It can never authenticate.
                    saved = previous or {"kind": "discarded"}
                    saved.setdefault("_discarded", []).append(value)
                    sealed = self.seal(saved)
                    if row:
                        conn.execute(
                            "UPDATE remote_credentials SET sealed=%s, updated=clock_timestamp() "
                            "WHERE workspace_id=%s AND connection_id=%s",
                            (sealed, self.workspace, connection_id),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO remote_credentials(workspace_id,connection_id,sealed,status) "
                            "VALUES (%s,%s,%s,'sign_in_required')",
                            (self.workspace, connection_id, sealed),
                        )
                    return
        # No workspace transaction or lock is held during provider calls.
        self.revoke(value)

    def replace_token(self, token, connection_id, static):
        """Give a connection that uses an access token a new one. Its ID and
        policy version stay, so its revisions run again unchanged."""
        self.person(token)
        self.check_token(static)
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "administer")
            record = self.remote(conn, connection_id)
            alias = self.alias(conn, connection_id)
        if record["auth"] != "token":
            raise conflict("TOKEN_NOT_OFFERED")
        mailbox_integration.check_record(record, self.workspace)
        if "mailbox" in record:
            mailbox_integration.dispatch(record, self.workspace, "Bearer " + static)
        # Listed with the new token first, so a refused one replaces nothing.
        snapshot = self.listing(record, alias, StaticAuth(static))
        with self.refresh_lock(connection_id):
            self.existing(connection_id)  # Do not overwrite an unreadable grant.
            with self.storage.transaction(write=True) as (conn, _, _):
                actor = self.service.authorize(conn, token, "administer")
                current = self.remote(conn, connection_id)
                if current.get("signInGeneration") != record.get("signInGeneration"):
                    raise conflict("SIGN_IN_EXPIRED")
                sealed = self.seal({
                    "kind": "token", "access": static,
                    "_credentialId": new_id(),
                    "_signInGeneration": current.get("signInGeneration"),
                })
                self.save_snapshot(conn, snapshot)
                self.write_credentials(conn, connection_id, sealed)
                self.storage.audit(
                    conn,
                    actor,
                    "remote-token-replace",
                    connection=connection_id,
                    alias=alias,
                )
                return {"connection": self.view(conn, current)}

    def revoke(self, value):
        """Try every token and confirm only if the provider accepted each one.

        Cleanup deletes the stored copy even when revocation is unconfirmed.
        """
        endpoint = value.get("revocationEndpoint")
        if not isinstance(endpoint, str) or not endpoint:
            return False
        results = []
        for kind in ("refresh", "access"):
            if not value.get(kind):
                continue
            form = {"token": value[kind], "token_type_hint": f"{kind}_token"}
            try:
                headers = self.client_auth(value["client"], form)
                status, _ = fetch(
                    "POST",
                    endpoint,
                    server=value["resource"],
                    form=form,
                    headers=headers,
                    timeout=10,
                )
                results.append(status == 200)
            except (Diagnostic, OSError, http.client.HTTPException):
                results.append(False)
        return bool(results) and all(results)

    def revoke_stored(self, value):
        """Revoke the current grant and any exchanges deferred to protect it."""
        results = []
        if value.get("kind") == "oauth":
            results.append(self.revoke(value))
        for discarded in value.get("_discarded", []):
            results.append(self.revoke(discarded))
        return all(results) if results else None

    # Changes

    def refresh(self, token, connection_id):
        """List the server's tools again. Changes no pin: report which pinned
        steps would now fail their check before sending."""
        with self.storage.transaction() as (conn, _, _):
            self.service.authorize(conn, token, "administer")
            record = self.remote(conn, connection_id)
            alias = self.alias(conn, connection_id)
            before = self.latest(conn, connection_id)
        snapshot = self.listing(record, alias)
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.service.authorize(conn, token, "administer")
            self.save_snapshot(conn, snapshot)
            old = {
                tool["name"]: contract
                for tool in (before or {}).get("tools", [])
                for contract in [before["manifest"]["tools"][tool["name"]]]
            }
            new = snapshot["manifest"]["tools"]
            changes = {
                "added": sorted(set(new) - set(old)),
                "removed": sorted(set(old) - set(new)),
                "changed": sorted(
                    name
                    for name in set(old) & set(new)
                    if old[name]["upstreamFingerprint"] != new[name]["upstreamFingerprint"]
                ),
            }
            affected = []
            for revision in self.pinned(conn, connection_id):
                lock = self.service.revision(conn, revision["recipe"], revision["revision"])["lock"]
                for name, step in sorted(flat_steps(lock["plan"]).items()):
                    tool = step["tool"].partition(".")[2]
                    if step["pin"]["connectionId"] == connection_id and (
                        tool not in new
                        or new[tool]["upstreamFingerprint"] != step["pin"]["contractFingerprint"]
                    ):
                        affected.append({**revision, "step": name, "tool": step["tool"]})
            self.storage.audit(
                conn,
                actor,
                "remote-refresh",
                connection=connection_id,
                version=snapshot["version"],
                changed=bool(before is None or before["version"] != snapshot["version"]),
            )
            return {
                "connection": self.view(conn, record),
                "version": snapshot["version"],
                "changes": changes,
                "affected": affected,
            }

    def update(self, token, connection_id, fields):
        """Disable tools, enable or disable the connection, or rename its
        alias. A change that issues a policy version or blocks revisions
        needs its impact accepted, as `connections apply` does."""
        allowed = {"disabledTools", "enabled", "alias", "dryRun", "acceptImpact"}
        if not isinstance(fields, dict) or set(fields) - allowed:
            raise Diagnostic("INVALID_REQUEST")
        dry_run = fields.get("dryRun", False)
        if not isinstance(dry_run, bool):
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction(write=not dry_run) as (conn, _, _):
            actor = self.service.authorize(conn, token, "administer")
            record = self.remote(conn, connection_id)
            alias = self.alias(conn, connection_id)
            updated = dict(record)
            if "disabledTools" in fields:
                tools = fields["disabledTools"]
                if not isinstance(tools, list) or not all(
                    isinstance(tool, str) and tool.startswith(record["package"] + ".")
                    for tool in tools
                ):
                    raise Diagnostic("INVALID_REQUEST")
                updated["disabledTools"] = sorted(set(tools))
            if "enabled" in fields:
                if not isinstance(fields["enabled"], bool):
                    raise Diagnostic("INVALID_REQUEST")
                updated["enabled"] = fields["enabled"]
            new_alias = fields.get("alias", alias)
            if new_alias != alias:
                if not isinstance(new_alias, str) or not ALIAS.fullmatch(new_alias):
                    raise Diagnostic("INVALID_ALIAS")
                if new_alias in self.service.aliases(conn):
                    raise conflict("ALIAS_IN_USE", alias=new_alias)
            policy_changed = (
                updated["disabledTools"] != record["disabledTools"]
                or (("mailbox" in record or "directMailbox" in record)
                    and not record["enabled"] and updated["enabled"])
            )
            blocked = (
                self.pinned(conn, connection_id)
                if policy_changed or (record["enabled"] and not updated["enabled"])
                else []
            )
            change = {
                key: fields[key]
                for key in ("disabledTools", "enabled", "alias")
                if key in fields
            }
            impact = digest(
                {"connection": record, "alias": alias, "change": change, "blocked": blocked}
            )
            result = {
                "changes": [
                    {
                        "id": connection_id,
                        "alias": new_alias,
                        "previousAlias": alias,
                        "policyChanged": policy_changed,
                        "enabled": updated["enabled"],
                    }
                ],
                "blocked": blocked,
                "impactDigest": impact,
            }
            if dry_run:
                return result
            if blocked and fields.get("acceptImpact") != impact:
                raise conflict("IMPACT_ACCEPTANCE_REQUIRED", **result)
            if policy_changed:
                updated["policyVersion"] = new_id()
            conn.execute(
                "UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                (Jsonb(updated), self.workspace, connection_id),
            )
            if new_alias != alias:
                conn.execute(
                    "DELETE FROM aliases WHERE workspace_id=%s AND connection_id=%s",
                    (self.workspace, connection_id),
                )
                conn.execute(
                    "INSERT INTO aliases VALUES (%s,%s,%s)",
                    (self.workspace, new_alias, connection_id),
                )
            self.storage.audit(
                conn,
                actor,
                "remote-connection-update",
                connection=connection_id,
                **change,
                policyVersion=updated["policyVersion"],
            )
            answer = {**result, "connection": self.view(conn, updated)}
        # Wait outside the workspace transaction. Calls holding the shared
        # dispatch fence may need that transaction to finish their claims.
        if "directMailbox" in record and (policy_changed or not updated["enabled"]):
            with stalwart.disconnect_fence(self, connection_id):
                pass
        return answer

    def disconnect(self, token, connection_id, dry_run=False, accept=None):
        """Disable the connection, revoke its tokens at the provider and
        delete them. Signing in again, or replacing its access token, and
        enabling it reconnects."""
        if not isinstance(dry_run, bool):
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction(write=not dry_run) as (conn, _, _):
            actor = self.service.authorize(conn, token, "administer")
            record = self.remote(conn, connection_id)
            blocked = self.pinned(conn, connection_id) if record["enabled"] else []
            impact = digest({"connection": record, "disconnect": True, "blocked": blocked})
            result = {"blocked": blocked, "impactDigest": impact}
            if dry_run:
                return result
            if blocked and accept != impact:
                raise conflict("IMPACT_ACCEPTANCE_REQUIRED", **result)
            updated = {**record, "enabled": False, "signInGeneration": new_id()}
            conn.execute(
                "UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                (Jsonb(updated), self.workspace, connection_id),
            )
            # Invalidate callbacks before waiting for a refresh already in flight.
            conn.execute(
                "DELETE FROM remote_sign_ins WHERE workspace_id=%s AND connection_id=%s",
                (self.workspace, connection_id),
            )
            credential = conn.execute(
                "SELECT sealed FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                (self.workspace, connection_id),
            ).fetchone()
            self.storage.audit(conn, actor, "remote-disconnect", connection=connection_id)
        if "directMailbox" in record:
            with stalwart.disconnect_fence(self, connection_id):
                revoked = bool(self.forget_disconnected_sign_in(
                    connection_id, credential["sealed"] if credential else None
                ))
        else:
            revoked = bool(self.forget_disconnected_sign_in(
                connection_id, credential["sealed"] if credential else None
            ))
        with self.storage.transaction() as (conn, _, _):
            return {**result, "revoked": revoked, "connection": self.view(conn, updated)}

    def forget_disconnected_sign_in(self, connection_id, original_sealed):
        """Remove the disconnected generation after any in-flight refresh.

        A sign-in started after disconnect may already have completed while
        this call waited for the refresh lock. Keep that newer credential.
        """
        with self.refresh_lock(connection_id):
            with self.storage.lock():
                with self.db() as conn:
                    try:
                        record = self.service.connection(conn, connection_id)
                    except Diagnostic as exc:
                        if exc.data["code"] not in ("CONNECTION_REMOVED", "CONNECTION_UNAVAILABLE"):
                            raise
                        record = {"removed": True}
                    row = conn.execute(
                        "SELECT sealed FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                        (self.workspace, connection_id),
                    ).fetchone()
            if not row:
                return None
            value = self.readable(row["sealed"])
            # An unreadable row may be a newer sign-in encrypted by another
            # process. Only remove the exact ciphertext seen at disconnect.
            if value is None and row["sealed"] != original_sealed:
                return False
            if (value and not record.get("removed") and record.get("signInGeneration")
                    and value.get("_signInGeneration") == record["signInGeneration"]):
                return None
            # An unreadable grant cannot be revoked. Report this to the
            # administrator so it can be revoked directly at the provider.
            revoked = self.revoke_stored(value) if value else False
            with self.db() as conn:
                conn.execute(
                    "DELETE FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                    (self.workspace, connection_id),
                )
            return revoked

    def forget_sign_in(self, connection_id):
        """Delete a connection's tokens and pending sign-ins, revoking an
        OAuth sign-in at its provider first. Returns whether the provider
        confirmed that, or None when there was nothing to revoke."""
        with self.refresh_lock(connection_id):
            with self.db() as conn:
                row = conn.execute(
                    "SELECT sealed FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                    (self.workspace, connection_id),
                ).fetchone()
            value = self.readable(row["sealed"]) if row else None
            revoked = self.revoke_stored(value) if value else (False if row else None)
            with self.db() as conn:
                conn.execute(
                    "DELETE FROM remote_credentials WHERE workspace_id=%s AND connection_id=%s",
                    (self.workspace, connection_id),
                )
                conn.execute(
                    "DELETE FROM remote_sign_ins WHERE workspace_id=%s AND connection_id=%s",
                    (self.workspace, connection_id),
                )
        return revoked

    def holds_sign_in(self, conn, connection_id):
        return conn.execute(
            "SELECT EXISTS(SELECT 1 FROM remote_credentials WHERE workspace_id=%(w)s AND connection_id=%(c)s) "
            "OR EXISTS(SELECT 1 FROM remote_sign_ins WHERE workspace_id=%(w)s AND connection_id=%(c)s) AS held",
            {"w": self.workspace, "c": connection_id},
        ).fetchone()["held"]

    def triggers_on(self, conn, blocked):
        """The triggers that run one of these revisions."""
        revisions = {(item["recipe"], item["revision"]) for item in blocked}
        rows = conn.execute(
            "SELECT record FROM triggers WHERE workspace_id=%s "
            "AND NOT (record ? 'deleted') ORDER BY created, id",
            (self.workspace,),
        ).fetchall()
        return [
            {key: row["record"][key] for key in ("id", "recipe", "revision", "kind", "state")}
            for row in rows
            if (row["record"]["recipe"], row["record"]["revision"]) in revisions
        ]

    def remove(self, token, connection_id, dry_run=False, accept=None, *, remote_only=False, host_local=False):
        """Take a remote connection or host-authorized local connection out for good:
        free its alias and package name and delete its sign-in and record.
        Mark it removed first to fence dispatch and sign-in callbacks. A retry
        finishes a removal that stopped before credential cleanup."""
        if not isinstance(dry_run, bool):
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction(write=not dry_run) as (conn, _, _):
            actor = self.service.authorize(conn, token, "administer")
            record = self.service.connection(conn, connection_id)
            if remote_only and not is_remote(record):
                raise conflict("REMOTE_CONNECTION_REQUIRED")
            if bundled.is_builtin(record):
                raise conflict("BUILTIN_CONNECTION", connection=connection_id)
            if not is_remote(record) and not host_local:
                raise conflict("LOCAL_CONNECTION_HOST_MANAGED", connection=connection_id)
            if not is_remote(record):
                self.person(token)
            removed = record.get("removed")
            alias = self.alias(conn, connection_id)
            # What a removal blocks was accepted when the record changed.
            blocked = [] if removed else self.pinned(conn, connection_id)
            triggers = self.triggers_on(conn, blocked)
            impact = digest(
                {
                    "connection": record,
                    "remove": True,
                    "blocked": blocked,
                    "triggers": triggers,
                }
            )
            result = {"blocked": blocked, "triggers": triggers, "impactDigest": impact}
            if dry_run:
                return result
            if blocked and accept != impact:
                raise conflict("IMPACT_ACCEPTANCE_REQUIRED", **result)
            # Fence calls and callbacks before revoking credentials outside
            # the workspace transaction. A retry can finish an interrupted removal.
            conn.execute(
                "UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                (
                    Jsonb({**record, "enabled": False, "removed": True}),
                    self.workspace,
                    connection_id,
                ),
            )
            conn.execute(
                "DELETE FROM aliases WHERE workspace_id=%s AND connection_id=%s",
                (self.workspace, connection_id),
            )
            if not removed:
                self.storage.audit(
                    conn, actor, "connection-remove", connection=connection_id,
                    alias=alias, package=record["package"],
                )
        if "directMailbox" in record:
            with stalwart.disconnect_fence(self, connection_id):
                revoked = self.forget_sign_in(connection_id)
        else:
            revoked = self.forget_sign_in(connection_id)
        with self.storage.transaction(write=True) as (conn, _, _):
            conn.execute(
                "DELETE FROM remote_snapshots WHERE workspace_id=%s AND connection_id=%s",
                (self.workspace, connection_id),
            )
            conn.execute(
                "DELETE FROM connections WHERE workspace_id=%s AND id=%s "
                "AND record->>'removed'='true'",
                (self.workspace, connection_id),
            )
        return {**result, "removed": True, "revoked": revoked}
