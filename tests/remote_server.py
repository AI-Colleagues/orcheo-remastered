"""A synthetic remote MCP server and OAuth authorization server for tests.

It speaks Streamable HTTP in either the stateless 2026-07-28 revision or the
2025-11-25 session revision, refusing requests without that revision's
headers, signs clients in with OAuth (PKCE, dynamic
registration or a client ID metadata document, refresh-token rotation and
revocation) or a static token, and records every request so tests can show
what Orcheo sent and when. Faults are injected per tool.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

SUBSCRIPTION_KEY = "io.modelcontextprotocol/subscriptionId"
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"

DEFAULT_TOOLS = {
    "get_issue": {
        "name": "get_issue",
        "title": "Get issue",
        "description": "Read one issue by its key.",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string", "minLength": 1}},
            "required": ["key"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}, "title": {"type": "string"}},
            "required": ["key", "title"],
        },
        "annotations": {"readOnlyHint": True},
    },
    "search": {
        "name": "search",
        "description": "Search issues.\nReturns matching keys as JSON text.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True},
    },
    "create_issue": {
        "name": "create_issue",
        "description": "Create an issue in a team.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "team": {"$ref": "#/$defs/name"},
                "title": {"type": "string"},
            },
            "required": ["team", "title"],
            "$defs": {"name": {"type": "string", "minLength": 1}},
        },
    },
    "notes": {
        "name": "notes",
        "description": "Plain text notes.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
}


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def plain(value):
    """A header's value, decoded when it was sent as base64."""
    if value.startswith("=?base64?") and value.endswith("?="):
        return base64.b64decode(value[9:-2], validate=True).decode()
    return value


def mirrored(schema, args):
    """The `Mcp-Param` headers that a call to a tool with `schema` must have."""
    found = {}
    for name, declaration in schema.get("properties", {}).items():
        value = args.get(name) if isinstance(args, dict) else None
        if "x-mcp-header" in declaration and value is not None:
            key = "mcp-param-" + declaration["x-mcp-header"].lower()
            # A JSON number has one spelling: 7.0 is the integer 7.
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            found[key] = value if isinstance(value, str) else json.dumps(value)
        found.update(mirrored(declaration, value))
    return found


# Replies that never complete, though a byte arrives well within any socket
# timeout: the start of the reply, then what is repeated after it.
HEAD = b"HTTP/1.1 200 OK\r\n"
EVENTS = HEAD + b"Content-Type: text/event-stream\r\n"
TRICKLES = {
    "headers": (HEAD + b"X-Slow: ", b"a"),
    "json": (HEAD + b"Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n", b" "),
    "sse": (EVENTS + b"Connection: close\r\n\r\n", b": ping\n\n"),
    "chunked": (EVENTS + b"Transfer-Encoding: chunked\r\n\r\n", b"8\r\n: ping\n\n\r\n"),
}
TRICKLE_SECONDS = 6


class RemoteServer:
    def __init__(
        self,
        *,
        mode="modern",
        auth="none",
        static_token="static-remote-token",
        port=0,
        open_discovery=False,
    ):
        self.mode = mode
        self.auth = auth
        # Answer the handshake without sign-in, and everything else only with it.
        self.open_discovery = open_discovery
        self.static_token = static_token
        self.tools = copy.deepcopy(DEFAULT_TOOLS)
        self.page_size = 2
        self.faults = {}
        # By JSON-RPC method or GET path, a name in TRICKLES.
        self.trickles = {}
        self.closing = threading.Event()
        self.calls = []
        self.custom_results = {}
        self.requests = []
        self.issues = {}
        self.lock = threading.Lock()
        self.sessions = set()
        self.listeners = []
        self.subscriptions = True
        self.sse = False
        self.elicit = False
        self.clients = {}
        self.codes = {}
        self.access = {}
        self.refresh = {}
        self.revoked = []
        self.revoke_all = False
        self.access_seconds = 3600
        self.refresh_counter = 0
        self.refresh_delay = 0
        self.metadata_document = False
        self.also_register = False
        # A client registered by hand, as (id, secret), at a provider that
        # offers no way to register.
        self.hand_registered = None
        self.redirect = None
        self.on_call = None
        self.fail_refresh = False
        # A status the token endpoint answers refreshes with, as in an outage.
        self.refresh_outage = None
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self.handler())
        self.server.daemon_threads = True
        # Orcheo closes each connection after its answer.
        self.server.handle_error = lambda request, address: None
        self.port = self.server.server_port
        self.base = f"http://127.0.0.1:{self.port}"
        self.url = self.base + "/mcp"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.closing.set()
        for listener in list(self.listeners):
            listener["closed"].set()
        self.server.shutdown()
        self.server.server_close()

    # Test controls

    def change(self, name, **fields):
        with self.lock:
            self.tools[name] = {**self.tools[name], **fields}
        self.announce()

    def remove(self, name):
        with self.lock:
            self.tools.pop(name, None)
        self.announce()

    def announce(self):
        for listener in list(self.listeners):
            listener["queue"].append(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/tools/list_changed",
                    "params": {"_meta": {SUBSCRIPTION_KEY: listener["id"]}},
                }
            )
            listener["wake"].set()

    def expire_tokens(self):
        with self.lock:
            for token in self.access.values():
                token["expires"] = 0

    def mcp_requests(self, method=None):
        return [
            r
            for r in self.requests
            if r["path"].startswith("/mcp")
            and (method is None or (r.get("body") or {}).get("method") == method)
        ]

    def secrets_seen(self):
        values = set(self.access) | set(self.refresh) | {self.static_token}
        if self.hand_registered:
            values.add(self.hand_registered[1])
        return {value for value in values if value}

    # OAuth

    def authorized(self, header):
        if self.auth == "none":
            return True
        if not header.startswith("Bearer "):
            return False
        token = header[7:]
        if self.auth == "token":
            return token == self.static_token
        record = self.access.get(token)
        return bool(record and record["expires"] > time.time())

    def issue(self, client, scope, resource):
        access = "acc-" + secrets.token_hex(12)
        refresh = "ref-" + secrets.token_hex(12)
        self.access[access] = {
            "expires": time.time() + self.access_seconds,
            "client": client,
            "resource": resource,
        }
        self.refresh[refresh] = {"client": client, "resource": resource, "scope": scope}
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": self.access_seconds,
            "refresh_token": refresh,
            "scope": scope,
        }

    def handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, status, body=None, headers=(), content="application/json"):
                data = b"" if body is None else (
                    body if isinstance(body, bytes) else json.dumps(body).encode()
                )
                self.send_response(status)
                if data or status not in (202, 204, 302):
                    self.send_header("Content-Type", content)
                self.send_header("Content-Length", str(len(data)))
                for key, value in headers:
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def trickle(self, kind):
                start, again = TRICKLES[kind]
                end = time.monotonic() + TRICKLE_SECONDS
                try:
                    self.wfile.write(start)
                    while time.monotonic() < end and not outer.closing.is_set():
                        self.wfile.write(again)
                        self.wfile.flush()
                        time.sleep(0.02)
                except OSError:
                    pass
                self.close_connection = True

            def read_body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def record(self, body):
                entry = {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "raw": body,
                }
                try:
                    entry["body"] = json.loads(body) if body else None
                except ValueError:
                    entry["body"] = None
                outer.requests.append(entry)
                return entry

            def do_GET(self):
                self.record(b"")
                path = urlsplit(self.path).path
                if path in outer.trickles:
                    return self.trickle(outer.trickles[path])
                if path.startswith("/.well-known/oauth-protected-resource"):
                    if outer.auth != "oauth":
                        return self.reply(404, {"error": "not_found"})
                    return self.reply(
                        200,
                        {
                            "resource": outer.url,
                            "authorization_servers": [outer.base + "/as"],
                            "scopes_supported": ["issues"],
                        },
                    )
                if path in (
                    "/.well-known/oauth-authorization-server/as",
                    "/as/.well-known/oauth-authorization-server",
                ):
                    metadata = {
                        "issuer": outer.base + "/as",
                        "authorization_endpoint": outer.base + "/as/authorize",
                        "token_endpoint": outer.base + "/as/token",
                        "revocation_endpoint": outer.base + "/as/revoke",
                        "code_challenge_methods_supported": ["S256"],
                        "response_types_supported": ["code"],
                        "grant_types_supported": ["authorization_code", "refresh_token"],
                    }
                    if outer.hand_registered:
                        pass
                    elif outer.metadata_document:
                        metadata["client_id_metadata_document_supported"] = True
                        if outer.also_register:
                            metadata["registration_endpoint"] = outer.base + "/as/register"
                    else:
                        metadata["registration_endpoint"] = outer.base + "/as/register"
                    return self.reply(200, metadata)
                if path == "/as/authorize":
                    query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                    client = query.get("client_id")
                    registered = outer.hand_registered and client == outer.hand_registered[0]
                    if (
                        not registered
                        and client not in outer.clients
                        and not client.startswith("http")
                    ):
                        return self.reply(400, {"error": "invalid_client"})
                    if (
                        query.get("response_type") != "code"
                        or query.get("code_challenge_method") != "S256"
                        or query.get("resource") != outer.url
                    ):
                        return self.reply(400, {"error": "invalid_request"})
                    code = "code-" + secrets.token_hex(8)
                    outer.codes[code] = query
                    location = query["redirect_uri"] + "?" + urlencode(
                        {"code": code, "state": query["state"]}
                    )
                    return self.reply(302, headers=[("Location", location)])
                if path == "/mcp":
                    return self.reply(405, {"error": "method_not_allowed"})
                return self.reply(404, {"error": "not_found"})

            def do_DELETE(self):
                self.record(b"")
                outer.sessions.discard(self.headers.get("Mcp-Session-Id"))
                return self.reply(204)

            def do_POST(self):
                body = self.read_body()
                entry = self.record(body)
                path = urlsplit(self.path).path
                if path.startswith("/as/"):
                    return self.oauth(path, body)
                if path not in ("/mcp", "/mcp-moved"):
                    return self.reply(404, {"error": "not_found"})
                if outer.redirect and self.path == "/mcp":
                    return self.reply(307, headers=[("Location", outer.redirect)])
                handshake = outer.open_discovery and (entry["body"] or {}).get("method") in (
                    "server/discover",
                    "initialize",
                    "notifications/initialized",
                )
                if not handshake and not outer.authorized(
                    self.headers.get("Authorization", "")
                ):
                    challenge = "Bearer"
                    if outer.auth == "oauth":
                        challenge += (
                            f' resource_metadata="{outer.base}/.well-known/'
                            'oauth-protected-resource/mcp", scope="issues"'
                        )
                    return self.reply(
                        401, {"error": "unauthorized"}, [("WWW-Authenticate", challenge)]
                    )
                message = entry["body"]
                if not isinstance(message, dict):
                    return self.reply(400, {"error": "invalid"})
                method = message.get("method")
                if outer.mode == "modern" and method != "initialize":
                    if self.mismatch(message):
                        return self.reply(
                            400,
                            {
                                "jsonrpc": "2.0",
                                "id": message.get("id"),
                                "error": {"code": -32020, "message": "Header mismatch"},
                            },
                        )
                elif self.headers.get("MCP-Protocol-Version") not in (None, "2025-11-25"):
                    return self.reply(400, {"error": "unsupported protocol version"})
                if "method" not in message:
                    return self.reply(202)
                if method in outer.trickles:
                    return self.trickle(outer.trickles[method])
                if outer.mode == "legacy":
                    if method == "initialize":
                        session = secrets.token_hex(8)
                        outer.sessions.add(session)
                        return self.answer(
                            message,
                            {
                                "protocolVersion": "2025-11-25",
                                "capabilities": {"tools": {"listChanged": True}},
                                "serverInfo": {"name": "synthetic", "version": "1"},
                            },
                            [("Mcp-Session-Id", session)],
                        )
                    if self.headers.get("Mcp-Session-Id") not in outer.sessions:
                        return self.reply(400, {"error": "session required"})
                    if "id" not in message:
                        return self.reply(202)
                else:
                    if method == "initialize":
                        return self.error(message, -32601, "Method not found")
                    if "id" not in message:
                        return self.reply(202)
                    meta = (message.get("params") or {}).get("_meta") or {}
                    if method != "server/discover" and meta.get(VERSION_KEY) != "2026-07-28":
                        return self.error(message, -32602, "Missing version")
                if method == "server/discover":
                    if outer.mode == "legacy":
                        return self.error(message, -32601, "Method not found")
                    return self.answer(
                        message,
                        {
                            "supportedVersions": ["2026-07-28"],
                            "capabilities": {
                                "tools": {"listChanged": outer.subscriptions}
                            },
                            "_meta": {
                                "io.modelcontextprotocol/serverInfo": {
                                    "name": "synthetic-tracker",
                                    "version": "1",
                                }
                            },
                        },
                    )
                if method == "subscriptions/listen":
                    return self.listen(message)
                if method == "tools/list":
                    return self.list_tools(message)
                if method == "tools/call":
                    return self.call(message)
                return self.error(message, -32601, "Method not found")

            def mismatch(self, message):
                """Whether a 2026-07-28 request's headers are missing, or say
                other than its body does."""
                accept = self.headers.get("Accept", "")
                if "application/json" not in accept or "text/event-stream" not in accept:
                    return True
                if self.headers.get("MCP-Protocol-Version") != "2026-07-28":
                    return True
                method = message.get("method")
                params = message.get("params") or {}
                expected = {}
                if method is not None:
                    expected["mcp-method"] = method
                if method == "tools/call":
                    expected["mcp-name"] = params.get("name")
                    tool = outer.tools.get(params.get("name"), {})
                    expected.update(
                        mirrored(tool.get("inputSchema", {}), params.get("arguments"))
                    )
                sent = {
                    key.lower(): plain(value)
                    for key, value in self.headers.items()
                    if key.lower().startswith(("mcp-method", "mcp-name", "mcp-param-"))
                }
                return sent != expected

            def answer(self, message, result, headers=()):
                if outer.mode == "modern":
                    result = {"resultType": "complete", **result}
                reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
                if outer.sse:
                    return self.stream([reply], headers)
                return self.reply(200, reply, headers)

            def error(self, message, code, text):
                return self.reply(
                    200,
                    {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": code, "message": text}},
                )

            def stream(self, messages, headers=()):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                for key, value in headers:
                    self.send_header(key, value)
                self.end_headers()
                for item in messages:
                    self.wfile.write(b"data: " + json.dumps(item).encode() + b"\n\n")
                    self.wfile.flush()
                self.close_connection = True

            def list_tools(self, message):
                params = message.get("params") or {}
                with outer.lock:
                    tools = [copy.deepcopy(outer.tools[k]) for k in sorted(outer.tools)]
                start = int(params.get("cursor") or 0)
                page = tools[start : start + outer.page_size]
                result = {"tools": page}
                if start + outer.page_size < len(tools):
                    result["nextCursor"] = str(start + outer.page_size)
                return self.answer(message, result)

            def call(self, message):
                params = message.get("params") or {}
                name = params.get("name")
                args = params.get("arguments") or {}
                outer.calls.append({"name": name, "arguments": args})
                if outer.on_call:
                    outer.on_call(name)
                fault = outer.faults.get(name)
                if fault == "drop":
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                if fault == "delay":
                    time.sleep(3)
                    return self.reply(500, {"error": "late"})
                if fault == "unauthorized":
                    return self.reply(401, {"error": "unauthorized"}, [("WWW-Authenticate", "Bearer")])
                if fault == "error" or name not in outer.tools:
                    return self.answer(
                        message,
                        {"content": [{"type": "text", "text": "failed"}], "isError": True},
                    )
                if name in outer.custom_results:
                    value = outer.custom_results[name](args)
                    result = {"content": [{"type": "text", "text": json.dumps(value)}]}
                elif name == "get_issue":
                    key = args["key"]
                    result = {
                        "content": [{"type": "text", "text": json.dumps({"key": key, "title": "Fix it"})}],
                        "structuredContent": {"key": key, "title": "Fix it"},
                    }
                elif name == "search":
                    result = {"content": [{"type": "text", "text": json.dumps({"keys": ["ENG-1"], "count": 1})}]}
                elif name == "create_issue":
                    key = f"ENG-{len(outer.issues) + 1}"
                    outer.issues[key] = args
                    result = {"content": [{"type": "text", "text": json.dumps({"id": key, "url": f"https://tracker.test/{key}"})}]}
                elif name == "notes":
                    result = {
                        "content": [
                            {"type": "text", "text": "first"},
                            {"type": "image", "data": "AA==", "mimeType": "image/png"},
                            {"type": "text", "text": "second"},
                        ]
                    }
                else:
                    result = {"content": [{"type": "text", "text": "plain words"}]}
                if outer.elicit:
                    request = {
                        "jsonrpc": "2.0",
                        "id": "elicit-1",
                        "method": "elicitation/create",
                        "params": {"message": "Confirm?", "requestedSchema": {"type": "object"}},
                    }
                    reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
                    if outer.mode == "modern":
                        reply["result"] = {"resultType": "complete", **result}
                    return self.stream([request, reply])
                return self.answer(message, result)

            def listen(self, message):
                listener = {
                    "id": message["id"],
                    "queue": [],
                    "wake": threading.Event(),
                    "closed": threading.Event(),
                }
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                wanted = ((message.get("params") or {}).get("notifications")) or {}
                honored = {"toolsListChanged": True} if wanted.get("toolsListChanged") else {}
                ack = {
                    "jsonrpc": "2.0",
                    "method": "notifications/subscriptions/acknowledged",
                    "params": {"_meta": {SUBSCRIPTION_KEY: message["id"]}, "notifications": honored},
                }
                try:
                    self.wfile.write(b"data: " + json.dumps(ack).encode() + b"\n\n")
                    self.wfile.flush()
                    outer.listeners.append(listener)
                    while not listener["closed"].is_set():
                        listener["wake"].wait(0.2)
                        listener["wake"].clear()
                        while listener["queue"]:
                            item = listener["queue"].pop(0)
                            self.wfile.write(b"data: " + json.dumps(item).encode() + b"\n\n")
                            self.wfile.flush()
                except OSError:
                    pass
                finally:
                    if listener in outer.listeners:
                        outer.listeners.remove(listener)
                    self.close_connection = True

            def oauth(self, path, body):
                form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
                if path == "/as/register":
                    metadata = json.loads(body)
                    client = "client-" + secrets.token_hex(6)
                    outer.clients[client] = metadata
                    return self.reply(201, {"client_id": client, **metadata})
                if path == "/as/revoke":
                    outer.revoked.append(form.get("token"))
                    if outer.revoke_all:
                        outer.refresh.clear()
                        outer.access.clear()
                    else:
                        outer.refresh.pop(form.get("token"), None)
                        outer.access.pop(form.get("token"), None)
                    return self.reply(200, {})
                if path != "/as/token":
                    return self.reply(404, {"error": "not_found"})
                grant = form.get("grant_type")
                if outer.hand_registered and (
                    (form.get("client_id"), form.get("client_secret")) != outer.hand_registered
                ):
                    return self.reply(401, {"error": "invalid_client"})
                if grant == "authorization_code":
                    request = outer.codes.pop(form.get("code"), None)
                    if (
                        not request
                        or b64(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
                        != request["code_challenge"]
                        or form.get("redirect_uri") != request["redirect_uri"]
                        or form.get("client_id") != request["client_id"]
                        or form.get("resource") != outer.url
                    ):
                        return self.reply(400, {"error": "invalid_grant"})
                    return self.reply(
                        200, outer.issue(request["client_id"], request.get("scope"), outer.url)
                    )
                if grant == "refresh_token":
                    if outer.refresh_delay:
                        time.sleep(outer.refresh_delay)
                    if outer.refresh_outage:
                        with outer.lock:
                            outer.refresh_counter += 1
                        return self.reply(outer.refresh_outage, {"error": "temporarily_unavailable"})
                    with outer.lock:
                        outer.refresh_counter += 1
                        record = outer.refresh.pop(form.get("refresh_token"), None)
                    if outer.fail_refresh or not record or form.get("resource") != outer.url:
                        return self.reply(400, {"error": "invalid_grant"})
                    return self.reply(200, outer.issue(record["client"], record["scope"], outer.url))
                return self.reply(400, {"error": "unsupported_grant_type"})

        return Handler
