"""Private loopback HTTP API, its browser console and its MCP endpoint.

The client and service exchange versioned JSON. The console is a static,
dependency-free page served from the installed package. It sends a bearer
token with every API request: an operator-issued grant token, as the CLI
does, or a session token from signing in with an emailed code. Agents reach
the MCP server at /mcp and authorize with OAuth 2.1 (see auth.py).
"""

from __future__ import annotations

import hashlib
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, unquote, urlsplit

from .auth import MCP_PATH, Auth, OAuthError, form_fields
from .compatibility import runtime_check
from .core import Diagnostic, MAX_BYTES, canonical, envelope, parse_json
from .worker import execution_slot

CONSOLE_PATH = "/ui/"
CONSOLE_TYPES = {
    "html": "text/html; charset=utf-8",
    "js": "text/javascript; charset=utf-8",
    "css": "text/css; charset=utf-8",
    "svg": "image/svg+xml",
}
SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)
CONSOLE_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
API_POLICY = "default-src 'none'; frame-ancestors 'none'; sandbox"


def console_assets():
    """Load the allowlisted console files. Request paths never reach the disk.

    Each asset maps to its bytes, content type and strong entity tag.
    """
    assets = {}
    for entry in files("orcheo").joinpath("console").iterdir():
        match = re.fullmatch(r"[a-z0-9][a-z0-9-]*\.(html|js|css|svg)", entry.name)
        if match and entry.is_file():
            data = entry.read_bytes()
            tag = '"' + hashlib.sha256(data).hexdigest()[:32] + '"'
            assets[entry.name] = (data, CONSOLE_TYPES[match[1]], tag)
    return assets


def query_params(query, allowed):
    values = parse_qs(query, keep_blank_values=True)
    if set(values) - allowed or any(len(value) != 1 for value in values.values()):
        raise ValueError("Unsupported query parameter")
    return {key: value[0] for key, value in values.items()}


def count(value, default):
    if value is None:
        return default
    if not re.fullmatch(r"[0-9]{1,4}", value):
        raise ValueError("Invalid count")
    return int(value)


def fields(body):
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object")
    return body


def dispatch(service, method, path, body, token, synthetic=False):
    url = urlsplit(path)
    parts = [unquote(part) for part in url.path.split("/") if part]
    if parts == ["packages"]:
        if method == "POST":
            return service.register_package(
                token, body["manifest"], body.get("recommend", False)
            )
        if method == "GET":
            with service.storage.transaction() as (conn, _, _):
                service.authorize(conn, token, "read")
                catalog = service.catalog(conn)
                return {
                    "manifests": list(catalog.manifests.values()),
                    "recommended": catalog.recommended,
                }
    if parts == ["connections", "new-id"] and method == "GET":
        from .core import new_id

        with service.storage.transaction() as (conn, state, _):
            service.authorize(conn, token, "administer")
            return {"id": "conn_" + state["committed"]["epoch"] + "_" + new_id()}
    if parts == ["connections"]:
        if method == "GET":
            return service.connections(token)
        if method == "POST":
            return service.connections_apply(
                token,
                body["connections"],
                body.get("dryRun", False),
                body.get("acceptImpact"),
            )
    if parts == ["recipes"] and method == "GET":
        return service.recipes(token)
    if parts and parts[0] == "recipes" and len(parts) >= 3:
        recipe = parts[1]
        if parts[2:] == ["resolve"] and method == "POST":
            return service.resolve(
                token,
                recipe,
                body["source"],
                body["base"],
                body.get("refresh"),
                body.get("refreshPolicies", False),
            )
        if parts[2:] == ["revisions"]:
            if method == "GET":
                return service.history(token, recipe)
            if method == "POST":
                return service.publish(
                    token,
                    recipe,
                    body["source"],
                    body["base"],
                    body["lock"],
                    body.get("accepted"),
                    body["fixtures"],
                    body["planDigest"],
                )
        if len(parts) == 4 and parts[2] == "revisions" and method == "GET":
            return service.get_revision(token, recipe, parts[3])
        if (
            len(parts) == 5
            and parts[2] == "revisions"
            and parts[4] == "preview"
            and method == "POST"
        ):
            return service.preview_revision(
                token, recipe, parts[3], fields(body).get("inputs")
            )
    if parts == ["workspace"] and method == "GET":
        return service.workspace_status(token)
    if parts == ["workspace", "epoch"] and method == "GET":
        return service.epoch(token)
    if parts in (["workspace", "pause"], ["workspace", "resume"]) and method == "POST":
        return service.storage.pause(
            lambda conn: service.authorize(conn, token, "administer"),
            parts[1] == "pause",
        )
    if parts == ["workspace", "acknowledge-loss"] and method == "POST":
        with execution_slot(service.storage, synthetic=synthetic):
            return service.storage.acknowledge_loss(
                lambda conn: service.authorize(conn, token, "administer"),
                body["reason"],
            )
    if parts == ["runtime", "check"] and method == "POST":
        return runtime_check(service, token, synthetic=synthetic)
    if (
        len(parts) == 3
        and parts[0] == "servers"
        and parts[2] == "approve"
        and method == "POST"
    ):
        return runtime_check(
            service,
            token,
            synthetic=synthetic,
            profile_name=parts[1],
            candidate_build=body["build"],
        )
    if parts == ["grants"] and method == "GET":
        return service.list_grants(token)
    if parts == ["audit"] and method == "GET":
        query = query_params(url.query, {"action", "limit", "before"})
        return service.list_audit(
            token,
            action=query.get("action"),
            limit=count(query.get("limit"), 50),
            before=query.get("before"),
        )
    if parts == ["grants"] and method == "POST":
        return service.change_grant(
            token,
            body["actor"],
            body["permissions"],
            body.get("credential"),
            body.get("email"),
        )
    if parts == ["runs"] and method == "GET":
        query = query_params(url.query, {"recipe", "state", "limit", "before"})
        return service.list_runs(
            token,
            recipe=query.get("recipe"),
            state=query.get("state"),
            limit=count(query.get("limit"), 50),
            before=query.get("before"),
        )
    if parts == ["runs"] and method == "POST":
        return service.submit(
            token,
            body["recipe"],
            body["revision"],
            body["inputs"],
            body["writes"],
            body.get("approval"),
            body["key"],
        )
    if len(parts) == 2 and parts[0] == "runs" and method == "GET":
        return service.get_run(token, parts[1])
    if (
        len(parts) == 3
        and parts[0] == "runs"
        and parts[2] == "cancel"
        and method == "POST"
    ):
        return service.cancel(token, parts[1])
    raise Diagnostic("UNKNOWN_API_OPERATION")


def sign_in(auth, method, path, body, token, ip):
    """Console sign-in and OAuth consent. These routes authenticate
    themselves; the rest of the API needs a bearer token."""
    parts = [unquote(part) for part in urlsplit(path).path.split("/") if part]
    if parts == ["auth", "options"] and method == "GET":
        return auth.options()
    if parts == ["auth", "email", "start"] and method == "POST":
        return auth.start_email(fields(body), ip)
    if parts == ["auth", "email", "verify"] and method == "POST":
        return auth.verify_email(fields(body), ip)
    if parts == ["auth", "refresh"] and method == "POST":
        return auth.refresh(fields(body), ip)
    if parts == ["auth", "logout"] and method == "POST":
        return auth.logout(token)
    if parts == ["auth", "agents"] and method == "GET":
        return auth.agents(token)
    if (
        len(parts) == 4
        and parts[:2] == ["auth", "agents"]
        and parts[3] == "disconnect"
        and method == "POST"
    ):
        return auth.disconnect(token, parts[2])
    if len(parts) == 3 and parts[:2] == ["oauth", "requests"] and method == "GET":
        return auth.describe_request(token, parts[2])
    if (
        len(parts) == 4
        and parts[:2] == ["oauth", "requests"]
        and parts[3] == "decision"
        and method == "POST"
    ):
        return auth.decide(token, parts[2], fields(body))
    raise Diagnostic("UNKNOWN_API_OPERATION")


def create_server(service, host="127.0.0.1", port=8745, synthetic=False, auth=None):
    from .mcp_http import Endpoint

    assets = console_assets()
    auth = auth or Auth.from_env(service, host, port)
    mcp = Endpoint(service, auth, dispatch, synthetic)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, *_):
            pass

        def reply(self, status, data, content_type, headers=()):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for name, value in (*SECURITY_HEADERS, *headers):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def console(self):
            """Serve the console without credentials. False for API paths."""
            path = urlsplit(self.path).path
            if path in ("/", CONSOLE_PATH.rstrip("/")):
                # Relative, so the redirect also works behind a path prefix.
                self.reply(302, b"", "text/plain", [("Location", "ui/")])
                return True
            if path.startswith(CONSOLE_PATH):
                asset = assets.get(path[len(CONSOLE_PATH) :] or "index.html")
            elif path == "/favicon.ico":
                asset = None
            else:
                return False
            if asset is None:
                missing = envelope(diagnostics=[{"code": "NOT_FOUND"}], ok=False)
                self.reply(
                    404,
                    canonical(missing),
                    "application/json",
                    [
                        ("Content-Security-Policy", API_POLICY),
                        ("Cache-Control", "no-store"),
                    ],
                )
                return True
            data, content_type, tag = asset
            headers = [
                ("Content-Security-Policy", CONSOLE_POLICY),
                ("Cache-Control", "no-cache"),
                ("ETag", tag),
            ]
            match = self.headers.get("If-None-Match", "")
            if tag in (value.strip() for value in match.split(",")):
                # A 304 carries no content, so it has no Content-Length.
                self.send_response(304)
                for name, value in (*SECURITY_HEADERS, *headers):
                    self.send_header(name, value)
                self.end_headers()
            else:
                self.reply(200, data, content_type, headers)
            return True

        def body(self, limit=MAX_BYTES):
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= limit:
                raise Diagnostic("PAYLOAD_LIMIT")
            return self.rfile.read(length) if length else b""

        def ip(self):
            return auth.client_ip(self.client_address[0], self.headers)

        def send_json(self, status, value, headers=()):
            self.reply(
                status,
                b"" if value is None else canonical(value),
                "application/json",
                [
                    ("Content-Security-Policy", API_POLICY),
                    ("Cache-Control", "no-store"),
                    *headers,
                ],
            )

        def oauth(self, path):
            """The OAuth 2.1 authorization server and its metadata. False
            for other paths."""
            method = self.command
            try:
                if (
                    path
                    in (
                        "/.well-known/oauth-protected-resource",
                        "/.well-known/oauth-protected-resource" + MCP_PATH,
                    )
                    and method == "GET"
                ):
                    self.send_json(200, auth.protected_resource())
                elif (
                    path == "/.well-known/oauth-authorization-server"
                    and method == "GET"
                ):
                    self.send_json(200, auth.authorization_server())
                elif path == "/oauth/authorize" and method == "GET":
                    location, problem = auth.authorize(urlsplit(self.path).query)
                    if problem:
                        raise problem
                    self.reply(
                        302,
                        b"",
                        "text/plain",
                        [("Location", location), ("Cache-Control", "no-store")],
                    )
                elif path == "/oauth/register" and method == "POST":
                    try:
                        metadata = parse_json(self.body())
                    except (Diagnostic, ValueError):
                        raise OAuthError("invalid_client_metadata") from None
                    self.send_json(201, auth.register(metadata, self.ip()))
                elif path in ("/oauth/token", "/oauth/revoke") and method == "POST":
                    try:
                        form = form_fields(self.body())
                    except Diagnostic:
                        raise OAuthError("invalid_request") from None
                    authorization = self.headers.get("Authorization", "")
                    if path == "/oauth/token":
                        self.send_json(
                            200,
                            auth.token(form, authorization, self.ip()),
                            [("Pragma", "no-cache")],
                        )
                    else:
                        self.send_json(200, auth.revoke(form, authorization))
                elif path.startswith(
                    ("/.well-known/", "/oauth/")
                ) and not path.startswith("/oauth/requests/"):
                    self.send_json(404, {"error": "not_found"})
                else:
                    return False
            except OAuthError as exc:
                headers = [("Retry-After", "60")] if exc.status == 429 else []
                if exc.status == 401:
                    headers.append(("WWW-Authenticate", 'Basic realm="orcheo"'))
                self.send_json(exc.status, exc.body(), headers)
            except Diagnostic as exc:
                self.send_json(
                    409 if exc.exit_code == 3 else 400,
                    {"error": "server_error", "error_description": exc.data["code"]},
                )
            except Exception:
                self.send_json(500, {"error": "server_error"})
            return True

        def mcp(self):
            try:
                status, _, value, headers = mcp.respond(
                    self.command, self.headers, self.body
                )
            except Diagnostic as exc:
                status, value, headers = (
                    400 if exc.exit_code == 2 else 503,
                    {"error": exc.data["code"]},
                    [],
                )
            except Exception:
                status, value, headers = 500, {"error": "server_error"}, []
            self.send_json(status, value, headers)

        def handle_request(self):
            if self.command == "GET" and self.console():
                return
            path = urlsplit(self.path).path
            if path == MCP_PATH:
                self.mcp()
                return
            if self.oauth(path):
                return
            headers = []
            try:
                authorization = self.headers.get("Authorization", "")
                token = (
                    authorization[7:] if authorization.startswith("Bearer ") else None
                )
                data = self.body()
                body = parse_json(data) if data else {}
                if path.startswith(("/auth/", "/oauth/requests/")):
                    data = sign_in(
                        auth, self.command, self.path, body, token, self.ip()
                    )
                elif not token:
                    raise Diagnostic("ACCESS_DENIED", exit_code=3)
                else:
                    data = dispatch(
                        service, self.command, self.path, body, token, synthetic
                    )
                response = envelope(data)
                status = 200
            except Diagnostic as exc:
                response = {
                    **envelope(diagnostics=[exc.data], ok=False),
                    "exitCode": exc.exit_code,
                }
                status = (
                    409 if exc.exit_code == 3 else 400 if exc.exit_code == 2 else 500
                )
                if exc.data["code"] == "RATE_LIMITED":
                    status = 429
                    headers.append(("Retry-After", str(exc.data["retryAfter"])))
            except (KeyError, TypeError, ValueError):
                response = {
                    **envelope(diagnostics=[{"code": "INVALID_REQUEST"}], ok=False),
                    "exitCode": 2,
                }
                status = 400
            except Exception:
                response = {
                    **envelope(diagnostics=[{"code": "OPERATIONAL_FAILURE"}], ok=False),
                    "exitCode": 1,
                }
                status = 500
            self.send_json(status, response, headers)

        do_GET = handle_request
        do_POST = handle_request
        do_DELETE = handle_request

    return ThreadingHTTPServer((host, port), Handler)


def serve(service, host="127.0.0.1", port=8745, synthetic=False):
    with create_server(service, host, port, synthetic) as server:
        server.serve_forever()
