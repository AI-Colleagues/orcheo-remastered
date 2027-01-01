"""The HTTP API's operations, its browser console and its MCP endpoint.

The server itself is in web.py. The client and service exchange versioned
JSON. The console is a static,
dependency-free page served from the installed package. It sends a bearer
token with every API request: an operator-issued grant token, as the CLI
does, or a session token from signing in with an emailed code. Agents reach
the MCP server at /mcp and authorize with OAuth 2.1 (see auth.py).
"""

from __future__ import annotations

import hashlib
import json
import re
from importlib.resources import files
from urllib.parse import parse_qs, unquote, urlsplit

from .compatibility import runtime_check
from .compiler import declared_name
from .core import Diagnostic, canonical, digest, parse_json
from .defaults import DEFAULT_API_PORT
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
    "img-src 'self' data:; connect-src 'self'; frame-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
# Mermaid needs inline styles while measuring its SVG. Confine those styles
# to a sandboxed, credential-free document with no network connections.
DIAGRAM_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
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


def editable(value):
    """A value as the JSON text that a person edits."""
    return json.dumps(value, indent=2, ensure_ascii=False)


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


def only(body, allowed):
    body = fields(body)
    if set(body) - allowed:
        raise ValueError("Unexpected field")
    return body


class Routes:
    """A table of operations by method and path template. A template part in
    braces matches any one path segment and is passed by name."""

    def __init__(self):
        self.table = []

    def __call__(self, method, template):
        parts = tuple(part for part in template.split("/") if part)

        def register(function):
            self.table.append((method, template, parts, function))
            return function

        return register

    def find(self, method, path):
        url = urlsplit(path)
        parts = [unquote(part) for part in url.path.split("/") if part]
        for route_method, _, template, function in self.table:
            if route_method != method or len(template) != len(parts):
                continue
            params = {}
            for expected, actual in zip(template, parts):
                if expected.startswith("{"):
                    params[expected[1:-1]] = actual
                elif expected != actual:
                    break
            else:
                return function, params, url.query
        raise Diagnostic("UNKNOWN_API_OPERATION")

    def routes(self):
        return [(method, template) for method, template, _, _ in self.table]


# Every operation below requires a bearer token and checks its permissions.
API = Routes()


class Call:
    """One API call: the service, the caller's token, the JSON body, the
    path parameters and query string, whether the worker is synthetic, and the
    server's sign-in settings when it has them."""

    def __init__(self, service, token, body, params, query, synthetic, auth=None):
        self.auth = auth
        self.service = service
        self.token = token
        self.body = body
        self.params = params
        self.query = query
        self.synthetic = synthetic

    def __getitem__(self, name):
        return self.params[name]


@API("POST", "/packages")
def _register_package(call):
    return call.service.register_package(
        call.token, call.body["manifest"], call.body.get("recommend", False)
    )


@API("GET", "/packages")
def _packages(call):
    service = call.service
    with service.storage.transaction() as (conn, _, _):
        service.authorize(conn, call.token, "read")
        catalog = service.catalog(conn)
        return {
            # A remote package's earlier listings stay in the locks that
            # pinned them; the catalog offers each connection's latest.
            "manifests": [
                manifest
                for manifest in catalog.by_digest.values()
                if manifest.get("kind") != "remote"
                or catalog.recommended.get(manifest["package"]) == manifest["version"]
                or digest(manifest) in catalog.remote_bindings.values()
            ],
            "recommended": catalog.recommended,
            "hiddenBuiltinPackages": sorted(catalog.hidden_builtin_packages),
            "bindings": catalog.bindings,
            "localVariants": catalog.local_variants,
        }


@API("GET", "/connections/new-id")
def _new_connection_id(call):
    from .core import new_id

    service = call.service
    with service.storage.transaction() as (conn, state, _):
        service.authorize(conn, call.token, "administer")
        return {"id": "conn_" + state["committed"]["epoch"] + "_" + new_id()}


@API("GET", "/connections")
def _connections(call):
    return call.service.connections(call.token)


@API("GET", "/mailboxes/tools")
def _mailbox_tools(call):
    from .mail_tools import discover
    return discover(call.service, call.token)


@API("POST", "/mailboxes/call/{operation}")
def _mailbox_call(call):
    from .mail_tools import call as mailbox_call
    call.service.authorize_ahead(call.token, "read")
    return mailbox_call(call.service, call.token, call["operation"], fields(call.body))


@API("GET", "/mailboxes/scheduled")
def _scheduled_mail(call):
    from .mail_tools import list_scheduled
    return list_scheduled(call.service, call.token)


@API("POST", "/mailboxes/scheduled/{id}/cancel")
def _cancel_scheduled_mail(call):
    from .mail_tools import cancel_scheduled
    call.service.authorize_ahead(call.token, "read")
    body = only(call.body, {"preview", "approval", "remove"})
    if any(type(body.get(key, False)) is not bool for key in ("preview", "remove")):
        raise Diagnostic("INVALID_REQUEST")
    return cancel_scheduled(call.service, call.token, call["id"],
                            body.get("preview", False), body.get("approval"), body.get("remove", False))


@API("GET", "/connections/stalwart")
def _stalwart_profiles(call):
    return call.service.remotes.direct_profiles(call.token)


@API("POST", "/connections/stalwart")
def _add_stalwart(call):
    body = only(call.body, {"issuer"})
    return call.service.remotes.add_stalwart_issuer(call.token, body["issuer"])


@API("POST", "/connections/stalwart/confirm")
def _confirm_stalwart(call):
    body = only(call.body, {"token", "accept"})
    return call.service.remotes.confirm_stalwart(call.token, body["token"], body["accept"])


@API("POST", "/connections/remote/probe")
def _probe_remote(call):
    body = only(call.body, {"url"})
    return call.service.remotes.probe(call.token, body["url"])


@API("POST", "/connections/remote")
def _add_remote(call):
    body = only(call.body, {"url", "package", "alias", "token"})
    return call.service.remotes.add(
        call.token, body["url"], body["package"], body["alias"], body.get("token")
    )


@API("GET", "/connections/{connection}/tools")
def _remote_tools(call):
    query_params(call.query, set())
    return call.service.remotes.tools(call.token, call["connection"])


@API("POST", "/connections/{connection}/sign-in")
def _begin_sign_in(call):
    only(call.body, set())
    return call.service.remotes.begin_sign_in(call.token, call["connection"])


@API("POST", "/connections/oauth/callback")
def _finish_sign_in(call):
    body = only(call.body, {"state", "code", "error", "iss"})
    return call.service.remotes.finish_sign_in(
        call.token, body["state"], body.get("code"), body.get("error"), body.get("iss")
    )


@API("POST", "/connections/{connection}/token")
def _replace_token(call):
    body = only(call.body, {"token"})
    return call.service.remotes.replace_token(
        call.token, call["connection"], body["token"]
    )


@API("POST", "/connections/{connection}/refresh")
def _refresh_remote(call):
    only(call.body, set())
    return call.service.remotes.refresh(call.token, call["connection"])


@API("PATCH", "/connections/{connection}")
def _update_remote(call):
    return call.service.remotes.update(
        call.token, call["connection"], fields(call.body)
    )


@API("POST", "/connections/{connection}/disconnect")
def _disconnect_remote(call):
    body = only(call.body, {"dryRun", "acceptImpact"})
    return call.service.remotes.disconnect(
        call.token,
        call["connection"],
        body.get("dryRun", False),
        body.get("acceptImpact"),
    )


@API("POST", "/connections/{connection}/remove")
def _remove_connection(call):
    body = only(call.body, {"dryRun", "acceptImpact"})
    return call.service.remotes.remove(
        call.token,
        call["connection"],
        body.get("dryRun", False),
        body.get("acceptImpact"),
    )


@API("POST", "/connections/{connection}/secret")
def _bind_connection_secret(call):
    body = only(call.body, {"secretId", "env", "bindings", "dryRun", "acceptImpact"})
    if not isinstance(body.get("dryRun", False), bool):
        raise ValueError("Invalid dryRun")
    if "bindings" in body and (
        not isinstance(body["bindings"], dict) or "secretId" in body or "env" in body
    ):
        raise Diagnostic("INVALID_CONNECTION_CONFIG")
    return call.service.bind_connection_secret(
        call.token, call["connection"], body.get("secretId"),
        body.get("dryRun", False), body.get("acceptImpact"), env=body.get("env"),
        bindings=body.get("bindings"),
    )


@API("POST", "/connections/{connection}/remote/remove")
def _remove_remote_connection(call):
    body = only(call.body, {"dryRun", "acceptImpact"})
    return call.service.remotes.remove(
        call.token, call["connection"], body.get("dryRun", False),
        body.get("acceptImpact"), remote_only=True,
    )


@API("POST", "/connections")
def _apply_connections(call):
    body = call.body
    return call.service.connections_apply(
        call.token,
        body["connections"],
        body.get("dryRun", False),
        body.get("acceptImpact"),
    )


@API("GET", "/workflows")
@API("GET", "/recipes")
def _recipes(call):
    query = query_params(call.query, {"include_deleted"})
    if query.get("include_deleted", "0") not in ("0", "1"):
        raise ValueError("Invalid include_deleted")
    return call.service.recipes(call.token, query.get("include_deleted") == "1")


@API("GET", "/workflows/{recipe}")
@API("GET", "/recipes/{recipe}")
def _workflow(call):
    return call.service.workflow_status(call.token, call["recipe"])


@API("DELETE", "/workflows/{recipe}")
@API("DELETE", "/recipes/{recipe}")
def _delete_workflow(call):
    body = only(call.body, {"confirmation"})
    return call.service.delete_workflow(call.token, call["recipe"], body.get("confirmation"))


@API("POST", "/workflows/{recipe}/delete-preview")
@API("POST", "/recipes/{recipe}/delete-preview")
def _preview_workflow_deletion(call):
    return call.service.preview_workflow_deletion(call.token, call["recipe"])


def resolve_recipe(call, recipe):
    body = call.body
    if isinstance(body.get("defaults"), str):
        try:
            body = {**body, "defaults": parse_json(body["defaults"])}
        except ValueError:
            raise Diagnostic("INVALID_INPUT", path="/defaults") from None
    if "defaults" in body and not isinstance(body["defaults"], dict):
        raise Diagnostic("INVALID_INPUT", path="/defaults")
    result = call.service.resolve(
        call.token,
        recipe,
        body["source"],
        body["base"],
        body.get("refresh"),
        body.get("refreshPolicies", False),
        body.get("defaults"),
    )
    # A browser can't write every JSON number back as it read it, which would
    # break the lock's signature, so it can take the lock as text instead.
    if body.get("lockText"):
        result["lockText"] = canonical(result["lock"]).decode()
    return result


@API("POST", "/workflows/resolve")
@API("POST", "/recipes/resolve")
def _resolve_named(call):
    # For a caller that holds a recipe's source but hasn't read its name.
    call.service.authorize_ahead(call.token, "publish")
    source = call.body["source"]
    if not isinstance(source, str):
        raise ValueError("Expected the workflow source as text")
    return resolve_recipe(call, declared_name(source))


@API("POST", "/workflows/{recipe}/resolve")
@API("POST", "/recipes/{recipe}/resolve")
def _resolve(call):
    return resolve_recipe(call, call["recipe"])


def fixture_values(fixtures):
    """A fixture sent as text is parsed here, keeping its numbers as written."""
    if not isinstance(fixtures, dict):
        return fixtures
    values = {}
    for name, value in fixtures.items():
        if isinstance(value, str):
            try:
                value = parse_json(value)
            except ValueError:
                raise Diagnostic("INVALID_FIXTURE", fixture=name) from None
        values[name] = value
    return values


@API("GET", "/workflows/{recipe}/revisions")
@API("GET", "/recipes/{recipe}/revisions")
def _history(call):
    return call.service.history(call.token, call["recipe"])


@API("POST", "/workflows/{recipe}/revisions")
@API("POST", "/recipes/{recipe}/revisions")
def _publish(call):
    body = call.body
    lock = body["lock"]
    return call.service.publish(
        call.token,
        call["recipe"],
        body["source"],
        body["base"],
        parse_json(lock) if isinstance(lock, str) else lock,
        body.get("accepted"),
        fixture_values(body.get("fixtures", {})),
        body["planDigest"],
    )


@API("GET", "/workflows/{recipe}/revisions/{revision}")
@API("GET", "/recipes/{recipe}/revisions/{revision}")
def _revision(call):
    query = query_params(call.query, {"text"})
    result = call.service.get_revision(call.token, call["recipe"], call["revision"])
    if query.get("text"):
        # For a browser that edits or saves the lock and fixtures: its own JSON
        # would turn 1.0 into 1, which is a different argument.
        result["lockText"] = canonical(result["lock"]).decode()
        result["defaultsText"] = editable(result["lock"]["plan"].get("defaults", {}))
        result["fixtureTexts"] = {
            name: editable(value)
            for name, value in result.get("fixtures", {}).items()
        }
    return result


@API("POST", "/workflows/{recipe}/revisions/{revision}/preview")
@API("POST", "/recipes/{recipe}/revisions/{revision}/preview")
def _preview_revision(call):
    return call.service.preview_revision(
        call.token, call["recipe"], call["revision"], fields(call.body).get("inputs")
    )


@API("GET", "/workspace")
def _workspace(call):
    return call.service.workspace_status(call.token)


@API("GET", "/workspaces")
def _workspaces(call):
    from .workspaces import list_for

    return list_for(call.service, call.token)


@API("POST", "/workspaces")
def _create_workspace(call):
    from .workspaces import create

    return create(call.service, call.token, fields(call.body).get("id"))


@API("GET", "/workspace/epoch")
def _epoch(call):
    return call.service.epoch(call.token)


def _pause(paused):
    def operation(call):
        service = call.service
        return service.storage.pause(
            lambda conn: service.authorize(conn, call.token, "administer"), paused
        )

    return operation


API("POST", "/workspace/pause")(_pause(True))
API("POST", "/workspace/resume")(_pause(False))


@API("POST", "/workspace/acknowledge-loss")
def _acknowledge_loss(call):
    service = call.service
    # Authorize before taking the execution slot, whose state is not for
    # callers without administer access.
    with service.storage.transaction(snapshot=True) as (conn, _, _):
        service.authorize(conn, call.token, "administer")
    with execution_slot(service.storage, synthetic=call.synthetic,
                        development=getattr(service, "development", False)):
        return service.storage.acknowledge_loss(
            lambda conn: service.authorize(conn, call.token, "administer"),
            call.body["reason"],
        )


@API("POST", "/runtime/check")
def _runtime_check(call):
    return runtime_check(call.service, call.token, synthetic=call.synthetic)


@API("POST", "/servers/{profile}/approve")
def _approve_server(call):
    return runtime_check(
        call.service,
        call.token,
        synthetic=call.synthetic,
        profile_name=call["profile"],
        candidate_build=call.body["build"],
    )


@API("GET", "/workspace/secrets")
def _workspace_secrets(call):
    return {"secrets": call.service.workspace_secrets.list(call.token)}


@API("POST", "/workspace/secrets")
def _create_workspace_secret(call):
    body = only(call.body, {"name", "value"})
    return call.service.workspace_secrets.change(call.token, name=body.get("name"), value=body.get("value"))


@API("PUT", "/workspace/secrets/{secret}")
def _rotate_workspace_secret(call):
    body = only(call.body, {"value"})
    return call.service.workspace_secrets.change(call.token, id=call["secret"], value=body.get("value"))


@API("DELETE", "/workspace/secrets/{secret}")
def _remove_workspace_secret(call):
    only(call.body, set())
    return call.service.workspace_secrets.remove(call.token, call["secret"])


@API("GET", "/grants")
def _grants(call):
    result = call.service.list_grants(call.token)
    # Tells an administrator which addresses can sign in by email.
    if call.auth is not None:
        result["signIn"] = call.auth.email_sign_in()
    return result


@API("POST", "/grants")
def _change_grant(call):
    body = call.body
    return call.service.change_grant(
        call.token,
        body["actor"],
        body.get("permissions"),
        body.get("credential"),
        body.get("email"),
        body.get("tokenAction"),
        body.get("kind"),
    )


@API("GET", "/api-keys")
def _api_keys(call):
    return call.service.list_api_keys(call.token)


@API("POST", "/api-keys")
def _create_api_key(call):
    body = only(call.body, {"actor", "name", "permissions"})
    return call.service.create_api_key(call.token, body["actor"], body["name"], body["permissions"])


@API("POST", "/api-keys/{id}/rotate")
def _rotate_api_key(call):
    return call.service.change_api_key(call.token, call.params["id"])


@API("POST", "/api-keys/{id}/revoke")
def _revoke_api_key(call):
    return call.service.change_api_key(call.token, call.params["id"], revoke=True)


@API("GET", "/audit")
def _audit(call):
    query = query_params(call.query, {"action", "limit", "before"})
    return call.service.list_audit(
        call.token,
        action=query.get("action"),
        limit=count(query.get("limit"), 50),
        before=query.get("before"),
    )


@API("GET", "/runs")
def _runs(call):
    query = query_params(call.query, {"recipe", "state", "limit", "before"})
    return call.service.list_runs(
        call.token,
        recipe=query.get("recipe"),
        state=query.get("state"),
        limit=count(query.get("limit"), 50),
        before=query.get("before"),
    )


@API("POST", "/runs")
def _submit(call):
    body = call.body
    return call.service.submit(
        call.token,
        body["recipe"],
        body["revision"],
        body["inputs"],
        body["writes"],
        body.get("approval"),
        body["key"],
    )


@API("GET", "/events")
def _events(call):
    query = query_params(call.query, {"after", "recipe", "limit", "wait"})
    return call.service.list_events(
        call.token,
        after=query.get("after"),
        recipe=query.get("recipe"),
        limit=count(query.get("limit"), 50),
        wait=count(query.get("wait"), 0),
    )


@API("GET", "/mail/arrivals")
def _mail_arrivals(call):
    query = query_params(call.query, {"limit", "after"})
    return call.service.mail_arrivals.list(call.token, count(query.get("limit"), 50), query.get("after"))


@API("GET", "/mail/arrivals/marker")
def _mail_arrivals_marker(call):
    query_params(call.query, set())
    return {"marker": call.service.mail_arrivals.marker(call.token)}


@API("GET", "/reminders")
def _reminders(call):
    query_params(call.query, set())
    return call.service.reminders.list(call.token)


@API("POST", "/reminders")
def _create_reminder(call):
    return call.service.reminders.create(call.token, call.body)


@API("GET", "/reminders/due")
def _due_reminders(call):
    query = query_params(call.query, {"limit", "before"})
    before = query.get("before")
    if before is not None and not re.fullmatch(r"[0-9]{1,18}", before):
        raise ValueError("Invalid cursor")
    return call.service.reminders.due(
        call.token, count(query.get("limit"), 50), int(before) if before else None
    )


@API("GET", "/reminders/marker")
def _reminder_marker(call):
    query_params(call.query, set())
    return {"marker": call.service.reminders.marker(call.token)}


@API("GET", "/reminders/{reminder}")
def _get_reminder(call):
    return call.service.reminders.get(call.token, call["reminder"])


@API("POST", "/reminders/{reminder}/update")
def _update_reminder(call):
    return call.service.reminders.update(call.token, call["reminder"], call.body)


@API("POST", "/reminders/{reminder}/cancel")
def _cancel_reminder(call):
    return call.service.reminders.cancel(call.token, call["reminder"])


@API("GET", "/triggers")
def _triggers(call):
    query_params(call.query, set())
    return call.service.triggers.list(call.token)


@API("POST", "/triggers")
def _create_trigger(call):
    return call.service.triggers.create(call.token, fields(call.body))


@API("GET", "/triggers/{trigger}")
def _trigger(call):
    query = query_params(call.query, {"text"})
    result = call.service.triggers.get(call.token, call["trigger"])
    if query.get("text"):
        # As for a revision: a form that sends these back must keep 1.0 as 1.0.
        result["inputsText"] = "" if result.get("inputsProtected") else editable(result["inputs"])
        if "webhook" in result:
            conditions = result["webhook"].get("conditions", {})
            result["webhook"]["conditionsText"] = editable(conditions)
    return result


@API("PATCH", "/triggers/{trigger}")
def _update_trigger(call):
    return call.service.triggers.update(call.token, call["trigger"], fields(call.body))


@API("POST", "/triggers/{trigger}/promote")
def _promote_trigger(call):
    return call.service.triggers.promote(call.token, call["trigger"], fields(call.body))


@API("DELETE", "/triggers/{trigger}")
def _delete_trigger(call):
    return call.service.triggers.delete(call.token, call["trigger"])


@API("POST", "/triggers/{trigger}/secret")
def _rotate_secret(call):
    body = fields(call.body)
    if set(body) - {"secret"}:
        raise ValueError("Unsupported field")
    return call.service.triggers.rotate_secret(
        call.token, call["trigger"], body.get("secret")
    )


@API("POST", "/triggers/{trigger}/map")
def _map_delivery(call):
    return call.service.triggers.map(call.token, call["trigger"], fields(call.body))


@API("GET", "/triggers/{trigger}/firings")
def _firings(call):
    query = query_params(call.query, {"limit", "before"})
    return call.service.triggers.firings(
        call.token,
        call["trigger"],
        limit=count(query.get("limit"), 50),
        before=query.get("before"),
    )


@API("GET", "/runs/{run}")
def _run(call):
    return call.service.get_run(call.token, call["run"])


@API("POST", "/runs/{run}/cancel")
def _cancel(call):
    return call.service.cancel(call.token, call["run"])


def dispatch(service, method, path, body, token, synthetic=False, auth=None):
    function, params, query = API.find(method, path)
    try:
        return function(Call(service, token, body, params, query, synthetic, auth))
    except (KeyError, TypeError, ValueError):
        check_caller(service, token)
        raise
    except Diagnostic as exc:
        if exc.exit_code == 2:
            check_caller(service, token)
        raise


def check_caller(service, token):
    """Operations read their arguments before they authorize, so a
    malformed request is checked for a valid caller before it is reported
    as malformed."""
    if not token:
        raise Diagnostic("ACCESS_DENIED", exit_code=3) from None
    identify = getattr(service, "identify", None)
    if identify is not None:
        identify(token)


# Console sign-in and OAuth consent. These routes authenticate themselves:
# the public ones need no token, and the others check a session token.
SIGN_IN = Routes()
PUBLIC_SIGN_IN = {
    ("GET", "/auth/options"),
    ("POST", "/auth/email/start"),
    ("POST", "/auth/email/verify"),
    ("POST", "/auth/refresh"),
}


class SignInCall:
    def __init__(self, auth, token, body, params, ip):
        self.auth = auth
        self.token = token
        self.body = body
        self.params = params
        self.ip = ip

    def __getitem__(self, name):
        return self.params[name]


SIGN_IN("GET", "/auth/options")(lambda call: call.auth.options())
SIGN_IN("POST", "/auth/email/start")(
    lambda call: call.auth.start_email(fields(call.body), call.ip)
)
SIGN_IN("POST", "/auth/email/verify")(
    lambda call: call.auth.verify_email(fields(call.body), call.ip)
)
SIGN_IN("POST", "/auth/refresh")(
    lambda call: call.auth.refresh(fields(call.body), call.ip)
)
SIGN_IN("POST", "/auth/logout")(lambda call: call.auth.logout(call.token))
SIGN_IN("GET", "/auth/agents")(lambda call: call.auth.agents(call.token))
SIGN_IN("POST", "/auth/agents/{session}/disconnect")(
    lambda call: call.auth.disconnect(call.token, call["session"])
)
SIGN_IN("GET", "/oauth/requests/{request}")(
    lambda call: call.auth.describe_request(call.token, call["request"])
)
SIGN_IN("POST", "/oauth/requests/{request}/decision")(
    lambda call: call.auth.decide(call.token, call["request"], fields(call.body))
)


def sign_in(auth, method, path, body, token, ip):
    function, params, _ = SIGN_IN.find(method, path)
    return function(SignInCall(auth, token, body, params, ip))


def create_server(service, host="127.0.0.1", port=DEFAULT_API_PORT, synthetic=False, auth=None):
    from .web import create_server

    return create_server(service, host, port, synthetic, auth)


def serve(service, host="127.0.0.1", port=DEFAULT_API_PORT, synthetic=False, dev_reload=False):
    from .web import serve

    serve(service, host, port, synthetic, dev_reload=dev_reload)
