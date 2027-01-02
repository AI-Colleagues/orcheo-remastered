"""Machine-readable command line interface for offline authoring and operations."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tomllib
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from . import __version__
from .catalog import Catalog
from .compiler import compile_locked, compile_source, preview
from .defaults import DEFAULT_API_PORT
from .core import (
    Diagnostic,
    MAX_BYTES,
    canonical,
    envelope,
    parse_json,
    read_json,
    write_json,
)
from .runtime import test_fixtures


WORKFLOW_HELP = """Workflow shape (replace the illustrative tool selector using nodes search/show):
  from orcheo import END, START, Input, StateGraph, state, tool
  operation = tool("package.tool_name", version="1.0.0", connection="alias")
  graph = StateGraph(inputs={"value": Input(str, min_length=1)})
  graph.add_node("read", operation(value=state.value))
  graph.add_edge(START, "read")
  graph.add_edge("read", END)
  workflow = graph.compile(name="my-workflow", output={"result": state.read})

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
    parser.add_argument("--defaults", metavar="JSON_FILE", help="Input defaults; otherwise use the source's .defaults.json companion if present")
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
        description="Check MCP workflows offline and administer an Orcheo service.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Offline authoring workflow:
  orcheo nodes search <keyword> --json          Discover candidate tools
  orcheo nodes show <qualified-tool> --json    Inspect a specific contract and example
  orcheo validate workflow.py --json             Check an existing workflow before editing
  orcheo preview workflow.py --json              Show the planned calls
  orcheo test workflow.py --fixture fixtures --json
For fixture syntax use orcheo test --help; for workflow syntax use orcheo validate --help.
These commands work with the bundled catalog in a clean directory, with no server.
With ORCHEO_TOKEN and the API running, nodes also covers the workspace's remote
tools.

Publishing, running and triggers are in the web console and the MCP tools. This
CLI checks workflows offline and administers a service.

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
    show.add_argument("--manifest-digest", help="Exact manifest digest from nodes search")
    for name in ("schema", "validate", "preview", "test"):
        offline = sub(commands, name, "Offline " + name)
        offline.formatter_class = argparse.RawDescriptionHelpFormatter
        source_options(offline, fixtures=name == "test", inputs=name == "preview")
        offline.epilog = WORKFLOW_HELP if name != "test" else FIXTURE_HELP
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
    discover_mode = discover.add_mutually_exclusive_group()
    discover_mode.add_argument("--synthetic", action="store_true")
    discover_mode.add_argument("--development", action="store_true",
                               help="Inspect a local server without Linux confinement")
    approve = sub(servers, "approve", "Test and approve a candidate server build")
    approve.add_argument("profile")
    approve.add_argument("--build", required=True)
    remove = sub(servers, "remove", "Remove a host-managed local server")
    remove.add_argument("name", help="Host profile name")
    remove.add_argument("--workspace", help="Workspace to remove the connection from")
    remove.add_argument("--connection-id", help="Select a connection if the profile is used more than once")
    remove.add_argument("--env-file", help="Service environment file for direct host access")
    remove.add_argument("--development", action="store_true", help=argparse.SUPPRESS)
    remove.add_argument("--keep-profile", action="store_true", help="Keep the host profile for other workspaces")
    remove.add_argument("--dry-run", action="store_true", help="Preview removal and affected revisions")
    remove.add_argument("--accept-impact", help="Impact digest from the preview")
    remove.add_argument("--yes", action="store_true", help="Confirm removal without prompting")
    add = sub(servers, "add", "Discover, review and register a host stdio server")
    add.add_argument("name")
    add.add_argument("--artifact", action="append", default=[],
                     help="Absolute file or directory to include in the build (repeatable)")
    add.add_argument("--read-only-path", action="append", default=[],
                     help="Additional absolute sandbox mount (repeatable)")
    add.add_argument("--network", action="store_true",
                     help="Allow host network access and mount system DNS and CA paths in production")
    add.add_argument("--test-command-json", help="JSON argv for a disposable offline test server")
    add.add_argument("--credential-env", help="Environment variable used by the server for its secret")
    add.add_argument("--secret-id", help="Existing workspace secret ID")
    add.add_argument("--worker-unit", help="Systemd worker unit to stop and start for verification")
    add.add_argument("--development", action="store_true", help=argparse.SUPPRESS)
    add.add_argument("--install", action="store_true",
                     help="Run the source definition's installation command even if the launcher exists")
    add.add_argument("--replace", action="store_true",
                     help="Stage a replacement for an existing profile while execution is paused")
    add.add_argument("--trust-definition", action="store_true",
                     help="Approve the discovered definition's artifact and mount paths")
    add.add_argument("--use-definition-verification", action="store_true",
                     help="Trust and use the server definition's verification command and review")
    add_review = add.add_mutually_exclusive_group()
    add_review.add_argument("--review", help="Read reviewed tool selections and cases from a JSON file")
    add_review.add_argument("--preview", action="store_true", help="Show discovered tools without registering")
    profiles = sub(commands, "profiles", "Host profile registry administration").add_subparsers(
        dest="operation", required=True
    )
    migrate = sub(profiles, "migrate", "Copy a profile registry to a new TOML file")
    migrate.add_argument("source", help="Existing JSON or TOML profile registry")
    migrate.add_argument("destination", help="New TOML file; must not already exist")
    workspace = sub(
        commands, "workspace", "Execution history administration"
    ).add_subparsers(dest="operation", required=True)
    sub(workspace, "pause", "Pause dispatch")
    sub(workspace, "resume", "Resume verified history")
    sub(workspace, "status", "Show the workspace execution state")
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
    deploy = sub(commands, "deploy", "Manage an Ubuntu installation").add_subparsers(
        dest="operation", required=True
    )
    from .deploy import add_arguments

    add_arguments(deploy)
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
    bootstrap.add_argument("--email", default=os.environ.get("ORCHEO_BOOTSTRAP_EMAIL"),
                           help="Email address for the initial administrator")
    server = sub(commands, "serve", "Start the private API")
    server.add_argument(
        "--port",
        type=int,
        help=f"Loopback port (default ORCHEO_PORT, else {DEFAULT_API_PORT}). Give each "
        "workspace on a host its own port.",
    )
    server_mode = server.add_mutually_exclusive_group()
    server_mode.add_argument(
        "--synthetic", action="store_true", help="Controlled test processes only"
    )
    server_mode.add_argument(
        "--development", action="store_true", help="Use the unconfined local development runtime"
    )
    server.add_argument(
        "--dev-reload", action="store_true",
        help="Enable browser refresh when the development launcher restarts the API",
    )
    worker = sub(commands, "worker", "Start the designated host worker")
    worker.add_argument("--once", action="store_true")
    worker_mode = worker.add_mutually_exclusive_group()
    worker_mode.add_argument(
        "--synthetic", action="store_true", help="Controlled test processes only"
    )
    worker_mode.add_argument(
        "--development", action="store_true", help="Use the unconfined local development runtime"
    )
    sub(commands, "beat", "Publish queued runs and fire due schedules")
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
    return Catalog.from_snapshot(snapshot)


def workspace_catalog():
    """The workspace's catalog when a token can read it, so that `nodes` finds
    remote servers' tools, and else the local one."""
    if os.environ.get("ORCHEO_CATALOG") or not os.environ.get("ORCHEO_TOKEN"):
        return local_catalog()
    try:
        snapshot = api("GET", "/packages", timeout=10)
        return Catalog.from_snapshot(snapshot)
    except Exception:
        return local_catalog()


def local_compile(args):
    source = source_file(args.source)
    defaults_path = Path(args.defaults) if args.defaults else Path(args.source).with_suffix(".defaults.json")
    defaults = read_json(defaults_path) if args.defaults or defaults_path.exists() else None
    if defaults_path.exists() and not isinstance(defaults, dict):
        raise Diagnostic("INVALID_INPUT", path="/defaults")
    lock = None
    if not args.no_lock and (args.lock or companion(args.source).exists()):
        lock = read_json(args.lock or companion(args.source))
        compiled = compile_locked(source, args.source, lock, defaults)
    else:
        compiled = compile_source(source, args.source, local_catalog(), defaults=defaults)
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


def secret_from(variable):
    secret = os.environ.get(variable)
    if not secret:
        raise Diagnostic("CREDENTIAL_REQUIRED", variable=variable)
    return secret


def api_port():
    """The workspace's loopback port, which `serve` binds and clients call."""
    try:
        port = int(os.environ.get("ORCHEO_PORT", DEFAULT_API_PORT))
    except ValueError:
        raise Diagnostic("SERVICE_CONFIGURATION_REQUIRED", exit_code=1) from None
    if not 0 < port < 65536:
        raise Diagnostic("INVALID_PORT", exit_code=2)
    return port


def api_url():
    """Resolve an explicit URL or the local API for the selected workspace."""
    url = os.environ.get("ORCHEO_URL")
    if not url:
        url = f"http://127.0.0.1:{api_port()}"
        workspace = os.environ.get("ORCHEO_WORKSPACE")
        if os.environ.get("ORCHEO_SHARED_WORKSPACES") == "1" and workspace:
            from .workspaces import valid_id

            if not valid_id(workspace):
                raise Diagnostic("INVALID_INPUT", exit_code=2)
            url += "/w/" + workspace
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


def local_service(workspace=None, *, development=False):
    from .remotes import configured_clients
    from .service import Service
    from .storage import Storage

    try:
        from .profile_store import (
            ProfileStore, configured_profile_path, development_profile_path, read_profiles,
        )

        profile_path = os.environ.get("ORCHEO_PROFILES")
        if not profile_path and development:
            profile_path = development_profile_path()
        if not profile_path:
            profile_path = configured_profile_path()
        profiles = ProfileStore(profile_path, read_profiles(profile_path)) if profile_path else {}
        storage = Storage(
            os.environ["ORCHEO_DSN"],
            workspace or os.environ.get("ORCHEO_WORKSPACE", "default"),
            os.environ["ORCHEO_STATE_DIR"],
        )
        service = Service(
            storage,
            os.environ["ORCHEO_PAYLOAD_KEY"],
            profiles,
            retention_seconds=int(
                os.environ.get("ORCHEO_PAYLOAD_RETENTION_SECONDS", "604800")
            ),
            run_timeout=int(os.environ.get("ORCHEO_RUN_TIMEOUT_SECONDS", "600")),
            tool_concurrency=int(os.environ.get("ORCHEO_TOOL_CONCURRENCY", "8")),
            credential_key=os.environ.get("ORCHEO_CREDENTIAL_KEY") or None,
            public_url=os.environ.get("ORCHEO_PUBLIC_URL") or None,
            oauth_clients=configured_clients(os.environ),
        )
        service.shared_workspaces = os.environ.get("ORCHEO_SHARED_WORKSPACES") == "1"
        return service
    except (KeyError, ValueError):
        raise Diagnostic("SERVICE_CONFIGURATION_REQUIRED", exit_code=1) from None


def command(args):
    name = args.command
    if name == "deploy":
        from .deploy import execute

        return execute(args)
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
            else catalog.show(args.tool, args.version, args.manifest_digest)
        )
        return data, [], 0
    if name in ("schema", "validate", "preview", "test"):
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
        results = asyncio.run(
            test_fixtures(compiled.plan, compiled.manifests, fixture_files(args.fixture))
        )
        data = results[0] if len(results) == 1 else {"fixtures": results}
        return data, [], 0 if all(value["ok"] for value in results) else 2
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
        if args.operation == "remove":
            from .server_registration import remove_server

            return remove_server(args), [], 0
        if args.operation == "add":
            from .server_registration import add_server

            return add_server(args, api), [], 0
        if args.operation == "discover":
            from .mcp import (StdioSession, build_digest, discovery_identity, fingerprint, launch, PROTOCOL,
                              verify_production_tools)

            from .profile_store import read_profiles, require_profile_path

            profile = read_profiles(require_profile_path())[args.profile]
            build = build_digest(profile)
            command, env = launch(
                profile,
                {"package": profile["package"], "build": build},
                testing=True,
                synthetic=args.synthetic,
                development=args.development,
            )
            identity = discovery_identity(development=args.development, synthetic=args.synthetic)
            session = StdioSession(command, env, profile.get("timeout", 30), process_identity=identity)
            try:
                session.verify({})
                production_notifications = verify_production_tools(
                    profile, {"package": profile["package"], "build": build},
                    session.schemas, synthetic=args.synthetic, development=args.development,
                    process_identity=identity,
                )
                return (
                    {
                        "build": build,
                        "protocol": PROTOCOL,
                        "toolListNotifications": (session.notifications if production_notifications is None
                                                  else production_notifications),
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
        if args.operation == "status":
            return api("GET", "/workspace"), [], 0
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
    if name == "profiles":
        from .profile_store import migrate_profiles

        migrate_profiles(args.source, args.destination)
        return {"destination": args.destination}, [], 0
    if name == "build-digest":
        from .mcp import build_digest
        from .profile_store import read_profiles, require_profile_path

        profiles = read_profiles(require_profile_path())
        return {"build": build_digest(profiles[args.profile])}, [], 0
    if name == "browser":
        from .bundled import install

        return install(), [], 0
    if name == "doctor":
        from .doctor import diagnose

        data, diagnostics, code = diagnose()
        return data, diagnostics, code
    service = local_service(development=getattr(args, "development", False))
    if name in ("serve", "worker"):
        service.development = args.development
    if name == "migrate":
        from .storage import SCHEMA_VERSION

        service.storage.migrate()
        return {"schemaVersion": SCHEMA_VERSION}, [], 0
    if name == "init":
        from .service import check_grant_token, token_hash

        token = os.environ.get("ORCHEO_TOKEN")
        if not token:
            raise Diagnostic("CREDENTIAL_REQUIRED", exit_code=3)
        check_grant_token(token)
        email = None
        if args.email:
            from .auth import normalize_email

            email = normalize_email(args.email)
        service.storage.initialize(
            args.actor, token_hash(token), ["read", "publish", "execute", "administer"], email=email
        )
        return {"workspace": service.workspace}, [], 0
    if name == "serve":
        from .api import serve

        port = api_port() if args.port is None else args.port
        if not 0 < port < 65536:
            raise Diagnostic("INVALID_PORT", exit_code=2)
        serve(service, port=port, synthetic=args.synthetic, dev_reload=args.dev_reload)
    if name == "worker":
        from .workflow_tasks import serve_worker

        serve_worker(service, synthetic=args.synthetic, once=args.once)
    if name == "beat":
        from .workflow_tasks import serve_beat

        serve_beat()
    return {}, [], 0


def main():
    raw = sys.argv[1:]
    server_command = []
    if "servers" in raw and "add" in raw and "--" in raw:
        split = raw.index("--")
        raw, server_command = raw[:split], raw[split + 1:]
    argv = [arg for arg in raw if arg != "--json"]
    try:
        args = parser().parse_args(argv)
        if args.command == "servers" and args.operation == "remove":
            from .server_registration import load_host_environment

            load_host_environment(args)
        if args.command == "servers" and args.operation == "add":
            from .server_registration import configure_add_environment, load_host_environment

            configure_add_environment(args)
            if args.replace and args.development:
                args.env_file = None
                load_host_environment(args)
            args.server_command = server_command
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
