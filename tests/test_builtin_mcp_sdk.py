"""Wire compatibility of the built-in SDK servers with Orcheo's stdio client."""

import subprocess
import sys
import time

import pytest

from orcheo import browser, builtin_filesystem, inference_mcp
from orcheo.core import MAX_BYTES, Diagnostic
from orcheo.mcp import StdioSession, fingerprint


def session(module, *args):
    return StdioSession(
        [sys.executable, "-I", "-m", "orcheo." + module, *args],
        {"PATH": "/usr/bin:/bin"}, timeout=20,
    )


@pytest.mark.parametrize("server", ["browser", "filesystem", "inference"])
def test_advertised_tools_match_reviewed_contracts(server, tmp_path):
    if server == "browser":
        manifest = browser.manifest()
        tools = browser.tool_list(manifest)
        expected = {"browser." + name: c["upstreamFingerprint"]
                    for name, c in manifest["tools"].items()}
        client = session("browser")
    elif server == "filesystem":
        tools = [builtin_filesystem.TOOL]
        # This fingerprint predates the SDK migration.
        expected = {"filesystem.write_file": "fb445dab03b39d740e885c46c7e5ee22eefb088779342bb8375ff18692a9ec43"}
        client = session("builtin_filesystem", "--root", str(tmp_path))
    else:
        tools = inference_mcp.TOOLS
        expected = {"inference." + name: c["upstreamFingerprint"]
                    for name, c in inference_mcp.manifest()["tools"].items()}
        client = session("inference_mcp", "--fixture")
    try:
        client.prepare(expected)
        assert client.schemas == {tool["name"]: tool for tool in tools}
        assert not client.notifications
        for qualified, digest in expected.items():
            assert fingerprint(client.schemas[qualified.split(".", 1)[1]]) == digest
    finally:
        client.close()


def test_filesystem_calls_and_failures_are_confined(tmp_path):
    root = tmp_path / "exports"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("original")
    (root / "link.md").symlink_to(outside)
    client = session("builtin_filesystem", "--root", str(root))
    try:
        client.prepare({"filesystem.write_file": fingerprint(builtin_filesystem.TOOL)})
        args = {"path": "/exports/link.md", "content": "synthetic"}
        request = client.begin_call("filesystem.write_file", args)
        assert client.call_result(request, "filesystem.write_file", {"decoder": "text"}) == (
            "Successfully wrote to /exports/link.md"
        )
        reply = client.request("tools/call", {"name": "write_file", "arguments": args})
        assert reply == {"content": [{"type": "text", "text": "Successfully wrote to /exports/link.md"}]}
        assert outside.read_text() == "original"
        assert not (root / "link.md").is_symlink()
        for path in ("/exports/../outside.md", "/exports/..", "/tmp/outside.md"):
            reply = client.request("tools/call", {"name": "write_file", "arguments": {
                "path": path, "content": "PRIVATE_SOURCE",
            }})
            assert reply == {"isError": True, "content": [{"type": "text", "text": "Write failed"}]}
        assert outside.read_text() == "original"
        with pytest.raises(Diagnostic, match="MCP_PROTOCOL_ERROR"):
            client.request("tools/call", {"name": "unknown", "arguments": {}})
    finally:
        client.close()


def test_inference_fixture_calls_and_errors_do_not_echo_inputs():
    client = session("inference_mcp", "--fixture")
    try:
        client.prepare({"inference." + name: c["upstreamFingerprint"]
                        for name, c in inference_mcp.manifest()["tools"].items()})
        args = {"text": "Music", "labels": [{"label": "Music", "description": "Music"}]}
        request = client.begin_call("inference.classify", args)
        result = client.call_result(request, "inference.classify", {"decoder": "json"})
        assert result["selections"] == [{"label": "Music", "score": 1.0}]
        reply = client.request("tools/call", {"name": "classify", "arguments": args})
        assert set(reply) == {"content", "structuredContent"}
        assert reply["structuredContent"] == result
        for name in ("classify", "unknown"):
            reply = client.request("tools/call", {"name": name, "arguments": {"text": "PRIVATE_SOURCE"}})
            assert reply == {"isError": True, "content": [{"type": "text", "text": "INVALID_ARGUMENTS"}]}
    finally:
        client.close()


def test_browser_calls_and_errors_without_chromium():
    # Replace only the page reader. Exercise the real SDK transport and validation.
    code = '''
import asyncio
from orcheo import browser
async def synthetic(self, tool, args):
    return {"pages": [browser.empty_page(tool, url, "blocked_address") for url in args["urls"]]}
browser.Browser.call = synthetic
asyncio.run(browser.serve())
'''
    client = StdioSession([sys.executable, "-I", "-c", code], {"PATH": "/usr/bin:/bin"}, timeout=20)
    try:
        client.prepare({"browser." + name: c["upstreamFingerprint"]
                        for name, c in browser.manifest()["tools"].items()})
        args = {"urls": ["https://example.org/"]}
        request = client.begin_call("browser.read_pages", args)
        result = client.call_result(request, "browser.read_pages", {"decoder": "json"})
        assert result["pages"][0]["error"] == "blocked_address"
        reply = client.request("tools/call", {"name": "read_pages", "arguments": {"urls": []}})
        assert reply == {"isError": True, "content": [{"type": "text", "text": "Failed."}]}
    finally:
        client.close()


@pytest.mark.parametrize("module,args", [
    ("browser", []),
    ("builtin_filesystem", ["--root", "/unused"]),
    ("inference_mcp", ["--fixture"]),
])
@pytest.mark.parametrize("initialized", [False, True])
def test_unknown_method_does_not_echo_request(module, args, initialized):
    client = StdioSession([sys.executable, "-I", "-m", "orcheo." + module, *args],
                          {"PATH": "/usr/bin:/bin"}, timeout=20, defer_initialize=not initialized)
    try:
        request = client.begin("SYNTHETIC_PRIVATE_METHOD", {})
        reply = client.receive(min(client.deadline, time.monotonic() + 10))
        assert reply == {"jsonrpc": "2.0", "id": request,
                         "error": {"code": -32601, "message": "Method not found"}}
        if not initialized:
            client.initialize()
        assert client.request("ping", {}) == {}
    finally:
        client.close()


@pytest.mark.parametrize("depth", [250, 255, 260, 300, 900])
def test_browser_script_deep_json_survives_sdk_transport(depth):
    # No browser or network: return a value of the same shape as a page script.
    code = '''
import asyncio
from orcheo import browser
async def start(self):
    pass
async def synthetic(self, tool, url, args):
    value = "synthetic"
    for _ in range(DEPTH):
        value = [value]
    page = browser.empty_page(tool, url)
    page["value"] = value
    return page
browser.Browser.start = start
browser.Browser.visit = synthetic
asyncio.run(browser.serve())
'''.replace("DEPTH", str(depth))
    client = StdioSession([sys.executable, "-I", "-c", code], {"PATH": "/usr/bin:/bin"}, timeout=20)
    try:
        client.prepare({"browser." + name: c["upstreamFingerprint"]
                        for name, c in browser.manifest()["tools"].items()})
        request = client.begin_call("browser.run_script", {
            "urls": ["https://example.org/"], "script": "() => null",
        })
        result = client.call_result(request, "browser.run_script", {"decoder": "json"})
        value = result["pages"][0]["value"]
        for _ in range(depth):
            assert isinstance(value, list) and len(value) == 1
            value = value[0]
        assert value == "synthetic"
        assert client.request("ping", {}) == {}
    finally:
        client.close()


@pytest.mark.parametrize("depth", [260, 900])
def test_browser_script_deep_argument_survives_sdk_transport(depth):
    code = '''
import asyncio
from orcheo import browser
async def start(self):
    pass
async def synthetic(self, tool, url, args):
    page = browser.empty_page(tool, url)
    page["value"] = args["arg"]
    return page
browser.Browser.start = start
browser.Browser.visit = synthetic
asyncio.run(browser.serve())
'''
    client = StdioSession([sys.executable, "-I", "-c", code], {"PATH": "/usr/bin:/bin"}, timeout=20)
    try:
        client.prepare({"browser." + name: c["upstreamFingerprint"]
                        for name, c in browser.manifest()["tools"].items()})
        value = "synthetic"
        for _ in range(depth):
            value = [value]
        request = client.begin_call("browser.run_script", {
            "urls": ["https://example.org/"], "script": "x => x", "arg": value,
        })
        result = client.call_result(request, "browser.run_script", {"decoder": "json"})
        value = result["pages"][0]["value"]
        for _ in range(depth):
            value = value[0]
        assert value == "synthetic"
    finally:
        client.close()


def test_browser_utf8_results_stay_within_client_frame_limit():
    code = '''
import asyncio
from orcheo import browser
async def start(self):
    pass
async def visit(self, tool, url, args):
    return {**browser.empty_page(tool, url), "value": "é" * 220000}
browser.Browser.start = start
browser.Browser.visit = visit
asyncio.run(browser.serve())
'''
    client = StdioSession([sys.executable, "-I", "-c", code], {"PATH": "/usr/bin:/bin"}, timeout=20)
    try:
        client.prepare({"browser." + name: c["upstreamFingerprint"]
                        for name, c in browser.manifest()["tools"].items()})
        request = client.begin_call("browser.run_script", {
            "urls": ["https://example.org/1", "https://example.org/2", "https://example.org/3"],
            "script": "() => null",
        })
        result = client.call_result(request, "browser.run_script", {"decoder": "json"})
        assert [page["value"] for page in result["pages"]] == ["é" * 220000] * 3
    finally:
        client.close()


@pytest.mark.parametrize("module,args", [
    ("builtin_filesystem", ["--root", "/unused"]),
    ("inference_mcp", ["--fixture"]),
])
def test_oversized_stdio_frame_stops_without_a_reply(module, args):
    process = subprocess.run(
        [sys.executable, "-I", "-m", "orcheo." + module, *args],
        input=b"x" * (MAX_BYTES + 1), capture_output=True,
        env={"PATH": "/usr/bin:/bin"}, timeout=20,
    )
    assert process.returncode == 0
    assert process.stdout == b""
