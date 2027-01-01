"""The MCP server over Streamable HTTP at the API's `/mcp` endpoint.

The endpoint is stateless: each POST carries one JSON-RPC message and gets
one JSON answer. The one exception is subscriptions/listen, whose answer is
an event stream that web.py serves. Agents authorize
with OAuth 2.1 (see auth.py), or send a grant token as the stdio server
does. Tools run in the API process and act as the caller, with only the
permissions the caller's grant and approved scopes allow.
"""

from __future__ import annotations

import threading
from collections import OrderedDict

from .core import MAX_BYTES, Diagnostic, parse_json
from .catalog import Catalog
from .mcp_server import (
    EVENTS_URI,
    REMINDERS_URI,
    MAIL_ARRIVALS_URI,
    INSTRUCTIONS,
    INVALID_PARAMS,
    INVALID_REQUEST,
    INTERNAL_ERROR,
    METHOD_NOT_FOUND,
    ProtocolError,
    LEGACY_VERSIONS,
    MODERN_VERSIONS,
    PARSE_ERROR,
    SUPPORTED_VERSIONS,
    Server,
    error,
    listing,
    valid_id,
)
from .service import MCPToken

MAX_BODY = 2 * MAX_BYTES
ACTORS = 64
JSON = "application/json"

LOCAL_TERMS = (
    "A handle lasts as long as this server\nprocess. Tools that reach the "
    "workspace act with the token in ORCHEO_TOKEN and\nonly its grant's "
    "permissions."
)
REMOTE_TERMS = (
    "The server keeps recent handles\nfor each actor in memory. Tools act as "
    "the person who authorized this client,\nwith only the scopes they approved."
)
assert LOCAL_TERMS in INSTRUCTIONS
REMOTE_INSTRUCTIONS = INSTRUCTIONS.replace(LOCAL_TERMS, REMOTE_TERMS)


class Subscription:
    """An accepted subscriptions/listen request: what web.py streams."""

    def __init__(self, id, actor, token, honored):
        self.id = id
        self.actor = actor
        self.token = token
        self.honored = honored
        self.reminder_marker = None
        self.mail_marker = None


def listen(server, message, caller, token, legacy):
    """Validate subscriptions/listen. Returns a Subscription, or an error
    response. Only events are offered, and only to callers with read
    access; the acknowledgment names what is honored."""
    id = message.get("id")
    if not valid_id(id):
        return error(None, INVALID_REQUEST, "Invalid request")
    params = message.get("params")
    if not isinstance(params, dict):
        return error(id, INVALID_PARAMS, "params must be an object")
    try:
        if not server.era(params, legacy):
            raise ProtocolError(METHOD_NOT_FOUND, "Method not found: subscriptions/listen")
    except ProtocolError as exc:
        return error(id, exc.code, exc.message, exc.data)
    wanted = params.get("notifications")
    if not isinstance(wanted, dict):
        return error(id, INVALID_PARAMS, "notifications must be an object")
    uris = wanted.get("resourceSubscriptions", [])
    if not isinstance(uris, list) or not all(isinstance(uri, str) for uri in uris):
        return error(id, INVALID_PARAMS, "resourceSubscriptions must list URIs")
    honored = {}
    if "read" in caller["permissions"]:
        allowed = [uri for uri in (EVENTS_URI, REMINDERS_URI, MAIL_ARRIVALS_URI) if uri in uris]
        if allowed:
            honored["resourceSubscriptions"] = allowed
    subscription = Subscription(id, caller["actor"], token, honored)
    if REMINDERS_URI in honored.get("resourceSubscriptions", []):
        try:
            subscription.reminder_marker = server.service.reminders.marker(token)
        except Diagnostic:
            return error(id, INTERNAL_ERROR, "Reminder resource unavailable")
    if MAIL_ARRIVALS_URI in honored.get("resourceSubscriptions", []):
        try:
            subscription.mail_marker = server.service.mail_arrivals.marker(token)
        except Diagnostic:
            return error(id, INTERNAL_ERROR, "Mail arrivals resource unavailable")
    return subscription


class RemoteServer(Server):
    """Tool state for one actor. Requests carry their own caller."""

    instructions = REMOTE_INSTRUCTIONS

    def __init__(self, service, dispatch, synthetic):
        super().__init__()
        self.service = service
        self.dispatch = dispatch
        self.synthetic = synthetic
        self.caller = threading.local()

    def api(self, method, path, body=None, *, timeout=120):
        return self.dispatch(
            self.service,
            method,
            path,
            {} if body is None else body,
            self.caller.token,
            self.synthetic,
        )

    def visible(self):
        return listing({"token", *self.caller.permissions})

    def lock(self, value):
        # A lock names the schemas its recipe is checked against, and this
        # process does the checking: a caller can't write one itself.
        if isinstance(value, dict) and not self.service.issued(value):
            raise Diagnostic("LOCK_NOT_ISSUED_BY_SERVICE")
        return super().lock(value)

    def waiting(self):
        # A wait here holds one of the API's threads.
        return self.service.waits.hold(self.caller.actor)

    def load_catalog(self):
        # The hosted server always reads the workspace's catalog.
        snapshot = self.api("GET", "/packages")
        return Catalog(snapshot["manifests"], snapshot["recommended"]), False


class Endpoint:
    def __init__(self, service, auth, dispatch, synthetic=False):
        self.service = service
        self.auth = auth
        self.dispatch = dispatch
        self.synthetic = synthetic
        self.servers = OrderedDict()
        self.guard = threading.Lock()

    def server(self, actor):
        with self.guard:
            server = self.servers.get(actor)
            if server is None:
                server = RemoteServer(self.service, self.dispatch, self.synthetic)
                self.servers[actor] = server
            self.servers.move_to_end(actor)
            while len(self.servers) > ACTORS:
                self.servers.popitem(last=False)
            return server

    def unauthorized(self, error=None):
        body = {"error": error or "invalid_token"}
        return (
            401,
            JSON,
            body,
            [("WWW-Authenticate", self.auth.challenge_header(error))],
        )

    def respond(self, method, headers, read_body):
        """Answer one request: (status, content type, JSON body or None,
        extra headers)."""
        origin = headers.get("Origin")
        if origin is not None and origin.lower() != self.auth.origin:
            # Browsers send Origin; refusing others blocks DNS rebinding.
            return 403, JSON, {"error": "forbidden_origin"}, []
        if method != "POST":
            return 405, JSON, {"error": "method_not_allowed"}, [("Allow", "POST")]
        authorization = headers.get("Authorization", "")
        if not authorization.startswith("Bearer ") or not authorization[7:]:
            return self.unauthorized(None)
        token = MCPToken(authorization[7:])
        try:
            caller = self.service.identify(token)
        except Diagnostic as exc:
            if exc.data["code"] == "ACCESS_DENIED":
                return self.unauthorized("invalid_token")
            raise
        self.service.record_key_use(token)
        version = headers.get("MCP-Protocol-Version")
        if version is not None and version not in SUPPORTED_VERSIONS:
            return (
                400,
                JSON,
                error(None, INVALID_REQUEST, f"Unsupported protocol version {version}"),
                [],
            )
        # Without the header, a client speaks the revision that predates it.
        legacy = None if version in MODERN_VERSIONS else version or LEGACY_VERSIONS[2]
        data = read_body(MAX_BODY)
        try:
            message = parse_json(data)
        except Exception:
            return 400, JSON, error(None, PARSE_ERROR, "Parse error"), []
        server = self.server(caller["actor"])
        server.caller.token = token
        server.caller.actor = caller["actor"]
        server.caller.permissions = caller["permissions"]
        if isinstance(message, dict) and message.get("method") == "subscriptions/listen":
            result = listen(server, message, caller, token, legacy)
            return 200, JSON, result, []
        id = message.get("id") if isinstance(message, dict) else None
        tracked = (
            isinstance(message, dict)
            and "method" in message
            and "id" in message
            and valid_id(id)
        )
        cancelled = threading.Event()
        if tracked:
            with server.guard:
                tracked = id not in server.inflight
                if tracked:
                    server.inflight[id] = cancelled
        try:
            with server.slots:
                response = server.process(message, cancelled, legacy)
        finally:
            if tracked:
                with server.guard:
                    server.inflight.pop(id, None)
        if response is None:
            return 202, JSON, None, []
        return 200, JSON, response, []
