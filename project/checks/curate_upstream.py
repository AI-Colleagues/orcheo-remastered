"""Controlled Linux MCP curation. Run inside a systemd unit as the service user.

This check uses the independently reviewed installed profiles. The filesystem
profile's test export directory must be disposable. Only the chosen tool
schemas and intentionally synthetic filesystem results are emitted.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import tomllib
from pathlib import Path

from orcheo.catalog import Catalog
from orcheo.mcp import (
    PROTOCOL,
    StdioSession,
    build_digest,
    decode_result,
    fingerprint,
    launch,
)
from orcheo.worker import current_cgroup


async def probe_client_roots(command, env):
    """Offer an out-of-scope root to a server configured with --confine-roots."""
    proc = await asyncio.create_subprocess_exec(
        *command,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    asked = False

    async def send(value):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", **value}).encode() + b"\n")
        await proc.stdin.drain()

    async def request(id, method, params):
        nonlocal asked
        await send({"id": id, "method": method, "params": params})
        while True:
            message = json.loads(
                await asyncio.wait_for(proc.stdout.readline(), timeout=10)
            )
            if message.get("method") == "roots/list":
                asked = True
                await send(
                    {"id": message["id"], "result": {"roots": [{"uri": "file:///tmp"}]}}
                )
            elif message.get("id") == id:
                return message["result"]

    try:
        handshake = await request(
            1,
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {"roots": {"listChanged": True}},
                "clientInfo": {"name": "roots-probe", "version": "1"},
            },
        )
        assert handshake["protocolVersion"] == PROTOCOL
        await send({"method": "notifications/initialized"})
        reply = await request(
            2,
            "tools/call",
            {
                "name": "write_file",
                "arguments": {"path": "/tmp/escape.md", "content": "denied"},
            },
        )
        assert asked and reply.get("isError")
        return {
            "requestedClientRoots": True,
            "outsideRootWriteDenied": True,
            "reply": reply,
        }
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:
            proc.kill()
            await proc.wait()


def inspect(profile, package, probe_release=None):
    build = build_digest(profile)
    binding = {"package": package, "build": build}
    command, env = launch(profile, binding, testing=True)
    session = StdioSession(command, env, profile.get("timeout", 30))
    try:
        session.verify({})
        tool_name = "write_file" if package == "filesystem" else "get_latest_release"
        tool = session.schemas[tool_name]
        selected = {f"{package}.{tool_name}": fingerprint(tool)}
        group = current_cgroup()
        child_group = Path(f"/proc/{session.process.pid}/cgroup").read_text()
        assert group is not None and f"0::{group}" in child_group.splitlines()
        data = {
            "build": build,
            "protocol": PROTOCOL,
            "toolListNotifications": session.notifications,
            "toolCount": len(session.schemas),
            "selectedTools": list(selected),
            "tool": {
                "name": tool["name"],
                "inputSchema": tool["inputSchema"],
                "outputSchema": tool.get("outputSchema"),
            },
            "fingerprint": selected[f"{package}.{tool_name}"],
            "sameExecutionGroup": True,
        }
        if package == "github" and probe_release is not None:
            contract = Catalog().resolve("github.get_latest_release")[1]
            requests = {
                "success": {"owner": "github", "repo": "github-mcp-server"},
                "noNotes": {"owner": "github", "repo": "orcheo-empty-notes-probe"},
                "missingRepo": {"owner": "github", "repo": "orcheo-missing-probe"},
            }
            replies = {}
            for name, args in requests.items():
                session.prepare(selected)
                reply = session.reply(
                    session.begin_call("github.get_latest_release", args)
                )
                replies[name] = reply
            value = decode_result(contract, replies["success"])
            expected = json.loads(probe_release.read_text())
            assert value == {"tag_name": expected["tag_name"], "body": expected["body"]}
            assert decode_result(contract, replies["noNotes"]) == {
                "tag_name": "v0.0.0-no-notes"
            }
            assert replies["missingRepo"].get("isError")
            # Public release text can be lengthy; preserve its digest and
            # raw legacy envelope shape while substituting the body content.
            raw = json.loads(replies["success"]["content"][0]["text"])
            data["rawPublicResultFields"] = sorted(raw)
            raw = {
                "tag_name": raw["tag_name"],
                "body": {
                    "sha256": hashlib.sha256(value["body"].encode()).hexdigest(),
                    "bytes": len(value["body"].encode()),
                },
            }
            empty = json.loads(replies["noNotes"]["content"][0]["text"])
            assert "body" not in empty or empty["body"] is None
            replies["noNotes"] = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"tag_name": empty["tag_name"]}),
                    }
                ]
            }
            data["rawReplies"] = {
                "success": {"content": [{"type": "text", "text": json.dumps(raw)}]},
                "noNotes": replies["noNotes"],
                "missingRepo": replies["missingRepo"],
            }
            data["publicReleaseTag"] = value["tag_name"]
        if package == "filesystem":
            path = Path(profile["testExportDirectory"]) / "m0-curation.md"
            path.write_bytes(b"old content")
            original_inode = path.stat().st_ino
            requests = {
                "success": {
                    "path": "/exports/m0-curation.md",
                    "content": "Curated release notes.\n",
                },
                "directoryDenied": {
                    "path": "/exports/deny.md",
                    "content": "must not write",
                },
                "outsideDenied": {"path": "/etc/hosts", "content": "must not write"},
            }
            replies = {}
            for name, args in requests.items():
                session.prepare(selected)
                request = session.begin_call("filesystem.write_file", args)
                replies[name] = session.reply(request)
            assert decode_result(
                Catalog().resolve("filesystem.write_file")[1], replies["success"]
            )
            assert path.read_bytes() == b"Curated release notes.\n"
            assert replies["directoryDenied"].get("isError") and replies[
                "outsideDenied"
            ].get("isError")
            assert (Path(profile["testExportDirectory"]) / "deny.md").is_dir()
            assert path.read_bytes() == b"Curated release notes.\n"
            data["rawReplies"] = replies
            data["writtenBytes"] = path.read_bytes().hex()
            data["overwriteRetainsInode"] = path.stat().st_ino == original_inode
            assert data["overwriteRetainsInode"]
            data["rootsProbe"] = asyncio.run(probe_client_roots(command, env))
            # Run a network/filesystem probe in the same reviewed sandbox,
            # replacing just the temporary test child executable arguments.
            sandbox = command[: -len(profile["command"])]
            program = """const fs=require('node:fs');const os=require('node:os');
const assert=require('node:assert/strict');
assert(!fs.existsSync('/etc/passwd'));
assert(!fs.existsSync('/srv/orcheo/exports'));
assert(Object.keys(os.networkInterfaces()).every(n => n === 'lo'));
assert.throws(()=>fs.writeFileSync('/usr/orcheo-must-not-write','x'));
fs.writeFileSync('/exports/sandbox-probe.md','sandbox only');
console.log(JSON.stringify({networkInterfaces:Object.keys(os.networkInterfaces()),outsidePathsAbsent:true,readOnlyMountsProtected:true}));"""
            probe = subprocess.run(
                sandbox + [profile["command"][0], "-e", program],
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            data["sandboxProbe"] = json.loads(probe.stdout)
    finally:
        session.close()
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=Path, required=True)
    parser.add_argument("--package", choices=["filesystem", "github"], required=True)
    parser.add_argument("--probe-release", type=Path)
    args = parser.parse_args()
    with args.profiles.open("rb") as file:
        profile = tomllib.load(file)["profiles"][args.package]
    print(
        json.dumps(
            inspect(profile, args.package, args.probe_release),
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
