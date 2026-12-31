"""Wire compatibility of the bundled SDK servers with Orcheo's stdio client."""

import sys
from types import SimpleNamespace

import pytest

from orcheo import browser, bundled, builtin_filesystem, inference_mcp
from orcheo.core import Diagnostic
from orcheo.mcp import PROTOCOL, StdioSession, fingerprint


@pytest.mark.parametrize("name", ["browser", "filesystem", "inference"])
def test_advertised_contracts_and_handshake(name, tmp_path):
    module, extra, tools = {
        "browser": ("browser", [], browser.tool_list(browser.manifest())),
        "filesystem": ("builtin_filesystem", ["--root", str(tmp_path)], [builtin_filesystem.TOOL]),
        "inference": ("inference_mcp", ["--fixture"], inference_mcp.TOOLS),
    }[name]
    command = [sys.executable, "-I", "-m", "orcheo." + module, *extra]
    session = StdioSession(command, {"PATH": "/usr/bin:/bin"}, defer_initialize=True)
    try:
        initialized = session.request("initialize", {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "orcheo-test", "version": "1"},
        })
        assert initialized["protocolVersion"] == PROTOCOL
        assert initialized["capabilities"]["tools"] == {}
        assert initialized["serverInfo"]["version"] == bundled.version(name)
        session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert session.request("ping", {}) == {}
        listed = session.enumerate_tools()
        # Include descriptions, annotations and schemas, not just fingerprints.
        assert listed == {tool["name"]: tool for tool in tools}
        expected = bundled.connection_for(name)["contracts"]
        assert {f"{name}.{key}": fingerprint(tool) for key, tool in listed.items()} == expected
        session.prepare(expected)
    finally:
        session.close()


def test_filesystem_wire_confinement_and_errors(tmp_path):
    root = tmp_path / "exports"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("unchanged")
    (root / "link.md").symlink_to(outside)
    command, env = bundled.launch_server(
        bundled.connection_for("filesystem"), SimpleNamespace(),
        synthetic=True, export=root,
    )
    session = StdioSession(command, env)
    try:
        session.prepare(bundled.connection_for("filesystem")["contracts"])
        def call(arguments):
            return session.request("tools/call", {"name": "write_file", "arguments": arguments})

        result = call({"path": "/exports/link.md", "content": "new"})
        assert result["content"] == [{"type": "text", "text": "Successfully wrote to /exports/link.md"}]
        assert outside.read_text() == "unchanged"
        assert not (root / "link.md").is_symlink()
        for args in ({"path": "/exports/../outside.md", "content": "private"},
                     {"path": "/exports/..", "content": "private"},
                     {"path": "/exports/a.md", "content": "  "},
                     {"path": "/exports/a.md", "content": "private", "extra": True}):
            reply = call(args)
            assert reply["isError"] and reply["content"] == [{"type": "text", "text": "Write failed"}]
            assert "private" not in str(reply)
        with pytest.raises(Diagnostic, match="MCP_PROTOCOL_ERROR"):
            session.request("tools/call", {"name": "unknown", "arguments": {}})
        assert outside.read_text() == "unchanged"
    finally:
        session.close()


@pytest.mark.parametrize("module,extra,tool,error", [
    ("browser", [], "read_pages", "Failed."),
    ("inference_mcp", ["--fixture"], "classify", "INVALID_ARGUMENTS"),
])
def test_invalid_calls_are_sanitized(module, extra, tool, error):
    session = StdioSession([sys.executable, "-I", "-m", "orcheo." + module, *extra],
                           {"PATH": "/usr/bin:/bin"})
    try:
        reply = session.request("tools/call", {"name": tool, "arguments": {"secret": "private"}})
        assert reply["isError"] and reply["content"] == [{"type": "text", "text": error}]
        assert "private" not in str(reply)
    finally:
        session.close()


def test_builtin_offline_runtime_probes():
    for name in ("filesystem", "inference"):
        assert bundled.probe_server(bundled.connection_for(name), SimpleNamespace(), synthetic=True)


def test_inference_without_bound_credential_fails_safely():
    command, env = bundled.launch_server(
        bundled.connection_for("inference"), None,
        synthetic=True, credential="synthetic-key",
    )
    # A missing credential must fail before any provider request is made.
    del env["OPENAI_API_KEY"]
    session = StdioSession(command, env)
    try:
        reply = session.request("tools/call", {
            "name": "classify",
            "arguments": {"text": "private text", "labels": [
                {"label": "music", "description": "Music"},
            ]},
        })
        assert reply["isError"] and reply["content"] == [
            {"type": "text", "text": "CREDENTIAL_REQUIRED"}
        ]
        assert "private text" not in str(reply) and "synthetic-key" not in str(reply)
    finally:
        session.close()
