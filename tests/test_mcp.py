"""Raw protocol decoder checks independent of normalized recipe fixtures."""

import json
import os
import sys
from types import SimpleNamespace

import pytest

from orcheo.catalog import Catalog
from orcheo.core import Diagnostic
from orcheo.mcp import build_digest, decode_result, fingerprint, launch, sandbox

CATALOG = Catalog()
RELEASE = CATALOG.resolve("sample.get_latest_release")[1]
WRITER = CATALOG.resolve("filesystem.write_file")[1]


@pytest.mark.parametrize("body", [None, ""])
def test_legacy_release_decoder(body):
    raw = {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {"tag_name": "v1", "body": body, "other": "ignored"}
                ),
            }
        ]
    }
    output = decode_result(RELEASE, raw)
    assert output == (
        {"tag_name": "v1", "body": ""} if body == "" else {"tag_name": "v1"}
    )


def test_structured_release_and_writer_decoding():
    assert decode_result(
        RELEASE,
        {"content": [], "structuredContent": {"tag_name": "v1", "body": "notes"}},
    ) == {"tag_name": "v1", "body": "notes"}
    assert (
        decode_result(WRITER, {"content": [{"type": "text", "text": "written"}]})
        == "written"
    )
    assert (
        decode_result(
            WRITER, {"content": [], "structuredContent": {"content": "written"}}
        )
        == "written"
    )


def test_tool_error_does_not_expose_raw_details():
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR") as exc:
        decode_result(
            WRITER,
            {"isError": True, "content": [{"type": "text", "text": "SECRET_TOKEN"}]},
        )
    assert "SECRET_TOKEN" not in repr(exc.value.data)


def test_upstream_contract_fingerprint_changes_with_schema():
    tool = {"name": "write_file", "inputSchema": {"type": "object"}}
    original = fingerprint(tool)
    tool["outputSchema"] = {"type": "string"}
    assert original != fingerprint(tool)


def test_notifying_server_rechecks_a_changed_expected_tool_set(monkeypatch):
    from orcheo.mcp import StdioSession

    session = StdioSession.__new__(StdioSession)
    session.schemas = {"write_file": {}}
    session.notifications = True
    session.expected = {}
    calls = []
    monkeypatch.setattr(session, "verify", lambda expected: calls.append(expected))
    monkeypatch.setattr(session, "drain", lambda: None)
    expected = {"filesystem.write_file": "fingerprint"}
    session.prepare(expected)
    assert calls == [expected]


@pytest.mark.parametrize("package", ["filesystem", "sample", "tracker"])
def test_network_access_requires_an_explicit_profile_setting(
    tmp_path, monkeypatch, package
):
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(sysname="Linux"))
    profile = {
        "command": [sys.executable],
        "artifacts": [__file__],
        "exportDirectory": str(tmp_path),
        "network": package == "sample",
    }
    binding = {"package": package, "build": build_digest(profile)}
    command, _ = launch(profile, binding)
    assert command[0] == "/usr/bin/bwrap" and "--unshare-all" in command
    assert ("--share-net" in command) == (package == "sample")


@pytest.mark.parametrize(
    "path", ["relative", "/", "/home", "/root", "/exports", "/run", "/var"]
)
def test_the_sandbox_is_not_shown_the_hosts_own_directories(path):
    with pytest.raises(Diagnostic, match="INVALID_SANDBOX_MOUNT"):
        sandbox(["/usr", path])
