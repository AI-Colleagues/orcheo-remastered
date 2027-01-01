"""Shared SDK transport for the built-in stdio servers.

Use the low-level API so the reviewed JSON schemas, hints and result shapes
remain the wire contracts rather than being inferred from Python signatures.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import json
import sys

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import _claim_fd, _open_stdin_diversion, _open_stdout_diversion, stdio_server
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage


def tool_server(name, version, tools, call, *, omit_success_error=False, lossless_json=False):
    """Build an SDK server from explicit contracts and an async tool handler."""
    # The old stdio servers handled one call at a time. In particular, browser
    # startup and the workspace export must not race across requests.
    call_lock = asyncio.Lock()
    structured = ContextVar("structured", default=None)

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=[types.Tool.model_validate(t) for t in tools])

    async def call_tool(ctx, params):
        async with call_lock:
            result = await call(params.name, params.arguments)
        if lossless_json and "structuredContent" in result:
            # The SDK's Pydantic serializer rejects JSON nested around 255 levels.
            # Serialize the envelope with a shallow value, then restore the data
            # after SDK validation and before the stdio writer encodes it.
            structured.set(result["structuredContent"])
            return types.CallToolResult.model_validate({**result, "structuredContent": {}})
        return types.CallToolResult.model_validate(result)

    server = Server(name, version=version, on_list_tools=list_tools, on_call_tool=call_tool)

    async def redact_unknown_method(ctx, call_next):
        try:
            return await call_next(ctx)
        except MCPError as exc:
            if exc.code == types.METHOD_NOT_FOUND:
                # The SDK includes the untrusted method name in error.data.
                raise MCPError(code=types.METHOD_NOT_FOUND, message="Method not found") from None
            raise

    server.middleware.append(redact_unknown_method)

    if lossless_json:
        async def restore_structured(ctx, call_next):
            token = structured.set(None)
            try:
                result = await call_next(ctx)
                if ctx.method == "tools/call" and structured.get() is not None:
                    result["structuredContent"] = structured.get()
                return result
            finally:
                structured.reset(token)

        server.middleware.append(restore_structured)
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


@asynccontextmanager
async def lossless_stdio():
    """Use SDK messages and dispatch with Python JSON for deeply nested values.

    Claim the descriptors just as the SDK stdio transport does. Pydantic's
    JSON parser and serializer impose a lower nesting limit than browser JSON.
    """
    stdin, restore_in = _claim_fd(0, sys.stdin, "rb", _open_stdin_diversion)
    try:
        stdout, restore_out = _claim_fd(1, sys.stdout, "wb", _open_stdout_diversion)
    except BaseException:
        if restore_in:
            restore_in()
        raise
    incoming, read = anyio.create_memory_object_stream(0)
    write, outgoing = anyio.create_memory_object_stream(0)

    async def read_frames():
        async with incoming:
            while line := await anyio.to_thread.run_sync(stdin.readline, abandon_on_cancel=True):
                try:
                    message = types.jsonrpc_message_adapter.validate_python(json.loads(line), by_name=False)
                except (ValueError, RecursionError):
                    # Do not pass validation errors containing request data to
                    # the SDK's transport logging path.
                    await incoming.send(ValueError("Invalid request"))
                else:
                    await incoming.send(SessionMessage(message))

    async def write_frames():
        async with outgoing:
            async for session_message in outgoing:
                message = session_message.message
                if isinstance(message, types.JSONRPCResponse):
                    frame = {"jsonrpc": message.jsonrpc, "id": message.id, "result": message.result}
                    # Preserve UTF-8 size: escaping non-ASCII text can push a
                    # valid browser result past the client's frame limit.
                    line = json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                else:
                    line = message.model_dump_json(by_alias=True, exclude_unset=True)
                await anyio.to_thread.run_sync(stdout.write, (line + "\n").encode("utf-8", "backslashreplace"))
                await anyio.to_thread.run_sync(stdout.flush)

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(read_frames)
            tasks.start_soon(write_frames)
            try:
                yield read, write
            finally:
                tasks.cancel_scope.cancel()
    finally:
        if restore_out:
            restore_out()
        if restore_in:
            restore_in()


async def serve_stdio(server, *, max_request_bytes=None, lossless_json=False):
    """Serve the SDK's stdio transport until the client closes it."""
    if lossless_json:
        async with lossless_stdio() as (read, write):
            await server.run(read, write, server.create_initialization_options())
        return
    stdin = BoundedStdin(max_request_bytes) if max_request_bytes else None
    async with stdio_server(stdin=stdin) as (read, write):
        await server.run(read, write, server.create_initialization_options())
