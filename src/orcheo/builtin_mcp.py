"""Shared SDK transport for the built-in stdio servers.

Use the low-level API so the reviewed JSON schemas, hints and result shapes
remain the wire contracts rather than being inferred from Python signatures.
"""

from __future__ import annotations

import asyncio
import sys

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


def tool_server(name, version, tools, call, *, omit_success_error=False):
    """Build an SDK server from explicit contracts and an async tool handler."""
    # The old stdio servers handled one call at a time. In particular, browser
    # startup and the workspace export must not race across requests.
    call_lock = asyncio.Lock()

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=[types.Tool.model_validate(t) for t in tools])

    async def call_tool(ctx, params):
        async with call_lock:
            result = await call(params.name, params.arguments)
        return types.CallToolResult.model_validate(result)

    server = Server(name, version=version, on_list_tools=list_tools, on_call_tool=call_tool)
    if omit_success_error:
        async def preserve_result(ctx, call_next):
            result = await call_next(ctx)
            # The SDK adds the default false value. These servers historically
            # omitted it on success; retain that wire shape for existing clients.
            if ctx.method == "tools/call" and isinstance(result, dict) and result.get("isError") is False:
                result.pop("isError")
            return result

        server.middleware.append(preserve_result)
    return server


class BoundedStdin:
    """Stop the SDK transport on an oversized frame, as the servers did before."""

    def __init__(self, limit):
        self.limit = limit

    def __aiter__(self):
        return self

    async def __anext__(self):
        line = await asyncio.to_thread(sys.stdin.buffer.readline, self.limit + 1)
        if not line or len(line) > self.limit:
            raise StopAsyncIteration
        return line.decode("utf-8", errors="replace")


async def serve_stdio(server, *, max_request_bytes=None):
    """Serve the SDK's stdio transport until the client closes it."""
    stdin = BoundedStdin(max_request_bytes) if max_request_bytes else None
    async with stdio_server(stdin=stdin) as (read, write):
        await server.run(read, write, server.create_initialization_options())
