"""Exercise recipe authoring using only the MCP server's own guidance."""

import json
import os
import re
import select
import subprocess
import sys
import textwrap
from pathlib import Path

from example_catalog import EXAMPLE_CATALOG
from orcheo.mcp_http import RemoteServer, REMOTE_INSTRUCTIONS
from orcheo.mcp_server import DIALECT_URI, EVENTS_URI


ROOT = Path(__file__).resolve().parents[1]


class Client:
    def __init__(self, process):
        self.process = process
        self.next_id = 0

    def request(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method,
                   "params": params or {}}
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()
        ready, _, _ = select.select([self.process.stdout], [], [], 30)
        assert ready, f"No response to {method}"
        reply = json.loads(self.process.stdout.readline())
        assert reply["id"] == self.next_id and "error" not in reply, reply
        return reply["result"]

    def call(self, name, **arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        assert not result["isError"], result
        return result["structuredContent"]


def test_stdio_client_authors_and_edits_from_discovered_guide(tmp_path):
    # Use the synthetic catalog without inheriting tokens, URLs or database settings.
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "PYTHONPATH": str(ROOT / "src"),
           "PYTHONDONTWRITEBYTECODE": "1", "ORCHEO_CATALOG": str(EXAMPLE_CATALOG)}
    process = subprocess.Popen(
        [sys.executable, "-m", "orcheo.cli", "mcp"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, cwd=tmp_path,
    )
    try:
        client = Client(process)
        init = client.request("initialize", {"protocolVersion": "2025-11-25",
                                              "capabilities": {}})
        assert DIALECT_URI in init["instructions"]
        # Exercise the examples clients actually see in the tool descriptions
        # together, as well as the separate dialect resource below.
        tools = {tool["name"]: tool for tool in client.request("tools/list")["tools"]}

        def displayed_example(name):
            blocks = re.findall(r"(?:^    .*\n?)+", tools[name]["description"], re.M)
            assert len(blocks) == 1, (name, blocks)
            return textwrap.dedent(blocks[0])

        guided_source = displayed_example("validate_workflow")
        guided_fixture = json.loads(displayed_example("test_workflow"))
        for step in guided_fixture["steps"].values():
            target = step["expectTarget"]
            contract = client.call("show_node", tool=target["tool"])
            assert contract["tool"] == target["tool"]
            if "version" in target:
                assert contract["version"] == target["version"]
            else:
                assert contract["version"].startswith("remote-")
        assert client.call("validate_recipe", source=guided_source)["recipe"] == "latest-release"
        guided_test = client.call("test_recipe", source=guided_source,
                                  fixtures={"guided.json": guided_fixture})
        assert guided_test["ok"] and guided_test["fixtures"][0]["observedCalls"] == ["fetch"]

        listed = client.request("resources/list")["resources"]
        assert [r["uri"] for r in listed] == [DIALECT_URI]
        content = client.request("resources/read", {"uri": listed[0]["uri"]})["contents"][0]
        assert content["mimeType"] == "text/markdown"
        examples = re.findall(r"```(python|json)\n(.*?)\n```", content["text"], re.S)
        assert [kind for kind, _ in examples] == ["python", "python", "json", "python", "json"]
        declarations, source, fixture, batch, batch_fixture = [value for _, value in examples]
        # The trigger example is a module-level fragment appended to a workflow.
        with_triggers = "from orcheo import schedule, webhook\n" + source + "\n" + declarations
        assert client.call("validate_recipe", source=with_triggers)["recipe"] == "release-notes"
        fixture, batch_fixture = json.loads(fixture), json.loads(batch_fixture)

        # Check the documented tool versions against the server's own catalog.
        for step in fixture["steps"].values():
            target = step["expectTarget"]
            contract = client.call("show_node", tool=target["tool"])
            assert contract["tool"] == target["tool"]
            if "version" in target:
                assert contract["version"] == target["version"]
            else:
                assert contract["version"].startswith("remote-")
        assert client.call("validate_recipe", source=source)["writeSet"] == ["save"]
        preview = client.call("preview_recipe", source=source, inputs=fixture["inputs"])
        assert preview["calls"][1]["args"]["path"] == "/exports/latest.md"
        tested = client.call("test_recipe", source=source, fixtures={"success.json": fixture})
        assert tested["ok"] and tested["fixtures"][0]["observedCalls"] == ["fetch", "save"]

        # Make a requested filename change and update only the expected argument.
        edited = source.replace("/exports/latest.md", "/exports/release.md")
        fixture["steps"]["save"]["expectArgs"]["path"] = "/exports/release.md"
        assert client.call("validate_recipe", source=edited)["writeSet"] == ["save"]
        assert client.call("preview_recipe", source=edited, inputs=fixture["inputs"])["calls"][1]["args"]["path"] == "/exports/release.md"
        assert client.call("test_recipe", source=edited, fixtures={"edited.json": fixture})["ok"]

        # A second documented example uses a child graph and restricted branch.
        assert client.call("validate_recipe", source=batch)["recipe"] == "classify-values"
        assert client.call("test_recipe", source=batch, fixtures={"batch.json": batch_fixture})["ok"]
        batch_fixture["inputs"]["values"] = [2, 0, 3]
        batch_fixture["expectOutputs"] = ["nonzero", "zero", "nonzero"]
        assert client.call("test_recipe", source=batch, fixtures={"edited.json": batch_fixture})["ok"]
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()


def test_http_guidance_is_static_and_events_still_require_read_access():
    calls = []

    def dispatch(service, method, path, body, token, synthetic):
        calls.append((method, path))
        assert method == "GET" and path in ("/events", "/reminders/due")
        return {"ok": True, "data": {"events": []} if path == "/events" else {"deliveries": []}}

    server = RemoteServer(None, dispatch, False)
    server.caller.permissions = []
    server.caller.token = object()
    assert DIALECT_URI in REMOTE_INSTRUCTIONS
    assert "ORCHEO_TOKEN" not in REMOTE_INSTRUCTIONS

    def request(method, params=None):
        params = dict(params or {})
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                           "io.modelcontextprotocol/clientCapabilities": {}}
        return server.process({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    listed = request("resources/list")["result"]
    assert [r["uri"] for r in listed["resources"]] == [DIALECT_URI]
    assert (listed["cacheScope"], listed["ttlMs"]) == ("private", 0)
    templates = request("resources/templates/list")["result"]
    assert templates["cacheScope"] == "public" and templates["ttlMs"] > 0
    guide_result = request("resources/read", {"uri": DIALECT_URI})["result"]
    assert guide_result["cacheScope"] == "public" and guide_result["ttlMs"] > 0
    guide = guide_result["contents"][0]["text"]
    assert "add_conditional_edges" in guide and not calls
    assert request("resources/read", {"uri": EVENTS_URI})["error"]["code"] == -32002
    server.caller.permissions = ["read"]
    from orcheo.mcp_server import REMINDERS_URI, MAIL_ARRIVALS_URI

    listed = request("resources/list")["result"]
    assert (listed["cacheScope"], listed["ttlMs"]) == ("private", 0)
    assert [r["uri"] for r in listed["resources"]] == [
        DIALECT_URI, EVENTS_URI, REMINDERS_URI, MAIL_ARRIVALS_URI
    ]
    events = request("resources/read", {"uri": EVENTS_URI})["result"]
    reminders = request("resources/read", {"uri": REMINDERS_URI})["result"]
    for result in (events, reminders):
        assert (result["cacheScope"], result["ttlMs"]) == ("private", 0)
    assert json.loads(events["contents"][0]["text"])["ok"]
    assert json.loads(reminders["contents"][0]["text"])["data"] == {"deliveries": []}
    assert calls == [("GET", "/events"), ("GET", "/reminders/due")]

    server.initialize({"protocolVersion": "2025-11-25"})
    for method, params in (("resources/list", {}), ("resources/templates/list", {}),
                           ("resources/read", {"uri": REMINDERS_URI})):
        legacy = server.process({"jsonrpc": "2.0", "id": 2, "method": method,
                                 "params": params})["result"]
        assert "cacheScope" not in legacy and "ttlMs" not in legacy
