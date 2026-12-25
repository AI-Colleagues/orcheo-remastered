"""Machine-readable command line interface for offline authoring and operations."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import tomllib
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from . import __version__
from .catalog import Catalog
from .compiler import Compiler, compile_locked, compile_source, preview
from .core import (
    Diagnostic,
    MAX_BYTES,
    canonical,
    envelope,
    new_id,
    parse_json,
    read_json,
    write_json,
)
from .runtime import test_fixtures


RECIPE_HELP = """Recipe shape (replace the illustrative tool selector using nodes search/show):
  from orcheo import END, START, Input, StateGraph, state, tool
  operation = tool("package.tool_name", version="1.0.0", connection="alias")
  graph = StateGraph(inputs={"value": Input(str, min_length=1)})
  graph.add_node("read", operation(value=state.value))
  graph.add_edge(START, "read")
  graph.add_edge("read", END)
  workflow = graph.compile(name="my-recipe", output={"result": state.read})

Use literal JSON values and state.<input-or-step>.<field> references as arguments.
Write an argument Python can't take as a keyword, such as reply-to or from, as
  send(subject=state.subject, **{"reply-to": state.sender})
For a sequence use one edge between each adjacent pair of steps.
Inspect actual argument and result contracts with orcheo nodes show.
"""

FIXTURE_HELP = """A JSON fixture asserts every call's target and arguments and supplies its result.
For the illustrative single read step in orcheo validate --help:
  {
    "inputs": {"value": "sample"},
    "steps": {
      "read": {
        "expectTarget": {"tool": "package.tool_name", "version": "1.0.0", "connection": "alias"},
        "expectArgs": {"value": "sample"},
        "returns": "result"
      }
    },
    "expectCalls": ["read"],
    "expectOutputs": {"result": "result"}
  }

For a failure case list only the calls that should occur; replace expectOutputs
with expectFailure, e.g. {"code": "MISSING_STATE_VALUE", "step": "save",
"path": "/steps/save/args/content"}. A pinned fixture also includes connectionId
in each expectTarget. Use separate JSON files for success and failure cases.
"""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Diagnostic(
            "INVALID_COMMAND", hint="Use orcheo --help for command options."
        )


def sub(parent, name, help):
    return parent.add_parser(name, help=help, description=help)


def source_options(parser, *, fixtures=False, inputs=False):
    parser.add_argument("source")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--lock")
    group.add_argument("--no-lock", action="store_true")
    if fixtures:
        parser.add_argument(
            "--fixture",
            action="append",
            metavar="JSON_FILE_OR_DIR",
            required=True,
            help="One fixture JSON file or a directory of fixtures; repeat for more",
        )
    if inputs:
        parser.add_argument(
            "--input",
            metavar="INPUT_JSON_FILE",
            help="Path to a JSON file of input values; omit to preview symbolic arguments",
        )


def parser():
    root = Parser(
        prog="orcheo",
        description="Compile, review and execute MCP workflow recipes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Offline authoring workflow:
  orcheo nodes search <keyword> --json          Discover candidate tools
  orcheo nodes show <qualified-tool> --json    Inspect a specific contract and example
  orcheo validate recipe.py --json             Check an existing recipe before editing
  orcheo preview recipe.py --json              Show the planned calls
  orcheo test recipe.py --fixture fixtures --json
For fixture syntax use orcheo test --help; for recipe syntax use orcheo validate --help.
These commands work with the bundled catalog in a clean directory, with no server.
With ORCHEO_TOKEN and the API running, nodes also covers the workspace's remote
tools.

Running a published revision by hand:
  orcheo recipes preview name@revision --input in.json --approval-out approval.json --json
  orcheo runs new-key --json                    Save data.key before submitting
  orcheo run name@revision --input in.json --allow-write <step> \\
    --approval-file approval.json --key <key> --wait --json

On a service host, orcheo doctor --json checks prerequisites before starting
or after upgrading.

AI agents can use the same authoring and operating steps as MCP tools:
  orcheo mcp                                    Serve them over stdio
""",
    )
    root.add_argument("--version", action="version", version=f"orcheo {__version__}")
    root.add_argument(
        "--json", action="store_true", help="Versioned JSON output (accepted anywhere)"
    )
    commands = root.add_subparsers(dest="command", required=True)
    packages = sub(
        commands, "packages", "Register immutable package manifests"
    ).add_subparsers(dest="operation", required=True)
    package = sub(packages, "apply", "Register a reviewed package")
    package.add_argument("manifest")
    package.add_argument("--recommend", action="store_true")
    snapshot = sub(
        packages, "snapshot", "Export a public catalog snapshot for offline authoring"
    )
    snapshot.add_argument("--out", required=True)
    nodes = sub(commands, "nodes", "Discover curated and remote tools").add_subparsers(
        dest="operation", required=True
    )
    search = sub(nodes, "search", "Search qualified tool names and summaries")
    search.add_argument(
        "query", help="Keyword or qualified tool name (e.g. release, write_file)"
    )
    show = sub(nodes, "show", "Inspect a single node contract")
    show.add_argument("tool")
    show.add_argument("--version")
    for name in ("schema", "validate", "preview", "test"):
        offline = sub(commands, name, "Offline " + name)
        offline.formatter_class = argparse.RawDescriptionHelpFormatter
        source_options(offline, fixtures=name == "test", inputs=name == "preview")
        offline.epilog = RECIPE_HELP if name != "test" else FIXTURE_HELP
    recipes = sub(commands, "recipes", "Resolve and inspect revisions").add_subparsers(
        dest="operation", required=True
    )
    sub(recipes, "list", "List recipes with their head revision and latest run")
    resolve = sub(recipes, "resolve", "Resolve candidate pins")
    resolve.add_argument("source")
    resolve.add_argument("--base", required=True)
    resolve.add_argument("--lock-out", required=True)
    resolve.add_argument("--refresh-pins", nargs="*", default=None)
    resolve.add_argument("--refresh-policies", action="store_true")
    history = sub(recipes, "history", "List immutable revisions")
    history.add_argument("recipe")
    review = sub(
        recipes,
        "preview",
        "Preview a published revision on the server, with its write approval",
    )
    review.add_argument("revision", help="recipe@revision")
    review.add_argument(
        "--input",
        metavar="INPUT_JSON_FILE",
        help="Path to a JSON file of input values; omit to preview symbolic arguments",
    )
    review.add_argument(
        "--approval-out",
        metavar="JSON_FILE",
        help="Also write the revision's write approval here, for orcheo run "
        "--approval-file",
    )
    get = sub(recipes, "get", "Fetch a revision and its lock and fixtures")
    get.add_argument("revision")
    get.add_argument("--out", required=True)
    get.add_argument("--lock-out")
    get.add_argument("--fixtures-out")
    publish = sub(commands, "publish", "Publish a reviewed revision")
    source_options(publish, fixtures=True)
    publish.add_argument("--base", required=True)
    publish.add_argument("--accept-pin-changes")
    publish.add_argument("--lock-out")
    run = sub(commands, "run", "Submit a manual run")
    run.add_argument("revision")
    run.add_argument("--input", required=True)
    run.add_argument("--allow-write", action="append", default=[])
    approval_source = run.add_mutually_exclusive_group()
    approval_source.add_argument(
        "--approval", help="The write approval as JSON text, from a preview"
    )
    approval_source.add_argument(
        "--approval-file",
        metavar="JSON_FILE",
        help="The write approval from orcheo recipes preview --approval-out",
    )
    run.add_argument("--key", required=True)
    run.add_argument("--wait", action="store_true")
    run.add_argument("--timeout", type=float, default=600)
    runs = sub(commands, "runs", "Inspect or cancel runs").add_subparsers(
        dest="operation", required=True
    )
    sub(runs, "new-key", "Create a full epoch-bound request key")
    listing = sub(runs, "list", "List run summaries, newest first")
    listing.add_argument("--recipe", help="Only runs of this recipe")
    listing.add_argument(
        "--state",
        choices=["queued", "running", "succeeded", "failed", "cancelled", "unknown"],
    )
    listing.add_argument("--limit", type=int, default=50, help="1 to 200 (default 50)")
    listing.add_argument(
        "--before", help="Continue after this run ID, the previous page's next"
    )
    for name in ("get", "cancel"):
        sub(runs, name, "Run " + name).add_argument("id")
    triggers = sub(
        commands, "triggers", "Run revisions on schedules and webhooks"
    ).add_subparsers(dest="operation", required=True)
    sub(triggers, "list", "List schedules and webhooks, without secrets")
    sub(triggers, "get", "Show one trigger").add_argument("id")
    create = sub(
        triggers,
        "create",
        "Run one revision on a cron schedule or on verified webhook deliveries",
    )
    create.add_argument("revision", help="recipe@revision")
    create.add_argument("--input", help="JSON file of fixed inputs")
    trigger_approval(create)
    kind = create.add_mutually_exclusive_group(required=True)
    kind.add_argument("--schedule", metavar="CRON", help="Five-field cron expression")
    kind.add_argument(
        "--webhook",
        metavar="JSON_FILE",
        help="Webhook settings: scheme, signatureHeader, signaturePrefix, "
        "deliveryHeader, inputs, conditions and queueLimit",
    )
    create.add_argument("--timezone", default="UTC", help="IANA timezone (default UTC)")
    create.add_argument(
        "--secret-env",
        metavar="VARIABLE",
        help="Environment variable holding the webhook secret; required with --webhook",
    )
    update = sub(
        triggers,
        "update",
        "Pause, resume, re-point or change a trigger's inputs or settings",
    )
    update.add_argument("id")
    state = update.add_mutually_exclusive_group()
    state.add_argument("--pause", action="store_true")
    state.add_argument("--resume", action="store_true")
    update.add_argument(
        "--revision", help="Point the trigger at this revision of its recipe"
    )
    trigger_approval(update)
    update.add_argument("--input", help="JSON file of fixed inputs")
    update.add_argument("--schedule", metavar="CRON")
    update.add_argument("--timezone")
    update.add_argument("--webhook", metavar="JSON_FILE")
    sub(triggers, "delete", "Delete a trigger and its firing records").add_argument(
        "id"
    )
    rotate = sub(
        triggers, "rotate-secret", "Replace a webhook's secret and become its owner"
    )
    rotate.add_argument("id")
    rotate.add_argument("--secret-env", metavar="VARIABLE", required=True)
    mapping = sub(
        triggers,
        "map",
        "Show the inputs and condition results a sample delivery would "
        "produce, without starting a run",
    )
    mapping.add_argument("id")
    mapping.add_argument("--delivery", metavar="JSON_FILE", required=True)
    mapping.add_argument(
        "--header", action="append", default=[], metavar="NAME:VALUE"
    )
    firings = sub(triggers, "firings", "List a trigger's firings, newest first")
    firings.add_argument("id")
    firings.add_argument("--limit", type=int, default=50, help="1 to 200 (default 50)")
    firings.add_argument("--before", help="Continue after this firing key")
    connections = sub(
        commands, "connections", "Review or configure connections"
    ).add_subparsers(dest="operation", required=True)
    sub(connections, "list", "List connection summaries")
    sub(connections, "new-id", "Generate a never-reused ID for a new connection")
    apply = sub(connections, "apply", "Review or apply connection changes")
    apply.add_argument("config")
    apply.add_argument("--dry-run", action="store_true")
    apply.add_argument("--accept-impact")
    runtime = sub(commands, "runtime", "Runtime compatibility").add_subparsers(
        dest="operation", required=True
    )
    sub(runtime, "check", "Check stored fixtures and raw contracts while paused")
    servers = sub(commands, "servers", "Server build administration").add_subparsers(
        dest="operation", required=True
    )
    discover = sub(
        servers,
        "discover",
        "Inspect upstream tool schemas using a disposable test connection",
    )
    discover.add_argument("profile")
    discover.add_argument("--synthetic", action="store_true")
    approve = sub(servers, "approve", "Test and approve a candidate server build")
    approve.add_argument("profile")
    approve.add_argument("--build", required=True)
    workspace = sub(
        commands, "workspace", "Execution history administration"
    ).add_subparsers(dest="operation", required=True)
    sub(workspace, "pause", "Pause dispatch")
    sub(workspace, "resume", "Resume verified history")
    sub(
        workspace, "acknowledge-loss", "Acknowledge incomplete restored history"
    ).add_argument("--reason", required=True)
    grants = sub(
        commands, "grants", "List or change actors' permissions"
    ).add_subparsers(dest="operation", required=True)
    sub(grants, "list", "List every actor's permissions, email and token presence")
    grant = sub(
        grants,
        "apply",
        "Change an actor's permissions, token (read from an environment "
        "variable) or email address; what you leave out stays as it is",
    )
    grant.add_argument("actor")
    permissions = grant.add_mutually_exclusive_group()
    permissions.add_argument(
        "--permission",
        action="append",
        help="Replace the actor's permissions with those given",
    )
    permissions.add_argument(
        "--no-permissions", action="store_true", help="Remove every permission"
    )
    grant.add_argument("--token-env")
    grant.add_argument(
        "--email", help="Let this address sign in to the console with emailed codes"
    )
    agents = sub(
        commands, "agents", "List or disconnect agents connected with OAuth"
    ).add_subparsers(dest="operation", required=True)
    sub(agents, "list", "List your connected agents, or every actor's as administrator")
    sub(agents, "disconnect", "End an agent's access").add_argument("session")
    audit = sub(
        commands, "audit", "Inspect recorded administrative actions"
    ).add_subparsers(dest="operation", required=True)
    events = sub(audit, "list", "List audit events, newest first")
    events.add_argument("--action", help="Only events of this action, e.g. grant")
    events.add_argument("--limit", type=int, default=50, help="1 to 200 (default 50)")
    events.add_argument(
        "--before", help="Continue after this event ID, the previous page's next"
    )
    sub(
        commands, "migrate", "Apply database schema migrations from the installed build"
    )
    doctor = sub(
        commands,
        "doctor",
        "Check this host before starting or after upgrading the services",
    )
    doctor.epilog = (
        "Run it as the service account with the workspace's environment file "
        "loaded. It changes nothing, so it is safe beside running services. "
        "Exit code 1 means at least one check failed."
    )
    browser = sub(commands, "browser", "The bundled browser server").add_subparsers(
        dest="operation", required=True
    )
    sub(
        browser,
        "install",
        "Download the headless Chromium that the browser tools drive. Run it "
        "after installing or upgrading Orcheo, as the installing user.",
    )
    bootstrap = sub(commands, "init", "Initialize a new empty workspace")
    bootstrap.add_argument("--actor", default="operator")
    server = sub(commands, "serve", "Start the private API")
    server.add_argument(
        "--port",
        type=int,
        help="Loopback port (default ORCHEO_PORT, else 8745). Give each "
        "workspace on a host its own port.",
    )
    server.add_argument(
        "--synthetic", action="store_true", help="Controlled test processes only"
    )
    worker = sub(commands, "worker", "Start the designated host worker")
    worker.add_argument("--once", action="store_true")
    worker.add_argument(
        "--synthetic", action="store_true", help="Controlled test processes only"
    )
    build = sub(commands, "build-digest", "Hash reviewed server build artifacts")
    build.add_argument("profile")
    mcp = sub(
        commands,
        "mcp",
        "Serve authoring and operating tools to an AI agent over MCP stdio",
    )
    mcp.add_argument(
        "--channel",
        action="store_true",
        help="Forward workspace events to a Claude Code session as channel messages",
    )
    mcp.epilog = (
        "Offline tools need nothing else. Tools that reach the workspace use "
        "ORCHEO_URL, or ORCHEO_PORT on this host, and ORCHEO_TOKEN like other "
        "commands, and the server lists only those the token's grant allows. With --channel, the server "
        "declares the claude/channel capability to clients that use "
        "initialize and forwards each event it receives."
    )
    return root


def source_file(path):
    try:
        data = Path(path).read_bytes()
        if len(data) > MAX_BYTES:
            raise Diagnostic("PAYLOAD_LIMIT")
        return data.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise Diagnostic("INVALID_SOURCE") from exc


def companion(path):
    return Path(path).with_suffix(".lock.json")


def local_catalog():
    path = os.environ.get("ORCHEO_CATALOG")
    if not path:
        return Catalog()
    snapshot = read_json(path)
    return Catalog(snapshot["manifests"], snapshot["recommended"])


def workspace_catalog():
    """The workspace's catalog when a token can read it, so that `nodes` finds
    remote servers' tools, and else the local one."""
    if os.environ.get("ORCHEO_CATALOG") or not os.environ.get("ORCHEO_TOKEN"):
        return local_catalog()
    try:
        snapshot = api("GET", "/packages", timeout=10)
        return Catalog(snapshot["manifests"], snapshot["recommended"])
    except Exception:
        return local_catalog()


def local_compile(args):
    source = source_file(args.source)
    lock = None
    if not args.no_lock and (args.lock or companion(args.source).exists()):
        lock = read_json(args.lock or companion(args.source))
        compiled = compile_locked(source, args.source, lock)
    else:
        compiled = compile_source(source, args.source, local_catalog())
    return compiled, lock


def fixture_files(paths):
    result = {}
    for value in paths:
        path = Path(value)
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
        if not files:
            raise Diagnostic("FIXTURES_REQUIRED")
        for file in files:
            if file.name in result:
                raise Diagnostic("DUPLICATE_FIXTURE_NAME")
            result[file.name] = read_json(file)
    return result


def trigger_approval(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--approval", help="The write approval as JSON text")
    group.add_argument(
        "--approval-file",
        metavar="JSON_FILE",
        help="The write approval from orcheo recipes preview --approval-out",
    )


def approval_argument(args):
    if args.approval_file:
        try:
            return read_json(args.approval_file)
        except Diagnostic:
            raise Diagnostic("INVALID_WRITE_APPROVAL") from None
    try:
        return parse_json(args.approval) if args.approval else None
    except ValueError:
        raise Diagnostic("INVALID_WRITE_APPROVAL") from None


def secret_from(variable):
    secret = os.environ.get(variable)
    if not secret:
        raise Diagnostic("CREDENTIAL_REQUIRED", variable=variable)
    return secret


def triggers_command(args):
    path = "/triggers"
    if args.operation == "list":
        return api("GET", path)
    if args.operation == "create":
        recipe, revision = revision_parts(args.revision)
        body = {
            "recipe": recipe,
            "revision": revision,
            "inputs": read_json(args.input) if args.input else {},
        }
        reviewed = approval_argument(args)
        if reviewed is not None:
            body["approval"] = reviewed
        if args.schedule:
            if args.secret_env:
                raise Diagnostic("INVALID_TRIGGER")
            body["schedule"] = {"cron": args.schedule, "timezone": args.timezone}
        else:
            if not args.secret_env:
                raise Diagnostic("CREDENTIAL_REQUIRED", variable="--secret-env")
            body["webhook"] = read_json(args.webhook)
            body["secret"] = secret_from(args.secret_env)
        return api("POST", path, body)
    path += "/" + quote(args.id, safe="")
    if args.operation == "get":
        return api("GET", path)
    if args.operation == "delete":
        return api("DELETE", path)
    if args.operation == "rotate-secret":
        return api("POST", path + "/secret", {"secret": secret_from(args.secret_env)})
    if args.operation == "firings":
        query = {"limit": str(args.limit)}
        if args.before:
            query["before"] = args.before
        return api("GET", path + "/firings?" + urlencode(query))
    if args.operation == "map":
        headers = {}
        for item in args.header:
            name, separator, value = item.partition(":")
            if not separator or not name.strip():
                raise Diagnostic("INVALID_HEADER", header=item)
            headers[name.strip()] = value.strip()
        return api(
            "POST",
            path + "/map",
            {"delivery": read_json(args.delivery), "headers": headers},
        )
    body = {}
    if args.pause or args.resume:
        body["paused"] = bool(args.pause)
    if args.revision:
        body["revision"] = args.revision
    reviewed = approval_argument(args)
    if reviewed is not None:
        body["approval"] = reviewed
    if args.input:
        body["inputs"] = read_json(args.input)
    if args.webhook:
        body["webhook"] = read_json(args.webhook)
    if args.schedule or args.timezone:
        current = api("GET", path).get("schedule")
        if current is None:
            raise Diagnostic("INVALID_TRIGGER")
        body["schedule"] = {
            "cron": args.schedule or current["cron"],
            "timezone": args.timezone or current["timezone"],
        }
    return api("PATCH", path, body)


def revision_parts(value):
    recipe, separator, revision = value.partition("@")
    if not separator or not recipe or not revision:
        raise Diagnostic("EXACT_REVISION_REQUIRED")
    return recipe, revision


def api_port():
    """The workspace's loopback port, which `serve` binds and clients call."""
    try:
        port = int(os.environ.get("ORCHEO_PORT", "8745"))
    except ValueError:
        raise Diagnostic("SERVICE_CONFIGURATION_REQUIRED", exit_code=1) from None
    if not 0 < port < 65536:
        raise Diagnostic("INVALID_PORT", exit_code=2)
    return port


def api_url():
    """ORCHEO_URL, or else this host's API at the workspace's port."""
    url = os.environ.get("ORCHEO_URL") or f"http://127.0.0.1:{api_port()}"
    return url.rstrip("/")


def api(method, path, body=None, *, timeout=120):
    token = os.environ.get("ORCHEO_TOKEN")
    if not token:
        raise Diagnostic("CREDENTIAL_REQUIRED", exit_code=3)
    url = api_url() + path
    req = Request(
        url,
        method=method,
        data=canonical(body) if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        try:
            response = urlopen(req, timeout=timeout)
        except HTTPError as exc:
            # An error reply carries the API's envelope too.
            response = exc
        with response:
            result = parse_json(response.read())
        succeeded = result["ok"]
    except (URLError, OSError, ValueError, KeyError, TypeError):
        # No reply, or not the API's, such as a proxy's error page.
        raise Diagnostic("SERVICE_UNAVAILABLE", exit_code=1) from None
    if not succeeded:
        detail = result["diagnostics"][0]
        raise Diagnostic(
            detail["code"],
            exit_code=result.get("exitCode", 1),
            **{key: value for key, value in detail.items() if key != "code"},
        )
    return result["data"]


def load_config(path):
    try:
        with open(path, "rb") as file:
            return (
                tomllib.load(file)
                if str(path).endswith(".toml")
                else parse_json(file.read())
            )
    except (OSError, ValueError):
        raise Diagnostic("INVALID_CONFIG") from None


def local_service():
    from .remotes import configured_clients
    from .service import Service
    from .storage import Storage

    try:
        profiles = (
            load_config(os.environ["ORCHEO_PROFILES"])["profiles"]
            if "ORCHEO_PROFILES" in os.environ
            else {}
        )
        storage = Storage(
            os.environ["ORCHEO_DSN"],
            os.environ.get("ORCHEO_WORKSPACE", "default"),
            os.environ["ORCHEO_STATE_DIR"],
        )
        return Service(
            storage,
            os.environ["ORCHEO_PAYLOAD_KEY"],
            profiles,
            retention_seconds=int(
                os.environ.get("ORCHEO_PAYLOAD_RETENTION_SECONDS", "604800")
            ),
            run_timeout=int(os.environ.get("ORCHEO_RUN_TIMEOUT_SECONDS", "600")),
            credential_key=os.environ.get("ORCHEO_CREDENTIAL_KEY") or None,
            public_url=os.environ.get("ORCHEO_PUBLIC_URL") or None,
            oauth_clients=configured_clients(os.environ),
        )
    except (KeyError, ValueError):
        raise Diagnostic("SERVICE_CONFIGURATION_REQUIRED", exit_code=1) from None


def command(args):
    name = args.command
    if name == "packages":
        if args.operation == "snapshot":
            snapshot = api("GET", "/packages")
            write_json(args.out, snapshot)
            return {"catalogFile": args.out}, [], 0
        return (
            api(
                "POST",
                "/packages",
                {"manifest": read_json(args.manifest), "recommend": args.recommend},
            ),
            [],
            0,
        )
    if name == "nodes":
        catalog = workspace_catalog()
        data = (
            catalog.search(args.query)
            if args.operation == "search"
            else catalog.show(args.tool, args.version)
        )
        return data, [], 0
    if name in ("schema", "validate", "preview", "test", "publish"):
        compiled, lock = local_compile(args)
        if name == "schema":
            return compiled.plan["inputs"], compiled.diagnostics, 0
        if name == "validate":
            return (
                {"recipe": compiled.recipe, "planDigest": compiled.digest},
                compiled.diagnostics,
                0,
            )
        if name == "preview":
            return (
                preview(compiled, read_json(args.input) if args.input else None, lock),
                compiled.diagnostics,
                0,
            )
        if name == "test":
            results = asyncio.run(
                test_fixtures(
                    compiled.plan, compiled.manifests, fixture_files(args.fixture)
                )
            )
            data = results[0] if len(results) == 1 else {"fixtures": results}
            return data, [], 0 if all(value["ok"] for value in results) else 2
        if not lock:
            raise Diagnostic("LOCK_REQUIRED")
        result = api(
            "POST",
            f"/recipes/{quote(compiled.recipe)}/revisions",
            {
                "source": compiled.source,
                "base": args.base,
                "lock": lock,
                "accepted": args.accept_pin_changes,
                "fixtures": fixture_files(args.fixture),
                "planDigest": compiled.digest,
            },
        )
        lock_out = args.lock_out or companion(args.source)
        write_json(lock_out, result.pop("lock"))
        return {**result, "lockFile": str(lock_out)}, [], 0
    if name == "recipes":
        if args.operation == "resolve":
            source = source_file(args.source)
            compiler = Compiler(source, args.source)
            compiler.parse()
            recipe = compiler.root[0]
            refresh = ["*"] if args.refresh_pins == [] else args.refresh_pins
            result = api(
                "POST",
                f"/recipes/{quote(recipe)}/resolve",
                {
                    "source": source,
                    "base": args.base,
                    "refresh": refresh,
                    "refreshPolicies": args.refresh_policies,
                },
            )
            write_json(args.lock_out, result.pop("lock"))
            return {**result, "lockFile": args.lock_out}, [], 0
        if args.operation == "history":
            return api("GET", f"/recipes/{quote(args.recipe)}/revisions"), [], 0
        if args.operation == "list":
            return api("GET", "/recipes"), [], 0
        recipe, revision = revision_parts(args.revision)
        if args.operation == "preview":
            result = api(
                "POST",
                f"/recipes/{quote(recipe)}/revisions/{quote(revision)}/preview",
                {"inputs": read_json(args.input)} if args.input else {},
            )
            if args.approval_out:
                write_json(args.approval_out, result["approval"])
                result["approvalFile"] = args.approval_out
            # A revision that can't run now is reported like a blocked
            # compatibility check, so a deployment script stops here.
            if not result["readiness"]["executable"]:
                return result, [result["readiness"]["blocked"]], 3
            return result, [], 0
        record = api("GET", f"/recipes/{quote(recipe)}/revisions/{quote(revision)}")
        path = Path(args.out)
        path.write_bytes(record["source"].encode())
        lock_out = args.lock_out or companion(path)
        write_json(lock_out, record["lock"])
        fixtures_out = Path(args.fixtures_out or path.with_suffix(".fixtures"))
        fixtures_out.mkdir(parents=True, exist_ok=True)
        for file, value in record["fixtures"].items():
            write_json(fixtures_out / file, value)
        return (
            {
                "recipe": recipe,
                "revision": revision,
                "sourceFile": str(path),
                "lockFile": str(lock_out),
                "fixtures": [str(fixtures_out / file) for file in record["fixtures"]],
            },
            [],
            0,
        )
    if name == "runs":
        if args.operation == "new-key":
            epoch = api("GET", "/workspace/epoch")["epoch"]
            return {"key": f"{epoch}:{new_id()}"}, [], 0
        if args.operation == "list":
            query = {
                key: value
                for key, value in (
                    ("recipe", args.recipe),
                    ("state", args.state),
                    ("limit", str(args.limit)),
                    ("before", args.before),
                )
                if value is not None
            }
            return api("GET", "/runs?" + urlencode(query)), [], 0
        path = f"/runs/{quote(args.id)}"
        return (
            api("GET", path)
            if args.operation == "get"
            else api("POST", path + "/cancel", {}),
            [],
            0,
        )
    if name == "run":
        import math

        if not math.isfinite(args.timeout) or args.timeout < 0:
            raise Diagnostic("INVALID_WAIT_TIMEOUT")
        recipe, revision = revision_parts(args.revision)
        if args.approval_file:
            try:
                reviewed = read_json(args.approval_file)
            except Diagnostic:
                raise Diagnostic("INVALID_WRITE_APPROVAL") from None
        else:
            try:
                reviewed = parse_json(args.approval) if args.approval else None
            except ValueError:
                raise Diagnostic("INVALID_WRITE_APPROVAL") from None
        result = api(
            "POST",
            "/runs",
            {
                "recipe": recipe,
                "revision": revision,
                "inputs": read_json(args.input),
                "writes": args.allow_write,
                "approval": reviewed,
                "key": args.key,
            },
        )
        if not args.wait:
            return result, [], 0
        deadline = time.monotonic() + args.timeout
        while result["state"] in ("queued", "running"):
            if time.monotonic() >= deadline:
                return result, [], 6
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))
            result = api("GET", f"/runs/{quote(result['id'])}")
        return (
            result,
            [],
            {"succeeded": 0, "failed": 4, "cancelled": 4, "unknown": 5}[
                result["state"]
            ],
        )
    if name == "triggers":
        return triggers_command(args), [], 0
    if name == "connections":
        if args.operation == "list":
            return api("GET", "/connections"), [], 0
        if args.operation == "new-id":
            return api("GET", "/connections/new-id"), [], 0
        return (
            api(
                "POST",
                "/connections",
                {
                    "connections": load_config(args.config)["connections"],
                    "dryRun": args.dry_run,
                    "acceptImpact": args.accept_impact,
                },
            ),
            [],
            0,
        )
    if name == "runtime":
        result = api("POST", "/runtime/check", {})
        return (
            result,
            [],
            0 if result["contractTestsPassed"] and not result["blocked"] else 3,
        )
    if name == "servers":
        if args.operation == "discover":
            from .mcp import StdioSession, build_digest, fingerprint, launch, PROTOCOL

            profile = load_config(os.environ["ORCHEO_PROFILES"])["profiles"][
                args.profile
            ]
            build = build_digest(profile)
            command, env = launch(
                profile,
                {"package": profile["package"], "build": build},
                testing=True,
                synthetic=args.synthetic,
            )
            session = StdioSession(command, env, profile.get("timeout", 30))
            try:
                session.verify({})
                return (
                    {
                        "build": build,
                        "protocol": PROTOCOL,
                        "toolListNotifications": session.notifications,
                        "tools": [
                            {
                                "name": name,
                                "inputSchema": tool["inputSchema"],
                                "outputSchema": tool.get("outputSchema"),
                                "fingerprint": fingerprint(tool),
                            }
                            for name, tool in sorted(session.schemas.items())
                        ],
                    },
                    [],
                    0,
                )
            finally:
                session.close()
        result = api(
            "POST", f"/servers/{quote(args.profile)}/approve", {"build": args.build}
        )
        return result, [], 0 if result["approved"] else 3
    if name == "workspace":
        return (
            api(
                "POST",
                f"/workspace/{args.operation}",
                {"reason": args.reason} if args.operation == "acknowledge-loss" else {},
            ),
            [],
            0,
        )
    if name == "grants":
        if args.operation == "list":
            return api("GET", "/grants"), [], 0
        return (
            api(
                "POST",
                "/grants",
                {
                    "actor": args.actor,
                    "permissions": [] if args.no_permissions else args.permission,
                    "credential": None
                    if args.token_env is None
                    else secret_from(args.token_env),
                    "email": args.email,
                },
            ),
            [],
            0,
        )
    if name == "audit":
        query = {
            key: value
            for key, value in (
                ("action", args.action),
                ("limit", str(args.limit)),
                ("before", args.before),
            )
            if value is not None
        }
        return api("GET", "/audit?" + urlencode(query)), [], 0
    if name == "agents":
        if args.operation == "list":
            return {"agents": api("GET", "/auth/agents")}, [], 0
        return (
            api("POST", f"/auth/agents/{quote(args.session, safe='')}/disconnect", {}),
            [],
            0,
        )
    if name == "build-digest":
        from .mcp import build_digest

        profiles = load_config(os.environ["ORCHEO_PROFILES"])["profiles"]
        return {"build": build_digest(profiles[args.profile])}, [], 0
    if name == "browser":
        from .bundled import install

        return install(), [], 0
    if name == "doctor":
        from .doctor import diagnose

        data, diagnostics, code = diagnose()
        return data, diagnostics, code
    service = local_service()
    if name == "migrate":
        service.storage.migrate()
        return {"schemaVersion": 6}, [], 0
    if name == "init":
        from .service import token_hash

        token = os.environ.get("ORCHEO_TOKEN")
        if not token:
            raise Diagnostic("CREDENTIAL_REQUIRED", exit_code=3)
        service.storage.initialize(
            args.actor, token_hash(token), ["read", "publish", "execute", "administer"]
        )
        return {"workspace": service.workspace}, [], 0
    if name == "serve":
        from .api import serve

        port = api_port() if args.port is None else args.port
        if not 0 < port < 65536:
            raise Diagnostic("INVALID_PORT", exit_code=2)
        serve(service, port=port, synthetic=args.synthetic)
    if name == "worker":
        from .worker import Worker

        Worker(service, synthetic=args.synthetic).serve(once=args.once)
    return {}, [], 0


def main():
    argv = [arg for arg in sys.argv[1:] if arg != "--json"]
    try:
        args = parser().parse_args(argv)
        if args.command == "mcp":
            # The protocol owns stdout, so no result envelope follows.
            from .mcp_server import serve_stdio

            return serve_stdio(channel=args.channel)
        data, diagnostics, code = command(args)
        response = envelope(data, diagnostics, ok=code == 0)
    except Diagnostic as exc:
        response, code = envelope(diagnostics=[exc.data], ok=False), exc.exit_code
    except KeyboardInterrupt:
        response, code = envelope(diagnostics=[{"code": "INTERRUPTED"}], ok=False), 1
    except (OSError, KeyError, ValueError, TypeError):
        response, code = (
            envelope(diagnostics=[{"code": "INVALID_OR_UNAVAILABLE_DATA"}], ok=False),
            2,
        )
    except Exception:
        response, code = (
            envelope(diagnostics=[{"code": "OPERATIONAL_FAILURE"}], ok=False),
            1,
        )
    sys.stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
