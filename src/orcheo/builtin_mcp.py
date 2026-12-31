"""Shared SDK transport for the bundled stdio servers."""

import asyncio
import logging
import sys

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

from .core import MAX_BYTES


class BoundedInput:
    """Keep the bundled servers' maximum request size on the SDK transport."""

    async def __aiter__(self):
        while True:
            line = await anyio.to_thread.run_sync(sys.stdin.buffer.readline, MAX_BYTES + 1)
            if not line or len(line) > MAX_BYTES:
                return
            try:
                yield line.decode("utf-8")
            except UnicodeDecodeError:
                yield "{}"


async def serve_stdio(name, version, tools, call, *, unknown_tool_is_method_error=False):
    """Serve explicit contracts and application-owned, sanitized tool results."""
    # SDK validation logs can include request values. Never log stdio messages.
    logging.disable(logging.CRITICAL)
    server = Server(name, version=version)
    advertised = [types.Tool.model_validate(tool) for tool in tools]
    lock = asyncio.Lock()

    @server.list_tools()
    async def list_tools():
        return advertised

    # Each implementation validates arguments and returns its own safe errors.
    # Returning CallToolResult directly preserves the existing content shapes.
    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            async with lock:
                return types.CallToolResult.model_validate(await call(name, arguments))
        except Exception:
            return types.CallToolResult(
                isError=True, content=[types.TextContent(type="text", text="Failed.")]
            )

    if unknown_tool_is_method_error:
        # The filesystem server historically reports unknown tools as RPC errors.
        handler = server.request_handlers[types.CallToolRequest]
        names = {tool.name for tool in advertised}

        async def checked_call(request):
            if request.params.name not in names:
                raise McpError(types.ErrorData(code=types.METHOD_NOT_FOUND, message="Method not found"))
            return await handler(request)

        server.request_handlers[types.CallToolRequest] = checked_call

    async with stdio_server(stdin=BoundedInput()) as (reader, writer):
        options = server.create_initialization_options()
        # The shipped tool lists are static.
        options.capabilities.tools.listChanged = None
        await server.run(reader, writer, options)
