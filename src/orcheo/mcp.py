"""Bounded legacy MCP stdio profile, verified at each send boundary."""

from __future__ import annotations

import hashlib
import grp
import os
import pwd
import select
import subprocess
import time
from pathlib import Path

from jsonschema import Draft202012Validator

from .core import Diagnostic, MAX_BYTES, canonical, digest, parse_json
from .schemas import first_error

PROTOCOL = "2025-11-25"


def discovery_identity(*, development=False, synthetic=False):
    """Run host discovery with the same privileges as the production service."""
    if development or synthetic or os.geteuid() != 0:
        return None
    try:
        user = pwd.getpwnam("orcheo")
        group = grp.getgrnam("orcheo")
    except KeyError:
        raise Diagnostic("MCP_LAUNCH_FAILED", exit_code=1) from None
    if user.pw_uid == 0 or group.gr_gid == 0:
        raise Diagnostic("MCP_LAUNCH_FAILED", exit_code=1)
    return {"user": user.pw_uid, "group": group.gr_gid, "extra_groups": []}


def get_profile(profiles, name):
    """Legacy connection records may contain non-string profile names."""
    return profiles.get(name) if isinstance(name, str) else None


def fingerprint(tool):
    return digest(
        {
            "name": tool["name"],
            "inputSchema": tool["inputSchema"],
            "outputSchema": tool.get("outputSchema"),
        }
    )


def decode_result(contract, reply):
    if (
        not isinstance(reply, dict)
        or reply.get("isError")
        or not isinstance(reply.get("content"), list)
    ):
        raise Diagnostic("MCP_TOOL_ERROR")
    if "structuredContent" in reply:
        value = reply["structuredContent"]
    else:
        content = reply["content"]
        if (
            not isinstance(content, list)
            or len(content) != 1
            or content[0].get("type") != "text"
        ):
            raise Diagnostic("MCP_INVALID_RESULT")
        value = content[0].get("text")
        if not isinstance(value, str):
            raise Diagnostic("MCP_INVALID_RESULT")
        if contract["decoder"] == "release":
            try:
                value = parse_json(value)
            except ValueError:
                raise Diagnostic("MCP_INVALID_RESULT") from None
    if contract["decoder"] == "release":
        if not isinstance(value, dict) or "tag_name" not in value:
            raise Diagnostic("MCP_INVALID_RESULT")
        return {
            "tag_name": value["tag_name"],
            **({"body": value["body"]} if value.get("body") is not None else {}),
        }
    if contract["decoder"] == "text":
        return value.get("content") if isinstance(value, dict) else value
    if contract["decoder"] == "json":
        return value
    raise Diagnostic("UNKNOWN_DECODER")


def build_digest(profile):
    artifacts = profile.get("artifacts", [])
    if not artifacts:
        raise Diagnostic("BUILD_ARTIFACTS_REQUIRED", exit_code=3)
    records = []
    for name in artifacts:
        root = Path(name)
        paths = sorted(root.rglob("*")) if root.is_dir() else [root]
        if not root.is_absolute() or not root.exists():
            raise Diagnostic("BUILD_ARTIFACT_UNAVAILABLE", exit_code=3)
        for path in paths:
            if path.is_file():
                hasher = hashlib.sha256()
                with path.open("rb") as file:
                    for block in iter(lambda: file.read(1024 * 1024), b""):
                        hasher.update(block)
                records.append(
                    (
                        str(path.relative_to(root)) if root.is_dir() else root.name,
                        hasher.hexdigest(),
                    )
                )
    return digest(records)


def sandbox(read_only_paths, *, network=False):
    """The bubblewrap command that confines a server, before its "--"."""
    command = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--chdir",
        "/tmp",
    ]
    if network:
        command.append("--share-net")
    for path in read_only_paths:
        if not Path(path).is_absolute() or path in (
            "/",
            "/home",
            "/root",
            "/exports",
            "/run",
            "/var",
        ):
            raise Diagnostic("INVALID_SANDBOX_MOUNT", exit_code=3)
        command += ["--ro-bind", path, path]
    return command


def launch(profile, binding, *, testing=False, synthetic=False, development=False,
           production_inspection=False, profile_inspection=False):
    if build_digest(profile) != binding["build"]:
        raise Diagnostic("SERVER_BUILD_MISMATCH", exit_code=3)
    # An offline test command is explicit and runs without network access.
    # Preserve the existing synthetic-only testCommand behavior for other profiles.
    command = profile.get("command")
    offline_test = testing and not production_inspection and bool(profile.get("offlineTestCommand"))
    if offline_test:
        command = profile["offlineTestCommand"]
    elif testing and development and not production_inspection:
        command = profile.get("testCommand") or command
    elif testing and synthetic and not production_inspection:
        command = profile.get("testCommand")
    if (
        not command
        or not isinstance(command, list)
        or not Path(command[0]).is_absolute()
    ):
        raise Diagnostic("INVALID_SERVER_PROFILE", exit_code=3)
    # Keep approved artifacts stable when Python-based servers are discovered or run.
    env = {"LANG": "C.UTF-8", "PATH": "/usr/bin:/bin", "HOME": "/tmp",
           "PYTHONDONTWRITEBYTECODE": "1"}
    if not testing and not production_inspection and not profile_inspection:
        if binding.get("credentialRef"):
            raise Diagnostic("WORKSPACE_SECRET_MIGRATION_REQUIRED", exit_code=3)
        credential = binding.get("_resolvedSecret")
        if "credentialRequirements" in profile:
            if credential is None and not any(item["required"] for item in profile["credentialRequirements"]):
                credential = {}
            if not isinstance(credential, dict):
                code = "WORKSPACE_SECRET_UNBOUND" if credential is None else "WORKSPACE_SECRET_UNAVAILABLE"
                raise Diagnostic(code, exit_code=3)
            for item in profile["credentialRequirements"]:
                value = credential.get(item["env"])
                if item["required"] and not value:
                    raise Diagnostic("WORKSPACE_SECRET_UNBOUND", exit_code=3)
                if value:
                    env[item["env"]] = value
        name = profile.get("credentialEnv")
        if "credentialRequirements" not in profile and name and not credential:
            raise Diagnostic("WORKSPACE_SECRET_UNBOUND", exit_code=3)
        if "credentialRequirements" not in profile and ((credential and not name) or (name and not credential)):
            raise Diagnostic("WORKSPACE_SECRET_UNAVAILABLE", exit_code=3)
        if name and credential:
            env[name] = credential
    if synthetic:
        if not profile.get("synthetic"):
            raise Diagnostic("SYNTHETIC_PROFILE_REQUIRED", exit_code=3)
        return command, env
    if development:
        return command, env
    if os.uname().sysname != "Linux" or profile.get("synthetic"):
        raise Diagnostic("LINUX_SANDBOX_REQUIRED", exit_code=3)
    confined = sandbox(
        profile.get("readOnlyPaths", []),
        network=(profile.get("network") is True and binding["package"] != "filesystem"
                 and not offline_test and not production_inspection),
    )
    if binding["package"] == "filesystem":
        mount = profile.get("testExportDirectory" if testing else "exportDirectory")
        if not mount or not Path(mount).is_absolute() or not Path(mount).is_dir():
            raise Diagnostic("EXPORT_VOLUME_REQUIRED", exit_code=3)
        if testing:
            test = Path(mount).resolve()
            live = Path(profile.get("exportDirectory", "/")).resolve()
            if test == live or live in test.parents or test in live.parents:
                raise Diagnostic("DISPOSABLE_VOLUME_REQUIRED", exit_code=3)
        confined += ["--bind", mount, "/exports"]
    return confined + ["--"] + command, env


def verify_production_tools(profile, binding, test_tools, *, synthetic=False, development=False,
                            process_identity=None):
    """Check that an offline test command describes the actual server."""
    if not (profile.get("offlineTestCommand") or (development and profile.get("testCommand"))):
        return
    command, env = launch(profile, binding, testing=True, synthetic=synthetic,
                          development=development,
                          production_inspection=True)
    session = StdioSession(command, env, profile.get("timeout", 30), process_identity=process_identity)
    try:
        session.verify({})
        actual = {name: fingerprint(tool) for name, tool in session.schemas.items()}
        expected = {name: fingerprint(tool) for name, tool in test_tools.items()}
        if actual != expected:
            raise Diagnostic("MCP_CONTRACT_DRIFT")
        return session.notifications
    finally:
        session.close()


class StdioSession:
    def __init__(self, command, env, timeout=30, lifetime=600, *, defer_initialize=False,
                 process_identity=None):
        self.timeout = min(max(timeout, 1), 120)
        self.deadline = time.monotonic() + min(max(lifetime, 1), 3600)
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                close_fds=True,
                **(process_identity or {}),
            )
        except OSError:
            raise Diagnostic("MCP_LAUNCH_FAILED", exit_code=1) from None
        self.in_fd = self.process.stdin.fileno()
        self.out_fd = self.process.stdout.fileno()
        os.set_blocking(self.in_fd, False)
        os.set_blocking(self.out_fd, False)
        self.buffer = b""
        self.next_id = 0
        self.invalid = False
        self.closed = False
        self.schemas = {}
        self.expected = {}
        self.notifications = False
        if not defer_initialize:
            self.initialize()

    def initialize(self):
        """Complete the handshake after launch admission releases the workspace lock."""
        try:
            result = self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "orcheo", "version": "0.1.0"},
                },
            )
            if result.get("protocolVersion") != PROTOCOL or "tools" not in result.get(
                "capabilities", {}
            ):
                raise Diagnostic("MCP_PROTOCOL_UNSUPPORTED")
            self.notifications = bool(
                result["capabilities"]["tools"].get("listChanged")
            )
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.close()
            raise

    def send(self, message):
        data = canonical(message) + b"\n"
        if len(data) > MAX_BYTES:
            raise Diagnostic("PAYLOAD_LIMIT")
        deadline = min(self.deadline, time.monotonic() + min(self.timeout, 5))
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [self.in_fd], [], remaining)[1]:
                self.close()
                raise Diagnostic("MCP_SEND_TIMEOUT")
            try:
                count = os.write(self.in_fd, data)
            except BlockingIOError:
                continue
            except OSError:
                self.close()
                raise Diagnostic("MCP_TRANSPORT_LOST") from None
            data = data[count:]

    def receive(self, deadline):
        while b"\n" not in self.buffer:
            remaining = max(0, deadline - time.monotonic())
            if not select.select([self.out_fd], [], [], remaining)[0]:
                if deadline <= time.monotonic():
                    return None
                continue
            try:
                block = os.read(self.out_fd, 65536)
            except OSError:
                self.invalid = True
                raise Diagnostic("MCP_TRANSPORT_LOST") from None
            if not block:
                self.invalid = True
                raise Diagnostic("MCP_TRANSPORT_LOST")
            self.buffer += block
            if len(self.buffer) > MAX_BYTES:
                self.invalid = True
                raise Diagnostic("PAYLOAD_LIMIT")
        line, self.buffer = self.buffer.split(b"\n", 1)
        try:
            message = parse_json(line)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ValueError
            return message
        except ValueError:
            self.invalid = True
            raise Diagnostic("MCP_INVALID_MESSAGE") from None

    def notification(self, message):
        if message.get("method") == "notifications/tools/list_changed":
            self.invalid = True
        elif "id" in message or "method" not in message:
            self.invalid = True
            raise Diagnostic("MCP_UNSUPPORTED_INTERACTION")

    def drain(self):
        if time.monotonic() >= self.deadline:
            self.invalid = True
            raise Diagnostic("MCP_SESSION_DEADLINE")
        for _ in range(256):
            message = self.receive(time.monotonic())
            if message is None:
                break
            self.notification(message)
        else:
            self.invalid = True
            raise Diagnostic("MCP_NOTIFICATION_LIMIT")
        # A partial message is an unverified notification boundary.
        if self.buffer or self.invalid or self.process.poll() is not None:
            raise Diagnostic("MCP_VERIFICATION_INVALIDATED")

    def begin(self, method, params):
        self.next_id += 1
        self.send(
            {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        )
        return self.next_id

    def reply(self, id):
        deadline = min(self.deadline, time.monotonic() + self.timeout)
        while True:
            message = self.receive(deadline) if time.monotonic() < deadline else None
            if message is None:
                self.invalid = True
                raise Diagnostic("MCP_CALL_TIMEOUT")
            if message.get("id") == id:
                if "error" in message or not isinstance(message.get("result"), dict):
                    raise Diagnostic("MCP_PROTOCOL_ERROR")
                return message["result"]
            self.notification(message)

    def request(self, method, params):
        return self.reply(self.begin(method, params))

    def enumerate_tools(self):
        tools = {}
        cursors = set()
        cursor = None
        for _ in range(100):
            result = self.request("tools/list", {"cursor": cursor} if cursor else {})
            if not isinstance(result.get("tools"), list):
                raise Diagnostic("MCP_INVALID_TOOL_LIST")
            for tool in result["tools"]:
                try:
                    name = tool["name"]
                    if name in tools:
                        raise Diagnostic("MCP_INCONSISTENT_PAGINATION")
                    Draft202012Validator.check_schema(tool["inputSchema"])
                    if "outputSchema" in tool:
                        Draft202012Validator.check_schema(tool["outputSchema"])
                    tools[name] = tool
                except Diagnostic:
                    raise
                except Exception:
                    raise Diagnostic("MCP_INVALID_TOOL_LIST") from None
            cursor = result.get("nextCursor")
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in cursors:
                raise Diagnostic("MCP_INCONSISTENT_PAGINATION")
            cursors.add(cursor)
        else:
            raise Diagnostic("MCP_TOOL_LIST_LIMIT")
        return tools

    def verify(self, expected):
        self.drain()
        try:
            tools = self.enumerate_tools()
        except Diagnostic as exc:
            if exc.data["code"] != "MCP_INCONSISTENT_PAGINATION":
                raise
            self.drain()
            tools = self.enumerate_tools()
        for qualified, expected_hash in expected.items():
            name = qualified.partition(".")[2]
            if name not in tools or fingerprint(tools[name]) != expected_hash:
                raise Diagnostic("MCP_CONTRACT_DRIFT")
        self.drain()
        self.schemas = tools
        self.expected = expected

    def prepare(self, expected):
        if not self.schemas or not self.notifications or self.expected != expected:
            self.verify(expected)
        else:
            self.drain()

    def validate_call(self, qualified, args):
        self.drain()
        name = qualified.partition(".")[2]
        if qualified not in self.expected:
            raise Diagnostic("MCP_TOOL_NOT_VERIFIED")
        if first_error(args, self.schemas[name]["inputSchema"]) is not None:
            raise Diagnostic("MCP_INVALID_ARGUMENT")

    def begin_call(self, qualified, args):
        self.validate_call(qualified, args)
        return self.send_call(qualified, args)

    def send_call(self, qualified, args):
        return self.begin(
            "tools/call",
            {"name": qualified.partition(".")[2], "arguments": args},
        )

    def read_reply(self, id, qualified):
        reply = self.reply(id)
        if reply.get("isError"):
            raise Diagnostic("MCP_TOOL_ERROR")
        name = qualified.partition(".")[2]
        schema = self.schemas[name].get("outputSchema")
        if schema is not None and (
            "structuredContent" not in reply
            or first_error(reply["structuredContent"], schema) is not None
        ):
            raise Diagnostic("MCP_INVALID_RESULT")
        return reply

    def call_result(self, id, qualified, contract, *, args=None, next_page=None):
        return decode_result(contract, self.read_reply(id, qualified))

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.invalid = True
        self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
        self.process.stdout.close()
