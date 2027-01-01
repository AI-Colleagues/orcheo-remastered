"""Checks for the MCP server that lets agents author and operate recipes.

Protocol, offline tool and transport checks run without PostgreSQL, using a
stand-in API where a tool reaches the workspace. The end-to-end check drives
the real API and worker, so like test_service it needs ORCHEO_TEST_DSN.
"""

import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from example_catalog import EXAMPLE_CATALOG
from orcheo.api import create_server
from orcheo.cli import api
from orcheo.core import Diagnostic
from orcheo.mcp_server import (
    HINTS,
    LEGACY_VERSIONS,
    MODERN_VERSIONS,
    TOOLS,
    Server,
)

ROOT = Path(__file__).resolve().parents[1]


def test_item_limit_hint_explains_both_bounds():
    assert all(text in HINTS["ITEM_LIMIT"] for text in ("100 items", "10,000", "Reduce"))


@pytest.mark.parametrize("name,auth", [
    ("probe_remote_server", None),
    ("add_remote_connection", None),
    ("add_remote_connection", "token"),
    ("add_remote_connection", "oauth"),
])
@pytest.mark.parametrize("suffix", ["?access_token=SYNTHETIC_SECRET", "?x=1", "?"])
def test_remote_tools_reject_queries_before_forwarding(monkeypatch, name, auth, suffix):
    server = Server()
    monkeypatch.setattr(server, "visible", lambda: list(TOOLS.values()))
    monkeypatch.setattr(server, "api", lambda *a, **kw: pytest.fail("URL was forwarded"))
    arguments = {"url": "https://example.com/mcp" + suffix}
    if name == "add_remote_connection":
        arguments.update(package="example", alias="example")
    if auth:
        arguments["auth"] = auth
    result = call(server, name, arguments)
    assert result["isError"]
    assert result["structuredContent"]["diagnostics"][0]["code"] == "INVALID_REMOTE_URL"
    assert "SYNTHETIC_SECRET" not in json.dumps(result)


def test_remote_tool_validation_never_echoes_values(monkeypatch):
    server = Server()
    monkeypatch.setattr(server, "visible", lambda: list(TOOLS.values()))
    monkeypatch.setattr(server, "api", lambda *a, **kw: pytest.fail("Invalid input was forwarded"))
    secret = "SYNTHETIC_SECRET"
    for fields, path in [({"auth": secret}, "/arguments/auth"),
                         ({secret: "x"}, "/arguments"),
                         ({"auth": {secret: 1}}, "/arguments/auth")]:
        result = call(server, "add_remote_connection", {
            "url": "https://example.com/mcp", "package": "example", "alias": "example", **fields,
        })
        detail = result["structuredContent"]["diagnostics"][0]
        assert result["isError"] and detail["code"] == "INVALID_ARGUMENTS"
        assert detail["path"] == path
        assert secret not in json.dumps(result)


EXAMPLE = ROOT / "project/examples/release.py"
SOURCE = EXAMPLE.read_text()
FIXTURES = {
    path.name: json.loads(path.read_text())
    for path in sorted(EXAMPLE.with_name("fixtures").glob("*.json"))
}
META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
SERVER_INFO = "io.modelcontextprotocol/serverInfo"


@pytest.mark.parametrize("fixtures", [None, {}])
def test_publish_workflow_allows_no_fixtures(fixtures):
    from orcheo.mcp_server import publish_workflow

    args = {"source": SOURCE, "base": "new", "lock": "lock_0123456789abcdef"}
    if fixtures is not None:
        args["fixtures"] = fixtures
    for name in ("publish_workflow", "publish_recipe"):
        TOOLS[name].validator.validate(args)

    lock = {"plan": {"steps": {}}}
    sent = []
    server = SimpleNamespace(
        lock=lambda value: lock,
        compile=lambda source, value: SimpleNamespace(
            recipe="notes", source=source, digest="digest"
        ),
        api=lambda method, path, body: sent.append(body) or {"lock": lock},
        remember=lambda value: "lock_published",
    )
    publish_workflow(server, args, None)
    assert sent[0]["fixtures"] == {}
OFFLINE = [
    "search_nodes",
    "show_node",
    "validate_workflow",
    "preview_workflow",
    "test_workflow",
]
READ = [
    "workspace_status",
    "list_workflows",
    "list_revisions",
    "get_revision",
    "preview_revision",
    "list_runs",
    "get_run",
    "list_reminders",
    "get_reminder",
    "list_due_reminders",
    "list_mail_arrivals",
    "list_events",
    "list_connections",
    "list_connection_tools",
]
# Registered after the run tools, so listed after them.
TRIGGERS_READ = ["list_triggers"]
TRIGGERS_EXECUTE = ["activate_trigger", "promote_trigger", "create_schedule", "update_trigger", "delete_trigger"]
LEGACY_NAMES = {
    "validate_workflow": "validate_recipe",
    "preview_workflow": "preview_recipe",
    "test_workflow": "test_recipe",
    "list_workflows": "list_recipes",
    "resolve_workflow": "resolve_recipe",
    "publish_workflow": "publish_recipe",
}


def with_legacy(canonical):
    return canonical + [old for new, old in LEGACY_NAMES.items() if new in canonical]


STUB_TOKEN = "mcp-stub-token"


def message(method, params=None, id=1, meta=True):
    params = dict(params or {})
    if meta:
        params["_meta"] = META
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": params}


def ask(server, method, params=None, id=1, meta=True):
    return server.process(message(method, params, id, meta))


def call(server, name, arguments=None):
    response = ask(server, "tools/call", {"name": name, "arguments": arguments or {}})
    result = response["result"]
    assert result["resultType"] == "complete"
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result


def data(server, name, arguments=None):
    result = call(server, name, arguments)
    assert not result["isError"], result["structuredContent"]
    return result["structuredContent"]


def problem(server, name, arguments=None):
    result = call(server, name, arguments)
    assert result["isError"], result["structuredContent"]
    [detail] = result["structuredContent"]["diagnostics"]
    return detail


def test_workflow_diagnostics_use_synthetic_workflow_filename(offline):
    for name in ("validate_workflow", "validate_recipe", "preview_workflow"):
        detail = problem(offline, name, {"source": "workflow = ("})
        assert detail["code"] == "SYNTAX_ERROR"
        assert detail["source"]["file"] == "workflow.py"


def names(server, meta=True):
    return [
        tool["name"] for tool in ask(server, "tools/list", meta=meta)["result"]["tools"]
    ]


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.delenv("ORCHEO_TOKEN", raising=False)
    monkeypatch.setenv("ORCHEO_CATALOG", str(EXAMPLE_CATALOG))
    return Server()


def test_negotiates_stateless_and_legacy_revisions(offline):
    discovered = ask(offline, "server/discover")["result"]
    assert discovered["resultType"] == "complete"
    assert discovered["supportedVersions"] == list(MODERN_VERSIONS + LEGACY_VERSIONS)
    assert discovered["capabilities"] == {
        "tools": {},
        "resources": {"subscribe": True},
    }
    assert discovered["_meta"][SERVER_INFO]["name"] == "orcheo"
    assert discovered["cacheScope"] == "public" and discovered["ttlMs"] > 0
    assert "submit_run" in discovered["instructions"]

    listed = ask(offline, "tools/list")["result"]
    assert listed["cacheScope"] == "private" and listed["ttlMs"] > 0
    assert listed["_meta"][SERVER_INFO]["version"]

    # Stateless requests name their revision; nothing else selects one.
    missing = ask(offline, "tools/list", meta=False)["error"]
    assert missing["code"] == -32602
    unsupported = ask(
        offline,
        "tools/list",
        {"_meta": {**META, "io.modelcontextprotocol/protocolVersion": "1999-01-01"}},
        meta=False,
    )["error"]
    assert unsupported == {
        "code": -32022,
        "message": "Unsupported protocol version",
        "data": {
            "supported": list(MODERN_VERSIONS + LEGACY_VERSIONS),
            "requested": "1999-01-01",
        },
    }
    no_capabilities = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    assert (
        ask(offline, "tools/list", {"_meta": no_capabilities}, meta=False)["error"][
            "code"
        ]
        == -32602
    )

    initialized = ask(
        offline,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}},
        meta=False,
    )["result"]
    assert initialized["protocolVersion"] == "2025-06-18"
    assert initialized["capabilities"] == {
        "tools": {"listChanged": False},
        "resources": {"subscribe": False, "listChanged": False},
    }
    assert initialized["serverInfo"]["name"] == "orcheo"
    legacy = ask(offline, "tools/list", meta=False)["result"]
    assert "resultType" not in legacy and "ttlMs" not in legacy
    assert [tool["name"] for tool in legacy["tools"]] == with_legacy(OFFLINE)
    # A stateless request is still served as one in a legacy session.
    assert ask(offline, "tools/list")["result"]["resultType"] == "complete"
    later = ask(
        offline,
        "initialize",
        {"protocolVersion": "2099-01-01", "capabilities": {}},
        meta=False,
    )["result"]
    assert later["protocolVersion"] == LEGACY_VERSIONS[0]


def test_rejects_malformed_messages(offline):
    assert offline.handle(b"{not json")["error"]["code"] == -32700
    assert offline.handle(b"[" * 100_000 + b"]" * 100_000)["error"]["code"] == -32700
    batch = offline.process([message("tools/list")])
    assert batch["id"] is None and batch["error"]["code"] == -32600
    assert offline.process({"id": 1, "method": "tools/list"})["error"]["code"] == -32600
    assert ask(offline, "prompts/list")["error"]["code"] == -32601
    assert ask(offline, "ping", meta=False) == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert (
        offline.process(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": []}
        )["error"]["code"]
        == -32602
    )
    # Notifications and responses get no reply.
    assert (
        offline.process({"jsonrpc": "2.0", "method": "notifications/initialized"})
        is None
    )
    assert offline.process({"jsonrpc": "2.0", "id": 9, "result": {}}) is None
    assert ask(offline, "tools/call", {"name": "submit_run"})["error"]["code"] == -32602
    assert ask(offline, "tools/call", {"name": 3})["error"]["code"] == -32602
    assert (
        ask(offline, "tools/call", {"name": "nope", "arguments": {}})["error"]["code"]
        == -32602
    )


def test_offline_tools_author_without_a_server(offline):
    tools = ask(offline, "tools/list")["result"]["tools"]
    assert [tool["name"] for tool in tools] == with_legacy(OFFLINE)
    for tool in tools:
        assert tool["title"] and tool["description"]
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False
        assert tool["annotations"]["readOnlyHint"] is True

    matches = data(offline, "search_nodes", {"query": "release"})["matches"]
    assert "github_oauth.get_latest_release" in [match["tool"] for match in matches]
    contract = data(offline, "show_node", {"tool": "github_oauth.get_latest_release"})
    assert contract["version"].startswith("remote-") and contract["effect"] == "read"

    validated = data(offline, "validate_recipe", {"source": SOURCE})
    assert validated["recipe"] == "release-notes"
    assert validated["writeSet"] == ["save"]
    assert validated["inputs"]["required"] == ["owner", "repo"]
    assert len(validated["planDigest"]) == 64

    previewed = data(
        offline,
        "preview_recipe",
        {"source": SOURCE, "inputs": {"owner": "acme", "repo": "widget"}},
    )
    assert previewed["calls"][0]["args"] == {"owner": "acme", "repo": "widget"}
    assert previewed["calls"][1]["effect"] == "write"
    assert "approval" not in previewed

    tested = data(offline, "test_recipe", {"source": SOURCE, "fixtures": FIXTURES})
    assert tested["ok"] and len(tested["fixtures"]) == len(FIXTURES)
    wrong = {
        "success.json": {**FIXTURES["success.json"], "expectOutputs": {"tag": "x"}}
    }
    failed = data(offline, "test_recipe", {"source": SOURCE, "fixtures": wrong})
    assert not failed["ok"]
    assert failed["fixtures"][0]["diagnostics"] == [{"code": "FIXTURE_OUTPUT_MISMATCH"}]

    broken = problem(offline, "validate_recipe", {"source": "graph = 1\n"})
    assert broken["code"]
    missing = problem(offline, "validate_recipe", {})
    assert missing["code"] == "INVALID_ARGUMENTS" and missing["path"] == "/arguments"
    extra = problem(offline, "validate_recipe", {"source": SOURCE, "file": "x.py"})
    assert extra["code"] == "INVALID_ARGUMENTS"
    named = problem(offline, "test_recipe", {"source": SOURCE, "fixtures": {"a": {}}})
    assert named["code"] == "INVALID_ARGUMENTS"
    unknown = problem(
        offline, "validate_recipe", {"source": SOURCE, "lock": "lock_0123456789abcdef"}
    )
    assert unknown["code"] == "UNKNOWN_LOCK" and "get_revision" in unknown["hint"]


@pytest.mark.parametrize(
    "code, says",
    [
        # Running the check again can't help while Chromium doesn't start.
        ("CONTRACT_EVIDENCE_REQUIRED", ["under browser", "orcheo doctor"]),
        ("BROWSER_START_FAILED", ["orcheo doctor"]),
        ("BROWSER_NOT_INSTALLED", ["orcheo browser install"]),
    ],
)
def test_hints_say_what_a_browser_that_does_not_start_needs(code, says):
    assert all(words in HINTS[code] for words in says), HINTS[code]


def test_every_tool_declares_a_valid_contract():
    from jsonschema import Draft202012Validator

    permissions = {None, "token", "read", "publish", "execute", "administer"}
    for name, entry in TOOLS.items():
        definition = entry.definition()
        assert definition["name"] == name and entry.permission in permissions
        Draft202012Validator.check_schema(definition["inputSchema"])
        assert set(definition["annotations"]) <= {
            "readOnlyHint",
            "destructiveHint",
            "idempotentHint",
            "openWorldHint",
        }
        json.dumps(definition, allow_nan=False)


class StubAPI:
    """Answers the API operations the transport checks call."""

    workspace = "default"

    def record_key_use(self, token):
        pass

    def __init__(self, permissions):
        self.permissions = permissions
        self.finish_after = None
        self.polls = 0
        self.polled = threading.Event()

    def check(self, token):
        if token != STUB_TOKEN:
            raise Diagnostic("ACCESS_DENIED", exit_code=3)

    def workspace_status(self, token):
        self.check(token)
        return {
            "workspace": "default",
            "actor": "agent",
            "permissions": self.permissions,
            "paused": False,
            "verified": True,
        }

    def get_run(self, token, id):
        self.check(token)
        self.polls += 1
        self.polled.set()
        done = self.finish_after is not None and self.polls > self.finish_after
        return {"id": id, "state": "succeeded" if done else "running"}


@pytest.fixture
def stub(monkeypatch):
    service = StubAPI(["read"])
    instance = create_server(service, port=0)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("ORCHEO_URL", f"http://127.0.0.1:{instance.server_port}")
    monkeypatch.setenv("ORCHEO_TOKEN", STUB_TOKEN)
    try:
        yield service
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=2)


def test_lists_only_tools_the_grant_allows(stub):
    reader = Server()
    assert names(reader) == with_legacy(OFFLINE + READ + TRIGGERS_READ + ["list_scheduled_emails"])
    assert ask(reader, "tools/call", {"name": "submit_run"})["error"]["code"] == -32602
    assert ask(reader, "tools/call", {"name": "cancel_scheduled_email"})["error"]["code"] == -32602
    assert data(reader, "workspace_status")["permissions"] == ["read"]

    stub.permissions = ["read", "execute"]
    operator = Server()
    reminder_tools = [
        "create_reminder", "list_reminders", "get_reminder",
        "update_reminder", "cancel_reminder", "list_due_reminders",
    ]
    assert names(operator) == with_legacy(OFFLINE + READ[:7] + reminder_tools + READ[10:] + [
        "new_request_key",
        "submit_run",
        "cancel_run",
        *TRIGGERS_READ,
        *TRIGGERS_EXECUTE,
        "list_scheduled_emails",
        "cancel_scheduled_email",
    ])
    # The list is fixed for the life of the server.
    stub.permissions = ["read"]
    assert "submit_run" in names(operator)

    stub.finish_after = 2
    run = data(operator, "get_run", {"run_id": "run_1", "wait_seconds": 10})
    assert run["state"] == "succeeded" and stub.polls == 3


def test_unreachable_api_reports_how_to_recover(monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("ORCHEO_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("ORCHEO_TOKEN", STUB_TOKEN)
    server = Server()
    # Ordinary tools remain available for retry. Mail requires a verified grant.
    from orcheo.mcp_server import MAIL_NAMES
    assert names(server) == [name for name in TOOLS if name not in MAIL_NAMES]
    detail = problem(server, "workspace_status")
    assert detail["code"] == "SERVICE_UNAVAILABLE" and "ORCHEO_URL" in detail["hint"]


@pytest.mark.parametrize(
    "status,content_type,body",
    [
        (502, "text/html", b"<html><body>502 Bad Gateway</body></html>"),
        (503, "application/json", b'{"message":"no healthy upstream"}'),
        (200, "text/html", b"<html><body>Sign in to this network</body></html>"),
    ],
)
def test_a_reply_that_is_not_the_apis_means_it_is_unavailable(
    monkeypatch, status, content_type, body
):
    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    proxy = HTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("ORCHEO_URL", f"http://127.0.0.1:{proxy.server_port}")
        monkeypatch.setenv("ORCHEO_TOKEN", STUB_TOKEN)
        with pytest.raises(Diagnostic, match="SERVICE_UNAVAILABLE"):
            api("GET", "/runs")
    finally:
        proxy.shutdown()
        proxy.server_close()


def test_a_wait_refused_between_slices_returns_the_last_page():
    pages = [{"events": [], "cursor": "c-1"}]

    class Sliced:
        def api(self, method, path, body=None, *, timeout=120):
            if pages:
                return pages.pop()
            raise Diagnostic("STREAM_LIMIT", exit_code=3)

    wait = TOOLS["list_events"].handler
    arguments = {"wait_seconds": 30}
    assert wait(Sliced(), arguments, threading.Event()) == {
        "events": [],
        "cursor": "c-1",
    }
    # Refused before any page, the call reports it.
    with pytest.raises(Diagnostic, match="STREAM_LIMIT"):
        wait(Sliced(), arguments, threading.Event())


def read_line(stream, timeout):
    ready, _, _ = select.select([stream], [], [], timeout)
    assert ready, "no response in time"
    return json.loads(stream.readline())


def test_stdio_transport(stub):
    """Over stdio, only protocol messages reach stdout, requests run
    concurrently, cancellation stops a wait without a reply, and the server
    exits when the client closes stdin."""
    process = subprocess.Popen(
        [sys.executable, "-m", "orcheo.cli", "mcp"],
        env={**os.environ, "ORCHEO_CATALOG": str(EXAMPLE_CATALOG)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )

    def send(value):
        line = value if isinstance(value, str) else json.dumps(value)
        process.stdin.write(line.encode() + b"\n")
        process.stdin.flush()

    try:
        send(message("server/discover", id="discover"))
        assert read_line(process.stdout, 30)["id"] == "discover"
        send(
            message(
                "tools/call",
                {
                    "name": "get_run",
                    "arguments": {"run_id": "run_1", "wait_seconds": 60},
                },
                id=7,
            )
        )
        assert stub.polled.wait(30)
        # The wait doesn't hold up other requests.
        send(
            message(
                "tools/call",
                {"name": "validate_recipe", "arguments": {"source": SOURCE}},
                id=8,
            )
        )
        answered = read_line(process.stdout, 30)
        assert answered["id"] == 8 and not answered["result"]["isError"]
        started = time.monotonic()
        send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 7},
            }
        )
        send("{oops")
        assert read_line(process.stdout, 30)["error"]["code"] == -32700
        send({"jsonrpc": "2.0", "id": 9, "method": "ping"})
        assert read_line(process.stdout, 30) == {
            "jsonrpc": "2.0",
            "id": 9,
            "result": {},
        }
        process.stdin.close()
        assert process.wait(timeout=30) == 0
        # The cancelled request never answers.
        assert process.stdout.read() == b""
        assert time.monotonic() - started < 15
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()


@pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)
def test_agent_publishes_runs_and_administers(tmp_path, monkeypatch):
    from test_service import (
        INPUTS,
        RECIPE,
        SOURCE as RECIPE_SOURCE,
        TOKEN,
        compatibility,
        environment,
        fixtures,
        work,
    )

    service, _, exports = environment(tmp_path)
    compatibility(service)
    service.change_grant(TOKEN, "reviewer", ["read"], "reviewer-token-for-tests-test-secret")
    instance = create_server(service, port=0, synthetic=True)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("ORCHEO_URL", f"http://127.0.0.1:{instance.server_port}")
    monkeypatch.setenv("ORCHEO_TOKEN", TOKEN)
    monkeypatch.delenv("ORCHEO_CATALOG", raising=False)
    try:
        agent = Server()
        from orcheo.mcp_server import MAIL_NAMES, SCHEDULED_MAIL_NAMES
        assert names(agent) == [name for name in TOOLS
                                if name not in MAIL_NAMES or name in SCHEDULED_MAIL_NAMES]
        status = data(agent, "workspace_status")
        assert status["permissions"] == ["administer", "execute", "publish", "read"]

        resolved = data(
            agent, "resolve_workflow", {"source": RECIPE_SOURCE, "base": "new"}
        )
        assert data(agent, "resolve_recipe", {"source": RECIPE_SOURCE, "base": "new"}) == resolved
        assert resolved["recipe"] == RECIPE and resolved["lock"].startswith("lock_")
        assert list(resolved["pins"]) == ["fetch", "save"]
        assert resolved["pins"]["save"]["effect"] == "write"
        expected = fixtures(agent.lock(resolved["lock"]))
        tested = data(
            agent,
            "test_recipe",
            {"source": RECIPE_SOURCE, "fixtures": expected, "lock": resolved["lock"]},
        )
        assert tested["ok"]
        publication = {
            "source": RECIPE_SOURCE,
            "base": "new",
            "lock": resolved["lock"],
            "fixtures": expected,
        }
        unaccepted = problem(agent, "publish_recipe", publication)
        assert problem(agent, "publish_workflow", publication) == unaccepted
        assert unaccepted["code"] == "PIN_ACCEPTANCE_REQUIRED"
        assert "accept_plan_digest" in unaccepted["hint"]
        published = data(
            agent,
            "publish_recipe",
            {**publication, "accept_plan_digest": resolved["planDigest"]},
        )
        revision = published["revision"]
        assert published["writeSet"] == ["save"]

        fetched = data(agent, "get_revision", {"recipe": RECIPE, "revision": revision})
        assert (
            fetched["source"] == RECIPE_SOURCE and fetched["lock"] == published["lock"]
        )
        assert set(fetched["fixtures"]) == set(expected)
        assert [
            item["revision"]
            for item in data(agent, "list_revisions", {"recipe": RECIPE})["revisions"]
        ] == [revision]
        local = data(
            agent,
            "preview_recipe",
            {"source": fetched["source"], "lock": fetched["lock"], "inputs": INPUTS},
        )
        preview = data(
            agent,
            "preview_revision",
            {"recipe": RECIPE, "revision": revision, "inputs": INPUTS},
        )
        assert preview["writeSet"] == ["save"]
        assert preview["approval"] == local["approval"]

        key = data(agent, "new_request_key")["key"]
        request = {
            "recipe": RECIPE,
            "revision": revision,
            "inputs": INPUTS,
            "writes": ["save"],
            "approval": preview["approval"],
            "key": key,
        }
        # A refused submission doesn't use up its key.
        unapproved = {
            name: value for name, value in request.items() if name != "approval"
        }
        refused = problem(agent, "submit_run", unapproved)
        assert refused["code"] == "WRITE_APPROVAL_REQUIRED" and refused["hint"]
        queued = data(agent, "submit_run", request)
        assert queued["state"] == "queued"
        assert data(agent, "submit_run", request)["id"] == queued["id"]
        work(service)
        finished = data(agent, "get_run", {"run_id": queued["id"], "wait_seconds": 10})
        assert finished["state"] == "succeeded"
        assert finished["outputs"] == {"tag": "v2.1.0"}
        assert (exports / "latest.md").read_text() == "Improved search."
        listed = data(agent, "list_runs", {"recipe": RECIPE, "limit": 5})
        assert [run["id"] for run in listed["runs"]] == [queued["id"]]
        [recipe] = data(agent, "list_recipes")["recipes"]
        assert data(agent, "list_workflows")["recipes"] == [recipe]
        assert recipe["head"] == revision
        assert [
            item["alias"] for item in data(agent, "list_connections")["connections"]
        ] == ["browser", "docs", "filesystem", "inference", "source"]

        fresh = {**request, "key": data(agent, "new_request_key")["key"]}
        assert data(agent, "pause_execution")["paused"] is True
        assert problem(agent, "new_request_key")["code"] == "WORKSPACE_PAUSED"
        paused = problem(agent, "submit_run", fresh)
        assert paused["code"] == "WORKSPACE_PAUSED" and paused["hint"]
        assert data(agent, "resume_execution")["paused"] is False
        assert (
            data(
                agent, "cancel_run", {"run_id": data(agent, "submit_run", fresh)["id"]}
            )["state"]
            == "cancelled"
        )

        monkeypatch.setenv("ORCHEO_TOKEN", "reviewer-token-for-tests-test-secret")
        reviewer = Server()
        assert names(reviewer) == with_legacy(
            OFFLINE + READ + TRIGGERS_READ + ["list_scheduled_emails"]
        )
        assert (
            ask(reviewer, "tools/call", {"name": "submit_run", "arguments": request})[
                "error"
            ]["code"]
            == -32602
        )
        assert (
            data(reviewer, "get_run", {"run_id": queued["id"]})["state"] == "succeeded"
        )
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=2)


def test_workflow_names_and_legacy_calls_share_results_and_permissions(offline, stub, monkeypatch):
    with monkeypatch.context() as context:
        context.delenv("ORCHEO_TOKEN")
        offline_tools = {
            entry["name"]: entry for entry in ask(offline, "tools/list")["result"]["tools"]
        }
    reader = Server()
    reader_tools = {
        entry["name"]: entry for entry in ask(reader, "tools/list")["result"]["tools"]
    }
    for current, legacy in LEGACY_NAMES.items():
        current_entry = TOOLS[current]
        legacy_entry = TOOLS[legacy]
        assert legacy_entry.permission == current_entry.permission
        assert legacy_entry.handler is current_entry.handler
        assert legacy_entry.schema == current_entry.schema
        assert legacy_entry.hints == current_entry.hints
        for entries in (offline_tools, reader_tools):
            assert (current in entries) == (legacy in entries)
            if legacy in entries:
                assert "Deprecated" in entries[legacy]["description"]
                assert current in entries[legacy]["description"]
                assert entries[legacy]["inputSchema"] == entries[current]["inputSchema"]
        if current_entry.permission == "publish":
            for name in (current, legacy):
                assert ask(reader, "tools/call", {"name": name})["error"]["code"] == -32602

    for current, legacy, args in (
        ("validate_workflow", "validate_recipe", {"source": SOURCE}),
        ("preview_workflow", "preview_recipe", {"source": SOURCE}),
        ("test_workflow", "test_recipe", {"source": SOURCE, "fixtures": FIXTURES}),
    ):
        assert data(offline, current, args) == data(offline, legacy, args)
    for name in ("resolve_workflow", "resolve_recipe", "publish_workflow", "publish_recipe",
                 "list_workflows", "list_recipes"):
        assert ask(offline, "tools/call", {"name": name})["error"]["code"] == -32602
