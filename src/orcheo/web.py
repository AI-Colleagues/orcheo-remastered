"""The API's production HTTP server: a Starlette application on Uvicorn.

The API operations in api.py are synchronous and unchanged. Each request's
body is read asynchronously under a size and time limit, then its operation
runs in a bounded thread pool. Event streams are asynchronous and hold
neither a thread nor a database connection while they wait.

Run one process. Rate limits, lock handles and event fan-out live in its
memory.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import socket
import sys
import termios
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, fields as dataclass_fields

import anyio
import anyio.to_thread
import h11
import psycopg
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect
from starlette.responses import Response
from starlette.routing import Route
from uvicorn.protocols.http.h11_impl import H11Protocol

from .api import (
    API_POLICY,
    CONSOLE_PATH,
    CONSOLE_POLICY,
    DIAGRAM_POLICY,
    SECURITY_HEADERS,
    console_assets,
    dispatch,
    sign_in,
)
from .defaults import DEFAULT_API_PORT
from .auth import MCP_PATH, Auth, OAuthError, form_fields
from .core import (
    MAX_BYTES,
    Diagnostic,
    PermissionDenied,
    canonical,
    envelope,
    parse_json,
)
from .events import Notifier, Waits
from .mcp_server import REMINDERS_URI, MAIL_ARRIVALS_URI
from .mcp_http import Subscription
from .mcp_server import CONCURRENCY
from .triggers import HookRefused

logger = logging.getLogger("orcheo.web")

KEEP_ALIVE_SECONDS = 15
SUBSCRIPTION_KEY = "io.modelcontextprotocol/subscriptionId"
EVENTS_URI = "orcheo://events"

METHODS = ("GET", "POST", "PATCH", "DELETE")

# The routes served without a bearer token, besides PUBLIC_SIGN_IN in api.py.
# /mcp answers a request without a token with 401 and its resource metadata.
# Every other route requires a token and checks its permissions.
PUBLIC_ROUTES = {
    ("GET", "/"),
    ("GET", "/ui"),
    ("GET", "/ui/{asset}"),
    ("GET", "/.well-known/oauth-protected-resource"),
    ("GET", "/.well-known/oauth-protected-resource/mcp"),
    ("GET", "/.well-known/oauth-authorization-server"),
    ("GET", "/oauth/authorize"),
    ("POST", "/oauth/register"),
    ("POST", "/oauth/token"),
    ("POST", "/oauth/revoke"),
    ("GET", "/oauth/client-metadata.json"),
    ("GET", "/connections/oauth/callback"),
    # Verified by the trigger's configured authentication scheme.
    ("POST", "/hooks/{trigger_id}"),
    ("POST", "/hooks/{recipe}/{declaration}"),
}
# Routes accept every method so that the API, not Starlette, answers the
# ones it doesn't support.
ANY_METHOD = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


@dataclass(frozen=True)
class Limits:
    """Limits on what one client can hold. Each has an environment setting."""

    body: int = MAX_BYTES
    read_seconds: int = 30
    keepalive_seconds: int = 5
    connections: int = 200
    streams_per_actor: int = 5
    streams: int = 100
    stream_seconds: int = 3600
    threads: int = 32

    SETTINGS = {
        "body": "ORCHEO_MAX_BODY_BYTES",
        "read_seconds": "ORCHEO_READ_TIMEOUT",
        "keepalive_seconds": "ORCHEO_KEEPALIVE_TIMEOUT",
        "connections": "ORCHEO_MAX_CONNECTIONS",
        "streams_per_actor": "ORCHEO_MAX_STREAMS_PER_ACTOR",
        "streams": "ORCHEO_MAX_STREAMS",
        "stream_seconds": "ORCHEO_STREAM_LIFETIME",
        "threads": "ORCHEO_API_THREADS",
    }

    @classmethod
    def from_env(cls, environ=os.environ):
        values = {}
        for field in dataclass_fields(cls):
            name = cls.SETTINGS[field.name]
            raw = environ.get(name)
            if raw is None or raw == "":
                continue
            if not re.fullmatch(r"[1-9][0-9]{0,9}", raw):
                raise Diagnostic(
                    "SERVICE_CONFIGURATION_REQUIRED",
                    exit_code=1,
                    setting=name,
                    hint="Set it to a positive whole number.",
                )
            values[field.name] = int(raw)
        return cls(**values)

    def report(self):
        return {
            self.SETTINGS[field.name]: getattr(self, field.name)
            for field in dataclass_fields(self)
        }


def encode_headers(items):
    return [(name.encode("latin-1"), value.encode("latin-1")) for name, value in items]


class Reply(Response):
    """A response whose header names keep their case, as the API's clients
    and tests expect."""

    def __init__(self, status, body=b"", content_type=None, headers=(), *, security_headers=SECURITY_HEADERS):
        self.status_code = status
        self.body = body
        self.background = None
        items = []
        if content_type:
            items.append(("Content-Type", content_type))
        if status != 304:
            # A 304 carries no content, so it has no Content-Length.
            items.append(("Content-Length", str(len(body))))
        self.raw_headers = encode_headers([*items, *security_headers, *headers])


def json_reply(status, value, headers=()):
    return Reply(
        status,
        b"" if value is None else canonical(value),
        "application/json",
        [
            ("Content-Security-Policy", API_POLICY),
            ("Cache-Control", "no-store"),
            *headers,
        ],
    )


def failure(code, exit_code, status, headers=()):
    response = {
        **envelope(diagnostics=[{"code": code}], ok=False),
        "exitCode": exit_code,
    }
    return json_reply(status, response, headers)


async def over_capacity(scope, receive, send):
    """Answers every request on a connection admitted beyond the limit."""
    reply = failure(
        "SERVICE_BUSY", 1, 503, [("Retry-After", "5"), ("Connection", "close")]
    )
    await reply(scope, receive, send)


class Linger:
    """Sends a reply without waiting for the request's body, then discards the
    rest of it for up to `seconds` before ending the reply. Ending it can close
    the connection, and closing under a client that is still sending resets the
    connection, so the client never reads the reply."""

    def __init__(self, app, seconds):
        self.app = app
        self.seconds = seconds

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        arriving = True

        async def read():
            nonlocal arriving
            message = await receive()
            # The body's last part, or a client that left.
            if not message.get("more_body"):
                arriving = False
            return message

        async def reply(message):
            nonlocal arriving
            if message["type"] == "http.response.start":
                # A body that has missed its deadline gets no more time.
                if message["status"] == 408:
                    arriving = False
            elif arriving and not message.get("more_body"):
                await send({**message, "more_body": True})
                with anyio.move_on_after(self.seconds):
                    while arriving:
                        await read()
                message = {"type": "http.response.body", "body": b""}
            await send(message)

        await self.app(scope, read, reply)


# macOS's socket option for the bytes in a send buffer, which Python doesn't name.
SO_NWRITE = 0x1024


def kernel_queue(transport):
    """The bytes the kernel still holds for a client, or 0 where the system
    doesn't say."""
    sock = transport.get_extra_info("socket")
    try:
        if sys.platform == "linux":
            held = fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, bytes(4))
            return int.from_bytes(held, sys.byteorder)
        if sys.platform == "darwin":
            return sock.getsockopt(socket.SOL_SOCKET, SO_NWRITE)
    except OSError:
        pass
    return 0


class GuardedProtocol(H11Protocol):
    """Uvicorn's HTTP/1.1 protocol with a deadline for request headers, one
    for a client to take more of a reply and a cap on connections.
    Connections already admitted keep being served when the cap is reached;
    later ones are answered 503 and closed."""

    limits = Limits()

    def connection_made(self, transport):
        super().connection_made(transport)
        self.header_timer = self.reply_timer = None
        # Pause the writer as soon as the socket takes no more, so that a
        # reply the client never reads is timed however small it is.
        transport.set_write_buffer_limits(0)
        if len(self.connections) > self.limits.connections:
            self.app = over_capacity
        self.await_headers()

    def await_headers(self):
        if self.header_timer is None:
            self.header_timer = self.loop.call_later(
                self.limits.read_seconds, self.headers_overdue
            )

    def stop_header_timer(self):
        if self.header_timer is not None:
            self.header_timer.cancel()
            self.header_timer = None

    def data_received(self, data):
        super().data_received(data)
        if self.conn.their_state is h11.IDLE and not self.transport.is_closing():
            self.await_headers()
        else:
            self.stop_header_timer()

    def on_response_complete(self):
        # Nothing reads a body once its reply has ended, and each byte of it
        # would cancel the idle timer, leaving no deadline at all.
        if self.conn.their_state is h11.SEND_BODY:
            self.transport.close()
        super().on_response_complete()

    def headers_overdue(self):
        self.header_timer = None
        if self.conn.their_state is h11.IDLE and not self.transport.is_closing():
            self.transport.close()

    def pause_writing(self):
        super().pause_writing()
        self.await_reader()

    def resume_writing(self):
        self.stop_reply_timer()
        super().resume_writing()

    def untaken(self):
        """The bytes of a reply the client has yet to take. The kernel's count
        too: Linux takes no more from the transport until a third of its send
        buffer has drained, which can outlast the timeout for a slow reader."""
        return self.transport.get_write_buffer_size() + kernel_queue(self.transport)

    def await_reader(self):
        self.reply_timer = self.loop.call_later(
            self.limits.read_seconds, self.reader_overdue, self.untaken()
        )

    def stop_reply_timer(self):
        if self.reply_timer is not None:
            self.reply_timer.cancel()
            self.reply_timer = None

    def reader_overdue(self, untaken):
        self.reply_timer = None
        if self.untaken() < untaken:
            # The client is reading, if slowly.
            self.await_reader()
        else:
            # Closing would wait for the client to read what is left.
            self.transport.abort()

    def connection_lost(self, exc):
        self.stop_header_timer()
        self.stop_reply_timer()
        super().connection_lost(exc)


class Stream(Response):
    """A server-sent event stream. `chunks` is called with an event that is
    set when the client disconnects, and yields the bytes to send."""

    def __init__(self, chunks, headers=()):
        self.chunks = chunks
        self.status_code = 200
        self.background = None
        self.raw_headers = encode_headers(
            [
                ("Content-Type", "text/event-stream"),
                ("Cache-Control", "no-store"),
                # Proxies that honor it don't buffer the stream.
                ("X-Accel-Buffering", "no"),
                ("Content-Security-Policy", API_POLICY),
                *SECURITY_HEADERS,
                *headers,
            ]
        )

    async def __call__(self, scope, receive, send):
        disconnected = asyncio.Event()

        async def watch():
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    disconnected.set()
                    return

        await send(
            {"type": "http.response.start", "status": 200, "headers": self.raw_headers}
        )
        watcher = asyncio.create_task(watch())
        chunks = self.chunks(disconnected)
        try:
            async for chunk in chunks:
                if disconnected.is_set():
                    break
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            if not disconnected.is_set():
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        except OSError:
            pass
        finally:
            await chunks.aclose()
            watcher.cancel()


def sse(data, event=None, id=None):
    lines = []
    if id is not None:
        lines.append(f"id: {id}")
    if event is not None:
        lines.append(f"event: {event}")
    text = canonical(data).decode()
    lines.append(f"data: {text}")
    return ("\n".join(lines) + "\n\n").encode()


class Body:
    """A request body read ahead of its operation. Calling it returns the
    bytes or raises what the old handler raised when reading."""

    def __init__(self, data=b"", problem=None):
        self.data = data
        self.problem = problem

    def __call__(self, limit=None):
        if self.problem is not None:
            raise self.problem
        return self.data

    @property
    def status(self):
        """The HTTP status that reports this body's problem."""
        return 413 if isinstance(self.problem, Diagnostic) else 400


class BodyTimeout(Exception):
    pass


async def receive_body(request, cap, seconds):
    """Read at most cap bytes within seconds. An oversized body is refused
    with 413 before the rest is read, and the reply closes the connection."""
    length = request.headers.get("content-length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,12}", length):
            return Body(problem=ValueError("Invalid Content-Length"))
        if int(length) > cap:
            return Body(problem=Diagnostic("PAYLOAD_LIMIT"))
    chunks, size = [], 0
    try:
        with anyio.fail_after(seconds):
            async for chunk in request.stream():
                size += len(chunk)
                if size > cap:
                    return Body(problem=Diagnostic("PAYLOAD_LIMIT"))
                chunks.append(chunk)
    except TimeoutError:
        raise BodyTimeout from None
    return Body(b"".join(chunks))


def target(scope):
    """The request target as the client sent it, still percent-encoded."""
    path = scope.get("raw_path") or scope["path"].encode()
    query = scope.get("query_string", b"")
    text = path.decode("latin-1")
    return text + "?" + query.decode("latin-1") if query else text


class API:
    """The API's request handling. Operations are synchronous and run in a
    thread pool; this class only reads requests and writes replies."""

    def __init__(self, service, auth, synthetic=False, limits=None, dev_reload=False):
        from .mcp_http import Endpoint

        self.service = service
        self.auth = auth
        self.synthetic = synthetic
        self.dev_reload = dev_reload
        self.workspace_router = None
        self.limits = limits or Limits()
        remotes = getattr(service, "remotes", None)
        if remotes is not None and not remotes.public_url:
            # Providers return the administrator's browser to this origin.
            remotes.public_url = auth.origin
        self.assets = console_assets()
        if dev_reload:
            from .dev_reload import enable_browser_reload

            enable_browser_reload(self.assets)
        self.mcp_endpoint = Endpoint(service, auth, dispatch, synthetic)
        self.limiter = None
        self.closing = None
        self.background = []
        storage = getattr(service, "storage", None)
        self.notifier = Notifier(storage) if storage is not None else None
        self.streams = {}

    # Lifecycle

    @asynccontextmanager
    async def lifespan(self, app):
        self.limiter = anyio.CapacityLimiter(self.limits.threads)
        self.closing = asyncio.Event()
        starts = list(self.background)
        previous_waiter = previous_waits = None
        if self.notifier is not None:
            starts.insert(0, lambda api: api.notifier.run())
            previous_waiter = self.service.events_waiter
            self.service.events_waiter = self.notifier
            previous_waits = self.service.waits
            self.service.waits = self.waits()
        tasks = [asyncio.create_task(start(self)) for start in starts]
        try:
            yield
        finally:
            if self.notifier is not None:
                self.service.events_waiter = previous_waiter
                self.service.waits = previous_waits
            self.closing.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def close(self):
        if self.closing is not None:
            self.closing.set()
        if self.workspace_router is not None:
            self.workspace_router.close()

    def waits(self):
        """Limits on requests that hold a thread while they wait. Half the
        threads stay free for other requests, and one actor's waits don't
        fill its MCP slots."""
        return Waits(
            min(self.limits.streams_per_actor, CONCURRENCY - 1),
            self.limits.threads // 2,
        )

    async def run(self, function, *args):
        return await anyio.to_thread.run_sync(function, *args, limiter=self.limiter)

    def application(self):
        app = Starlette(
            routes=[
                Route(MCP_PATH, self.mcp, methods=ANY_METHOD),
                Route("/events/stream", self.event_stream, methods=["GET"]),
                Route("/hooks/{trigger_id}", self.hook, methods=ANY_METHOD),
                Route("/hooks/{recipe}/{declaration}", self.hook, methods=ANY_METHOD),
                Route("/{path:path}", self.main, methods=ANY_METHOD),
            ],
            middleware=[Middleware(Linger, seconds=self.limits.keepalive_seconds)],
            lifespan=self.lifespan,
        )
        if self.workspace_router is not None:
            self.workspace_router.app = app
            return self.workspace_router
        return app

    # Requests

    def ip(self, request):
        return self.auth.client_ip(
            request.client.host if request.client else "",
            request.headers.getlist("X-Forwarded-For"),
        )

    async def body(self, request, cap):
        try:
            return await receive_body(request, cap, self.limits.read_seconds)
        except ClientDisconnect:
            return Body(problem=ValueError("Client disconnected"))

    async def main(self, request):
        method, path = request.method, request.scope.get("raw_path", b"").decode(
            "latin-1"
        )
        secret_rotation = method == "PUT" and re.fullmatch(r"/workspace/secrets/[^/]+", path)
        if method not in METHODS and not secret_rotation:
            return json_reply(
                405, {"error": "method_not_allowed"}, [("Allow", ", ".join(METHODS))]
            )
        if method == "GET":
            reply = self.console(path, request.headers)
            if reply is not None:
                return reply
        try:
            body = await self.body(request, self.limits.body)
        except BodyTimeout:
            return failure("REQUEST_TIMEOUT", 2, 408, [("Connection", "close")])
        closing = [("Connection", "close")] if body.problem else []
        reply = await self.run(
            self.respond, method, path, target(request.scope), request, body
        )
        if closing:
            reply.raw_headers += encode_headers(closing)
        return reply

    def respond(self, method, path, target_text, request, body):
        if method == "GET" and path == "/connections/oauth/callback":
            return self.sign_in_callback(target_text)
        reply = self.oauth(method, path, target_text, request, body)
        if reply is not None:
            return reply
        return self.operation(method, target_text, path, request, body)

    def sign_in_callback(self, target_text):
        """A provider returns the administrator's browser here. The console
        tab that started the sign-in finishes it with its own session, so
        hand the answer to the console in the fragment, which browsers
        never send to a server."""
        from urllib.parse import parse_qs, urlencode

        values = parse_qs(target_text.partition("?")[2], keep_blank_values=True)
        kept = {
            key: values[key][0]
            for key in ("code", "state", "error", "iss")
            if len(values.get(key, [])) == 1 and len(values[key][0]) <= 2048
        }
        return Reply(
            302,
            b"",
            "text/plain",
            [
                (
                    "Location",
                    "../../ui/index.html#/connections/callback?" + urlencode(kept),
                ),
                ("Cache-Control", "no-store"),
            ],
        )

    def console(self, path, headers):
        """Serve the console without credentials. None for API paths."""
        if path in ("/", CONSOLE_PATH.rstrip("/")):
            # Relative, so the redirect also works behind a path prefix.
            return Reply(302, b"", "text/plain", [("Location", "ui/")])
        if path.startswith(CONSOLE_PATH):
            asset = self.assets.get(path[len(CONSOLE_PATH) :] or "index.html")
        elif path == "/favicon.ico":
            asset = None
        else:
            return None
        if asset is None:
            missing = envelope(diagnostics=[{"code": "NOT_FOUND"}], ok=False)
            return json_reply(404, missing)
        data, content_type, tag = asset
        if path == CONSOLE_PATH + "diagram-frame.html":
            # The sandbox can be embedded only by this console's origin.
            headers = tuple(
                (name, "SAMEORIGIN" if name == "X-Frame-Options" else value)
                for name, value in SECURITY_HEADERS
            )
            return Reply(
                200, data, content_type,
                [("Content-Security-Policy", DIAGRAM_POLICY), ("Cache-Control", "no-store")],
                security_headers=headers,
            )
        security_headers = SECURITY_HEADERS
        if path in {
            CONSOLE_PATH + name
            for name in ("diagram-frame.css", "diagram-frame.js", "mermaid-11-15-0.js")
        }:
            # The sandbox has an opaque origin. These public, static assets
            # must be loadable from it without granting access to the console.
            security_headers = tuple(
                (name, "cross-origin" if name == "Cross-Origin-Resource-Policy" else value)
                for name, value in SECURITY_HEADERS
            )
        cached = [
            ("Content-Security-Policy", CONSOLE_POLICY),
            ("Cache-Control", "no-cache"),
            ("ETag", tag),
        ]
        if self.dev_reload and path in {
            CONSOLE_PATH, CONSOLE_PATH + "index.html",
            CONSOLE_PATH + "dev-reload.js", CONSOLE_PATH + "dev-version.json",
        }:
            # The document and reload version must come from the same API
            # instance after a restart. Never revalidate them as cached assets.
            return Reply(200, data, content_type, [
                ("Content-Security-Policy", CONSOLE_POLICY), ("Cache-Control", "no-store"),
            ], security_headers=security_headers)
        match = headers.get("If-None-Match", "")
        if tag in (value.strip() for value in match.split(",")):
            return Reply(304, b"", None, cached, security_headers=security_headers)
        return Reply(200, data, content_type, cached, security_headers=security_headers)

    def oauth(self, method, path, target_text, request, body):
        """The OAuth 2.1 authorization server and its metadata. None for
        other paths."""
        auth = self.auth
        try:
            if (
                path
                in (
                    "/.well-known/oauth-protected-resource",
                    "/.well-known/oauth-protected-resource" + MCP_PATH,
                )
                and method == "GET"
            ):
                return json_reply(200, auth.protected_resource())
            if path == "/.well-known/oauth-authorization-server" and method == "GET":
                return json_reply(200, auth.authorization_server())
            if path == "/oauth/authorize" and method == "GET":
                query = target_text.partition("?")[2]
                location, problem = auth.authorize(query, self.ip(request))
                if problem:
                    raise problem
                return Reply(
                    302,
                    b"",
                    "text/plain",
                    [("Location", location), ("Cache-Control", "no-store")],
                )
            if path == "/oauth/register" and method == "POST":
                try:
                    metadata = parse_json(body())
                except (Diagnostic, ValueError):
                    raise OAuthError(
                        "invalid_client_metadata", status=body.status
                    ) from None
                return json_reply(201, auth.register(metadata, self.ip(request)))
            if path in ("/oauth/token", "/oauth/revoke") and method == "POST":
                try:
                    form = form_fields(body())
                except (Diagnostic, ValueError):
                    raise OAuthError("invalid_request", status=body.status) from None
                authorization = request.headers.get("Authorization", "")
                if path == "/oauth/token":
                    return json_reply(
                        200,
                        auth.token(form, authorization, self.ip(request)),
                        [("Pragma", "no-cache")],
                    )
                return json_reply(200, auth.revoke(form, authorization))
            if path == "/oauth/client-metadata.json" and method == "GET":
                remotes = getattr(self.service, "remotes", None)
                if remotes is None or not remotes.public_url:
                    return json_reply(404, {"error": "not_found"})
                return json_reply(
                    200, remotes.client_metadata(), [("Cache-Control", "max-age=300")]
                )
            if path.startswith(("/.well-known/", "/oauth/")) and not path.startswith(
                "/oauth/requests/"
            ):
                return json_reply(404, {"error": "not_found"})
            return None
        except OAuthError as exc:
            headers = [("Retry-After", "60")] if exc.status == 429 else []
            if exc.status == 401:
                headers.append(("WWW-Authenticate", 'Basic realm="orcheo"'))
            return json_reply(exc.status, exc.body(), headers)
        except Diagnostic as exc:
            return json_reply(
                409 if exc.exit_code == 3 else 400,
                {"error": "server_error", "error_description": exc.data["code"]},
            )
        except Exception:
            return json_reply(500, {"error": "server_error"})

    def count_refused_token(self, ip, exc):
        """Count a refused token against its address. A recognized token that
        only lacks a permission isn't one."""
        if exc.data["code"] == "ACCESS_DENIED" and not isinstance(exc, PermissionDenied):
            self.auth.note_denial(ip)

    def schema_needs_migration(self):
        """Check the schema version after a missing table or column error."""
        from .storage import SCHEMA_VERSION

        try:
            with self.service.storage.connect() as conn:
                exists = conn.execute(
                    "SELECT to_regclass('schema_migrations') IS NOT NULL AS present"
                ).fetchone()["present"]
                if not exists:
                    return True
                version = conn.execute(
                    "SELECT max(version) AS version FROM schema_migrations"
                ).fetchone()["version"]
                return version is None or version < SCHEMA_VERSION
        except Exception:
            return False

    def operation(self, method, target_text, path, request, body):
        headers = []
        ip = self.ip(request)
        try:
            authorization = request.headers.get("Authorization", "")
            token = authorization[7:] if authorization.startswith("Bearer ") else None
            self.auth.check_denials(ip)
            data = body()
            parsed = parse_json(data) if data else {}
            if path.startswith(("/auth/", "/oauth/requests/")):
                data = sign_in(
                    self.auth, method, target_text, parsed, token, self.ip(request)
                )
            elif not token:
                raise Diagnostic("ACCESS_DENIED", exit_code=3)
            else:
                self.service.record_key_use(token)
                data = dispatch(
                    self.service,
                    method,
                    target_text,
                    parsed,
                    token,
                    self.synthetic,
                    self.auth,
                )
            response = envelope(data)
            status = 200
        except Diagnostic as exc:
            response = {
                **envelope(diagnostics=[exc.data], ok=False),
                "exitCode": exc.exit_code,
            }
            status = 409 if exc.exit_code == 3 else 400 if exc.exit_code == 2 else 500
            if exc is body.problem:
                status = body.status
            self.count_refused_token(ip, exc)
            if exc.data["code"] == "RATE_LIMITED":
                status = 429
                headers.append(("Retry-After", str(exc.data["retryAfter"])))
            if exc.data["code"] == "STREAM_LIMIT":
                status = 429
                headers.append(("Retry-After", "5"))
            if exc.data["code"] == "SERVICE_BUSY":
                status = 503
                headers.append(("Retry-After", "5"))
        except (KeyError, TypeError, ValueError):
            response = {
                **envelope(diagnostics=[{"code": "INVALID_REQUEST"}], ok=False),
                "exitCode": 2,
            }
            status = 400
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            code = "SCHEMA_MIGRATION_REQUIRED" if self.schema_needs_migration() else "OPERATIONAL_FAILURE"
            response = {**envelope(diagnostics=[{"code": code}], ok=False), "exitCode": 1}
            status = 500
        except Exception:
            response = {
                **envelope(diagnostics=[{"code": "OPERATIONAL_FAILURE"}], ok=False),
                "exitCode": 1,
            }
            status = 500
        return json_reply(status, response, headers)

    async def hook(self, request):
        """A webhook delivery. Failed authentication counts toward the
        address's denial limit."""
        if request.method != "POST":
            return json_reply(405, {"error": "method_not_allowed"}, [("Allow", "POST")])
        ip = self.ip(request)
        try:
            self.auth.check_denials(ip)
        except Diagnostic as exc:
            return json_reply(
                429,
                {"error": "rate_limited"},
                [("Retry-After", str(exc.data["retryAfter"]))],
            )
        try:
            body = await self.body(request, self.limits.body)
        except BodyTimeout:
            return json_reply(408, {"error": "request_timeout"}, [("Connection", "close")])
        if body.problem:
            return json_reply(
                body.status, {"error": "invalid_delivery"}, [("Connection", "close")]
            )
        triggers = self.service.triggers
        try:
            if "trigger_id" in request.path_params:
                status, firing = await self.run(
                    triggers.deliver, request.path_params["trigger_id"],
                    request.headers, body(),
                )
            else:
                status, firing = await self.run(
                    triggers.deliver_named, request.path_params["recipe"],
                    request.path_params["declaration"], request.headers, body(),
                )
        except HookRefused as exc:
            self.auth.note_denial(ip)
            return json_reply(exc.status, {"error": exc.reason})
        except Exception:
            logger.exception("Webhook delivery failed")
            return json_reply(500, {"error": "server_error"})
        retry = firing.get("retryAfter", 60) if firing is not None else 60
        headers = [("Retry-After", str(retry))] if status in (429, 503) else []
        data = {}
        if firing is not None:
            data = {
                key: firing[key]
                for key in ("outcome", "code", "run", "delivery", "retryAfter")
                if firing.get(key) is not None
            }
        return json_reply(status, data, headers)

    async def mcp(self, request):
        try:
            body = await self.body(request, 2 * self.limits.body)
        except BodyTimeout:
            return json_reply(408, {"error": "request_timeout"}, [("Connection", "close")])
        generation = self.notifier.generation if self.notifier else None
        reply = await self.run(self.mcp_reply, request, body)
        if isinstance(reply, tuple):
            listen, _ = reply
            marker = None
            if EVENTS_URI in listen.honored.get("resourceSubscriptions", []):
                try:
                    marker = await self.run(self.service.event_notification_marker, listen.token)
                except Diagnostic as exc:
                    return json_reply(409, envelope(diagnostics=[exc.data], ok=False))
            return self.subscription(*reply, generation=generation, event_marker=marker)
        if body.problem:
            reply.raw_headers += encode_headers([("Connection", "close")])
        return reply

    # Streams

    def take_stream(self, actor):
        """Reserve a stream for actor, or return False at either limit.
        Runs on the event loop, so the counts need no lock."""
        total = sum(self.streams.values())
        if (
            total >= self.limits.streams
            or self.streams.get(actor, 0) >= self.limits.streams_per_actor
        ):
            return False
        self.streams[actor] = self.streams.get(actor, 0) + 1
        return True

    def release_stream(self, actor):
        self.streams[actor] -= 1
        if not self.streams[actor]:
            del self.streams[actor]

    async def pause(self, generation, timeout, disconnected):
        """Wait for new events, the client leaving or shutdown. True when
        events may have arrived."""
        waits = [
            asyncio.ensure_future(self.notifier.wait_async(generation, timeout)),
            asyncio.ensure_future(disconnected.wait()),
            asyncio.ensure_future(self.closing.wait()),
        ]
        done, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        return waits[0] in done and waits[0].result()

    def deadline(self):
        return asyncio.get_running_loop().time() + self.limits.stream_seconds

    def ended(self, deadline, disconnected):
        return (
            disconnected.is_set()
            or self.closing.is_set()
            or asyncio.get_running_loop().time() >= deadline
        )

    async def event_stream(self, request):
        """GET /events/stream: the events GET /events returns, as server-sent
        events, until the stream's lifetime ends. The client reconnects with
        its cursor in Last-Event-ID or `after`."""
        if self.notifier is None:
            return failure("UNKNOWN_API_OPERATION", 2, 400)
        ip = self.ip(request)
        authorization = request.headers.get("Authorization", "")
        token = authorization[7:] if authorization.startswith("Bearer ") else None
        try:
            self.auth.check_denials(ip)
            if not token:
                raise Diagnostic("ACCESS_DENIED", exit_code=3)
            from .api import query_params

            query = query_params(
                target(request.scope).partition("?")[2], {"after", "recipe"}
            )
            after = request.headers.get("Last-Event-ID") or query.get("after")
            recipe = query.get("recipe")
            caller = await self.run(self.service.identify, token)
            await self.run(self.service.record_key_use, token)
            # Taken before each read, so that an event committed after it
            # wakes the stream.
            seen = self.notifier.generation
            # The first page checks the cursor and read access.
            first = await self.run(
                self.service.list_events, token, after, recipe, 200, 0
            )
        except Diagnostic as exc:
            self.count_refused_token(ip, exc)
            status = 429 if exc.data["code"] == "RATE_LIMITED" else (
                409 if exc.exit_code == 3 else 400
            )
            headers = (
                [("Retry-After", str(exc.data["retryAfter"]))] if status == 429 else []
            )
            return json_reply(
                status,
                {**envelope(diagnostics=[exc.data], ok=False), "exitCode": exc.exit_code},
                headers,
            )
        except ValueError:
            return failure("INVALID_REQUEST", 2, 400)
        actor = caller["actor"]
        if not self.take_stream(actor):
            return failure("STREAM_LIMIT", 3, 429, [("Retry-After", "60")])

        async def chunks(disconnected):
            try:
                deadline = self.deadline()
                page, generation = first, seen
                yield b"retry: 2000\n\n"
                if not page["events"]:
                    # A client that asked for `latest` learns where it
                    # started, so reconnecting misses nothing.
                    yield f"id: {page['cursor']}\n\n".encode()
                while True:
                    for event in page["events"]:
                        yield sse(event, event["type"], event["cursor"])
                    cursor = page["cursor"]
                    if len(page["events"]) < 200:
                        while not self.ended(deadline, disconnected):
                            remaining = deadline - asyncio.get_running_loop().time()
                            if await self.pause(
                                generation,
                                min(KEEP_ALIVE_SECONDS, remaining),
                                disconnected,
                            ):
                                break
                            yield b": keep-alive\n\n"
                    if self.ended(deadline, disconnected):
                        return
                    generation = self.notifier.generation
                    try:
                        page = await self.run(
                            self.service.list_events, token, cursor, recipe, 200, 0
                        )
                    except Diagnostic as exc:
                        detail = {"code": exc.data["code"]}
                        if "cursor" in exc.data:
                            detail["cursor"] = exc.data["cursor"]
                        yield sse(detail, "error")
                        return
            finally:
                self.release_stream(actor)

        return Stream(chunks)

    def mcp_reply(self, request, body):
        ip = self.ip(request)
        try:
            self.auth.check_denials(ip)
        except Diagnostic as exc:
            retry = str(exc.data["retryAfter"])
            return json_reply(429, {"error": "rate_limited"}, [("Retry-After", retry)])
        try:
            status, _, value, headers = self.mcp_endpoint.respond(
                request.method, request.headers, body
            )
            if status == 401 and value.get("error") == "invalid_token":
                self.auth.note_denial(ip)
            if isinstance(value, Subscription):
                return value, self.mcp_endpoint

        except Diagnostic as exc:
            status, value, headers = (
                400 if exc.exit_code == 2 else 503,
                {"error": exc.data["code"]},
                [],
            )
            if exc is body.problem:
                status = body.status
        except Exception:
            status, value, headers = 500, {"error": "server_error"}, []
        return json_reply(status, value, headers)


    def subscription(self, listen, endpoint, *, generation, event_marker):
        """Answer subscriptions/listen with a stream: the acknowledgment, then
        at most one resource update a second while events arrive, then the
        request's result when the stream's lifetime ends."""
        meta = {SUBSCRIPTION_KEY: listen.id}
        if self.notifier is None or not self.take_stream(listen.actor):
            return json_reply(
                429,
                {
                    "jsonrpc": "2.0",
                    "id": listen.id,
                    "error": {"code": -32603, "message": "Too many open subscriptions"},
                },
                [("Retry-After", "60")],
            )

        def message(method, params):
            return sse({"jsonrpc": "2.0", "method": method, "params": params})

        # Taken before the acknowledgment, so that every event after it counts.
        subscribed = generation

        async def chunks(disconnected):
            nonlocal event_marker
            try:
                yield message(
                    "notifications/subscriptions/acknowledged",
                    {"_meta": meta, "notifications": listen.honored},
                )
                if listen.honored.get("resourceSubscriptions"):
                    deadline = self.deadline()
                    loop = asyncio.get_running_loop()
                    last = 0.0
                    generation = subscribed
                    while not self.ended(deadline, disconnected):
                        remaining = deadline - loop.time()
                        if not await self.pause(
                            generation, min(KEEP_ALIVE_SECONDS, remaining), disconnected
                        ):
                            if not self.ended(deadline, disconnected):
                                yield b": keep-alive\n\n"
                            continue
                        # Coalesce a burst into one update a second.
                        delay = last + 1 - loop.time()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        generation = self.notifier.generation
                        try:
                            caller = await self.run(
                                self.service.identify, listen.token
                            )
                        except Diagnostic:
                            break
                        if "read" not in caller["permissions"]:
                            break
                        last = loop.time()
                        wanted = listen.honored.get("resourceSubscriptions", [])
                        if EVENTS_URI in wanted:
                            try:
                                current = await self.run(
                                    self.service.event_notification_marker, listen.token
                                )
                            except Diagnostic:
                                break
                            if current != event_marker:
                                event_marker = current
                                if current is not None:
                                    yield message(
                                        "notifications/resources/updated",
                                        {"_meta": meta, "uri": EVENTS_URI},
                                    )
                        if REMINDERS_URI in wanted:
                            try:
                                marker = await self.run(self.service.reminders.marker, listen.token)
                            except Diagnostic:
                                break
                            if marker != listen.reminder_marker:
                                listen.reminder_marker = marker
                                yield message("notifications/resources/updated",
                                              {"_meta": meta, "uri": REMINDERS_URI})
                        if MAIL_ARRIVALS_URI in wanted:
                            try:
                                marker = await self.run(self.service.mail_arrivals.marker, listen.token)
                            except Diagnostic:
                                break
                            if marker != listen.mail_marker:
                                listen.mail_marker = marker
                                yield message("notifications/resources/updated",
                                              {"_meta": meta, "uri": MAIL_ARRIVALS_URI})
                if not disconnected.is_set():
                    yield sse(
                        {
                            "jsonrpc": "2.0",
                            "id": listen.id,
                            "result": {"resultType": "complete", "_meta": meta},
                        }
                    )
            finally:
                self.release_stream(listen.actor)

        return Stream(chunks)


class UvicornServer(uvicorn.Server):
    """Tells the application to end its streams as soon as shutdown begins,
    rather than after the graceful period."""

    def __init__(self, config, api):
        super().__init__(config)
        self.api = api

    async def shutdown(self, sockets=None):
        self.api.close()
        await super().shutdown(sockets=sockets)


def uvicorn_config(api, **options):
    protocol = type("Protocol", (GuardedProtocol,), {"limits": api.limits})
    return uvicorn.Config(
        api.application(),
        http=protocol,
        lifespan="on",
        proxy_headers=False,
        server_header=False,
        access_log=False,
        log_config=None,
        log_level="warning",
        timeout_keep_alive=api.limits.keepalive_seconds,
        timeout_graceful_shutdown=5,
        **options,
    )


class Server:
    """A bound server with the interface tests and the CLI use:
    serve_forever, shutdown and server_close."""

    def __init__(self, api, host, port):
        self.api = api
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.socket = socket.socket(family, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.socket.bind((host, port))
            self.socket.listen(2048)
        except OSError:
            self.socket.close()
            raise
        self.server_address = self.socket.getsockname()[:2]
        self.server_port = self.server_address[1]
        self.uvicorn = UvicornServer(uvicorn_config(api), api)
        self.stopped = threading.Event()
        self.started = False

    def serve_forever(self):
        self.started = True
        try:
            self.uvicorn.run(sockets=[self.socket])
        finally:
            self.stopped.set()

    def shutdown(self):
        self.api.close()
        self.uvicorn.should_exit = True
        if self.started:
            self.stopped.wait(timeout=15)

    def server_close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.shutdown()
        self.server_close()


def create_server(
    service, host="127.0.0.1", port=DEFAULT_API_PORT, synthetic=False, auth=None, limits=None,
    dev_reload=False,
):
    provisional = auth is None and port == 0 and "ORCHEO_PUBLIC_URL" not in os.environ
    auth = auth or Auth.from_env(service, host, port)
    api = API(service, auth, synthetic, limits or Limits.from_env(), dev_reload=dev_reload)
    if getattr(service, "shared_workspaces", False):
        from .workspace_router import WorkspaceRouter
        from .events import NotifierHub, SharedNotifier

        api.port = port
        hub = NotifierHub(service.storage.dsn)
        api.notifier = SharedNotifier(service.storage, hub)
        api.background.append(lambda _: hub.run())
        api.workspace_router = WorkspaceRouter(None, api, hub)
    server = Server(api, host, port)
    if provisional:
        auth.origin = f"http://{'localhost' if host in ('127.0.0.1', '::1') else host}:{server.server_port}"
        auth.issuer = auth.origin + auth.base_path
        auth.resource = auth.issuer + MCP_PATH
    api.port = server.server_port
    return server


def serve(service, host="127.0.0.1", port=DEFAULT_API_PORT, synthetic=False, dev_reload=False):
    with create_server(service, host, port, synthetic, dev_reload=dev_reload) as server:
        server.serve_forever()
