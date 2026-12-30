"""Stateless MCP endpoint for the restricted event store SQL function.

Run behind a TLS reverse proxy with a dedicated database login and bearer
token. The database, not the request, determines the allowed platforms.
"""
from __future__ import annotations

import hmac
from datetime import datetime
from decimal import Decimal
import json
import math
import os
import re
from urllib.parse import urlsplit

import psycopg
from jsonschema import Draft202012Validator, FormatChecker
from psycopg.types.json import Jsonb
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

MAX_RECORD = 65536
MAX_REQUEST = 80000


def string(limit, **extra):
    return {"type": "string", "maxLength": limit, **extra}


def nullable(schema):
    return {"anyOf": [schema, {"type": "null"}]}


RECORD_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["source_platform", "source_event_id", "source_url", "title", "categories_json"],
    "properties": {
        "source_platform": string(40, pattern="^[a-z][a-z0-9_]*$"),
        "source_event_id": string(256, minLength=1),
        "source_url": string(2048, format="uri"),
        "title": string(512, minLength=1),
        "description": string(60000),
        "organizer": nullable(string(512)),
        "categories_json": {"type": "array", "minItems": 1, "maxItems": 5,
                            "uniqueItems": True, "items": string(128, minLength=1)},
        "topics_json": {"type": "array", "items": string(128), "maxItems": 50},
        "formats_json": {"type": "array", "items": string(128), "maxItems": 50},
        "ticket_tiers_json": {"type": "array", "items": {"type": "object"}, "maxItems": 100},
        "price_cents": nullable({"type": "integer", "minimum": 0, "maximum": 2147483647}),
        "currency": nullable(string(3, pattern="^[A-Z]{3}$")),
        "attendee_count": nullable({"type": "integer", "minimum": 0, "maximum": 2147483647}),
        "capacity": nullable({"type": "integer", "minimum": 0, "maximum": 2147483647}),
        "starts_at": nullable(string(64, format="date-time")),
        "ends_at": nullable(string(64, format="date-time")),
        "timezone": nullable(string(128)),
        "location_type": nullable(string(64)),
        "location_json": {"type": "object"},
        "cover_image": nullable(string(2048, format="uri")),
        "lifecycle": {"enum": ["hidden", "published"]},
        "replaces_source_event_ids": {"type": "array", "uniqueItems": True, "maxItems": 100,
                                      "items": string(256, minLength=1)},
    },
}
INPUT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["record"], "properties": {"record": RECORD_SCHEMA},
}
VALIDATOR = Draft202012Validator(INPUT_SCHEMA, format_checker=FormatChecker())
TOOL = {
    "name": "upsert_listing",
    "description": "Upsert one scoped event listing; Luma URL reconciliation is atomic.",
    "inputSchema": INPUT_SCHEMA,
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
}


def bounded_json(value):
    """Bound nested provider data before serialization or schema validation."""
    pending = [(value, 0)]
    seen = 0
    while pending:
        item, depth = pending.pop()
        seen += 1
        if depth > 20 or seen > 4096:
            return False
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeError:
                return False
            if "\x00" in item:
                return False
        elif isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                return False
            pending.extend((key, depth + 1) for key in item)
            pending.extend((v, depth + 1) for v in item.values())
        elif isinstance(item, list):
            pending.extend((v, depth + 1) for v in item)
        elif type(item) is int:
            if abs(item) > 2**53 - 1:
                return False
        elif type(item) is float:
            if not math.isfinite(item) or (item.is_integer() and abs(item) > 2**53 - 1):
                return False
        elif item is not None and type(item) is not bool:
            return False
    return True


def record_bytes(record):
    """Size of the UTF-8 PostgreSQL jsonb text representation."""
    raw = json.dumps(record, ensure_ascii=False, allow_nan=False).encode()
    size = len(raw)
    pending = [record]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif type(value) is float:
            expanded = format(Decimal(str(value)), "f")
            if value == 0:
                expanded = expanded.lstrip("-")
            size += len(expanded) - len(json.dumps(value))
    return size


def valid(arguments):
    if not bounded_json(arguments) or not VALIDATOR.is_valid(arguments):
        return False
    try:
        record = arguments["record"]
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", record["source_platform"]):
            return False
        if any(not category.strip(" ") for category in record["categories_json"]):
            return False
        if "replaces_source_event_ids" in record:
            if (record["source_platform"] != "luma"
                    or record["source_event_id"] in record["replaces_source_event_ids"]):
                return False
        for key in ("starts_at", "ends_at"):
            value = record.get(key)
            if value is not None:
                if not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):"
                    r"[0-5][0-9]:[0-5][0-9](?:[.][0-9]+)?"
                    r"(?:Z|[+-](?:0[0-9]|1[0-5]):[0-5][0-9])", value
                ):
                    return False
                datetime.fromisoformat(value)
        if not record["title"].strip(" "):
            return False
        for key in ("source_url", "cover_image"):
            value = record.get(key)
            if value is None:
                continue
            match = re.fullmatch(
                r"https://([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                r"(?:[.][A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)"
                r"(?::([0-9]{1,5}))?(?:[/?#][A-Za-z0-9._~!$&'()*+,;=:@/?#%_-]*)?", value)
            if (not match or len(match[1]) > 253 or value.count("#") > 1
                    or (match[2] and not 1 <= int(match[2]) <= 65535)
                    or re.search(r"%(?![0-9A-Fa-f]{2})", value)):
                return False
            urlsplit(value).port
        return record_bytes(record) <= MAX_RECORD

    except (ValueError, UnicodeError, TypeError):
        return False


def upsert(dsn, record):
    # The login must have only EXECUTE on the function, never table privileges.
    # Return only after commit; connection errors after dispatch are uncertain.
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute("SET LOCAL statement_timeout = '15s'")
        row = conn.execute(
            "SELECT orcheo_event_store.upsert_listing(%s)", (Jsonb(record),)
        ).fetchone()
    return row[0]


def create_app(dsn: str, token: str):
    if not dsn or len(token) < 32 or not token.isascii():
        raise ValueError("A database DSN and a bearer token of at least 32 ASCII characters are required")

    async def endpoint(request: Request):
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), ("Bearer " + token).encode()):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        # This endpoint is for machine clients, never browser origins.
        if "origin" in request.headers:
            return Response(status_code=403)
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > MAX_REQUEST:
                return Response(status_code=413)
            body.extend(part)
        try:
            message = json.loads(body)
            if (not bounded_json(message) or not isinstance(message, dict)
                    or message.get("jsonrpc") != "2.0"):
                raise ValueError
            method, ident = message.get("method"), message.get("id")
            if "id" in message and type(ident) not in (str, int):
                raise ValueError
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": "Invalid request"}})

        def result(value):
            return JSONResponse({"jsonrpc": "2.0", "id": ident, "result": value})

        def error(code, text):
            return JSONResponse({"jsonrpc": "2.0", "id": ident,
                                 "error": {"code": code, "message": text}})

        if "id" not in message:
            return Response(status_code=202)
        if method == "initialize":
            version = params.get("protocolVersion")
            if version not in ("2025-11-25", "2025-06-18", "2025-03-26"):
                version = "2025-11-25"
            return result({"protocolVersion": version, "capabilities": {"tools": {}},
                           "serverInfo": {"name": "orcheo-event-store", "version": "1"}})
        if method == "ping":
            return result({})
        if method == "tools/list" and not params.get("cursor"):
            return result({"tools": [TOOL]})
        if method == "tools/call":
            if params.get("name") != TOOL["name"] or not valid(params.get("arguments")):
                return error(-32602, "Invalid tool arguments")
            # Blocking database work must not hold the ASGI event loop.
            from starlette.concurrency import run_in_threadpool
            try:
                value = await run_in_threadpool(upsert, dsn, params["arguments"]["record"])
            except (psycopg.Error, ValueError, TypeError):
                return result({"isError": True, "content": [
                    {"type": "text", "text": "Listing operation failed or outcome is unknown."}]})
            return result({"structuredContent": value, "content": [
                {"type": "text", "text": json.dumps(value, separators=(",", ":"))}]})
        return error(-32601, "Method not found")

    return Starlette(routes=[Route("/mcp", endpoint, methods=["POST"])])


def main():
    import uvicorn

    app = create_app(os.environ.get("ORCHEO_EVENT_STORE_DSN", ""),
                     os.environ.get("ORCHEO_EVENT_STORE_TOKEN", ""))
    uvicorn.run(app, host="127.0.0.1", port=8746, access_log=False)


if __name__ == "__main__":
    main()
