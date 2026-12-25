"""Shared JSON representation and structured diagnostics."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

IR_VERSION = 1
MAX_BYTES = 2 * 1024 * 1024
MAX_STEPS = 100


class Diagnostic(Exception):
    def __init__(self, code: str, *, exit_code: int = 2, **details: Any):
        super().__init__(code)
        self.data = {"code": code, **details}
        self.exit_code = exit_code


def conflict(code: str, **details: Any) -> Diagnostic:
    return Diagnostic(code, exit_code=3, **details)


class PermissionDenied(Diagnostic):
    """`ACCESS_DENIED` for a caller whose token is recognized but whose grant
    lacks the permission. It doesn't count as a failed token check."""

    def __init__(self) -> None:
        super().__init__("ACCESS_DENIED", exit_code=3)


def canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def exceeds(value: Any, limit: int = MAX_BYTES) -> bool:
    """Whether a JSON value's canonical form is over `limit` bytes, found
    without building it whole: a value that names one large string many times
    holds little memory, and its canonical form holds a copy for each."""
    encode = json.JSONEncoder(ensure_ascii=False, allow_nan=False).encode
    size = 0
    # An explicit stack: a value `canonical` takes can be nested far deeper
    # than Python can recurse.
    pending = [iter((value,))]
    while pending:
        for item in pending[-1]:
            children = None
            if isinstance(item, dict):
                # The braces, colons and commas, then the keys.
                size += max(2, 2 * len(item) + 1)
                size += sum(len(encode(key).encode()) for key in item)
                children = item.values()
            elif isinstance(item, (list, tuple)):
                size += max(2, len(item) + 1)
                children = item
            elif type(item) is int:
                size += len(str(item))  # `encode` is slow for numbers.
            else:
                size += len(encode(item).encode())
            if size > limit:
                return True
            if children is not None:
                pending.append(iter(children))
                break
        else:
            pending.pop()
    return False


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def source_digest(source: str) -> str:
    return hashlib.sha256(source.encode()).hexdigest()


def new_id() -> str:
    return uuid4().hex


def pointer(value: Any) -> str:
    return str(value).replace("~", "~0").replace("/", "~1")


def read_json(path: str | Path) -> Any:
    try:
        data = Path(path).read_bytes()
        if len(data) > MAX_BYTES:
            raise Diagnostic("PAYLOAD_LIMIT")
        return parse_json(data)
    except (OSError, ValueError, UnicodeError) as exc:
        raise Diagnostic("INVALID_JSON") from exc


def parse_json(data: bytes | str) -> Any:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(_):
        raise ValueError("Non-finite JSON number")

    value = json.loads(data, object_pairs_hook=unique, parse_constant=invalid_constant)
    canonical(value)
    return value


def write_json(path: str | Path, value: Any) -> None:
    Path(path).write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def plan_digest(plan: dict) -> str:
    return digest(plan)


def envelope(data=None, diagnostics=(), *, ok=True):
    return {"version": 1, "ok": ok, "data": data, "diagnostics": list(diagnostics)}
