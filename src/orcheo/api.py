"""Private loopback HTTP API. The client and service exchange versioned JSON."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from .compatibility import runtime_check
from .core import Diagnostic, MAX_BYTES, canonical, envelope, parse_json
from .worker import execution_slot


def dispatch(service, method, path, body, token, synthetic=False):
    parts = [unquote(part) for part in urlsplit(path).path.split("/") if part]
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
    if parts == ["grants"] and method == "POST":
        return service.change_grant(
            token, body["actor"], body["permissions"], body.get("credential")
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


def create_server(service, host="127.0.0.1", port=8745, synthetic=False):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, *_):
            pass

        def handle_request(self):
            try:
                authorization = self.headers.get("Authorization", "")
                if not authorization.startswith("Bearer "):
                    raise Diagnostic("ACCESS_DENIED", exit_code=3)
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= MAX_BYTES:
                    raise Diagnostic("PAYLOAD_LIMIT")
                body = parse_json(self.rfile.read(length)) if length else {}
                data = dispatch(
                    service, self.command, self.path, body, authorization[7:], synthetic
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
            data = canonical(response)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = handle_request
        do_POST = handle_request

    return ThreadingHTTPServer((host, port), Handler)


def serve(service, host="127.0.0.1", port=8745, synthetic=False):
    with create_server(service, host, port, synthetic) as server:
        server.serve_forever()
