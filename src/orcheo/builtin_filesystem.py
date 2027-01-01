"""Bundled, confined filesystem MCP server. The worker mounts only /exports."""

from __future__ import annotations

import argparse
import asyncio
import os
import re

from mcp import types
from mcp.shared.exceptions import MCPError

from .builtin_mcp import serve_stdio, tool_server
from .core import MAX_BYTES, new_id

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


async def call_tool(root, name, arguments):
    if name != "write_file":
        raise MCPError(code=types.METHOD_NOT_FOUND, message="Method not found")
    try:
        value = write_file(root, arguments)
        return {"content": [{"type": "text", "text": value}]}
    except (OSError, ValueError, UnicodeError):
        pass
    return {"isError": True, "content": [{"type": "text", "text": "Write failed"}]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="/exports")
    root = parser.parse_args().root
    async def call(name, arguments):
        return await call_tool(root, name, arguments)

    server = tool_server("orcheo-filesystem", "1.0.0", [TOOL], call, omit_success_error=True)
    asyncio.run(serve_stdio(server, max_request_bytes=MAX_BYTES))


if __name__ == "__main__":
    main()
