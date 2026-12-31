"""Bundled, confined filesystem MCP server. The worker mounts only /exports."""

from __future__ import annotations

import argparse
import os
import re
import sys

from .core import MAX_BYTES, canonical, new_id, parse_json
from .mcp import PROTOCOL

TOOL = {
    "name": "write_file",
    "description": "Create or overwrite a text file directly inside /exports.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "pattern": r"^/exports/[^/\\]+$"},
            "content": {"type": "string", "minLength": 1},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True},
}


def write_file(root, args):
    if not isinstance(args, dict) or set(args) != {"path", "content"}:
        raise ValueError
    path, content = args["path"], args["content"]
    if (not isinstance(path, str) or not re.fullmatch(r"/exports/[^/\\\x00]+", path)
            or not isinstance(content, str) or not content.strip()):
        raise ValueError
    name = path.removeprefix("/exports/")
    data = content.encode()
    if name in (".", "..") or len(data) > MAX_BYTES:
        raise ValueError
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = ".orcheo-" + new_id()
    created = False
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        created = True
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        created = False
        os.fsync(directory)
    finally:
        if created:
            os.unlink(temporary, dir_fd=directory)
        os.close(directory)
    return f"Successfully wrote to {path}"


def handle(message, root):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    if "id" not in message:
        return None

    def result(value):
        return {"jsonrpc": "2.0", "id": message["id"], "result": value}

    method, params = message.get("method"), message.get("params", {})
    if method == "initialize":
        return result({"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                       "serverInfo": {"name": "orcheo-filesystem", "version": "1.0.0"}})
    if method == "ping":
        return result({})
    if method == "tools/list" and isinstance(params, dict) and not params.get("cursor"):
        return result({"tools": [TOOL]})
    if method == "tools/call" and isinstance(params, dict) and params.get("name") == "write_file":
        try:
            value = write_file(root, params.get("arguments"))
            return result({"content": [{"type": "text", "text": value}]})
        except (OSError, ValueError, UnicodeError):
            return result({"isError": True, "content": [{"type": "text", "text": "Write failed"}]})
    return {"jsonrpc": "2.0", "id": message["id"],
            "error": {"code": -32601, "message": "Method not found"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="/exports")
    root = parser.parse_args().root
    while True:
        line = sys.stdin.buffer.readline(MAX_BYTES + 1)
        if not line or len(line) > MAX_BYTES:
            return
        try:
            reply = handle(parse_json(line), root)
        except (ValueError, TypeError, RecursionError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid request"}}
        if reply is not None:
            sys.stdout.buffer.write(canonical(reply) + b"\n")
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
