"""Static custom-node validation and bounded, isolated execution."""

from __future__ import annotations

import ast
import base64
import copy
import hashlib
import importlib.metadata
import json
import os
import signal
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from .core import Diagnostic, canonical, digest, exceeds, parse_json

MICROPYTHON_VERSION = "0.1a2"
WASMTIME_VERSION = "51.0.0"
WASM_SHA256 = "1c054a4d21d4a6589bc568821ebf562889988ddaaf8a17a2e2985a56cf228051"
MAX_SOURCE = 64 * 1024
MAX_OUTPUT = 64 * 1024
WALL_SECONDS = 5
# Measure serialized size before writing: escaping a large string can exhaust
# fuel before the WASI output limit is reached.
RESULT_WRITER = r"""
def _result_size(_v, _budget):
    if _b.isinstance(_v, _b.str):
        if _b.len(_v) + 2 > _budget:
            return _budget + 1
        if _b.len(_v) <= 256:
            return _b.len(_json.dumps(_v).encode('utf-8'))
        _n = _b.len(_v.encode('utf-8')) + 2
        if _n > _budget:
            return _n
        # Count a likely escape first. Each count adds only bytes that the
        # encoder must emit; this is a safe lower bound for arbitrary strings.
        _first = _v[0]
        # Prefer a six-byte control escape found in a bounded sample.
        _sample = _first
        for _c in _v[:32]:
            if _b.ord(_c) < 32 and _c not in ('\t', '\n', '\r'):
                _sample = _c
                break
        if _b.ord(_sample) < 32 and _sample not in ('\t', '\n', '\r'):
            _n += 5 * _v.count(_sample)
            if _n > _budget:
                return _n
        if _first in ('"', '\\', '\t', '\n', '\r'):
            _n += _v.count(_first)
        if _n > _budget:
            return _n
        # More scans are cheap for short strings but can exhaust guest fuel
        # for long strings. The bounded output stream remains the backstop.
        for _c in ('"', '\r', '\\', '\n', '\t'):
            if _c != _first and _b.len(_v) < 30000:
                _n += _v.count(_c)
                if _n > _budget:
                    return _n
        return _n
    if _b.isinstance(_v, (_b.list, _b.tuple)):
        _n = 2 * _b.len(_v) if _v else 2
        for _item in _v:
            if _n > _budget:
                return _n
            _n += _result_size(_item, _budget - _n)
        return _n
    if _b.isinstance(_v, _b.dict):
        _n = 4 * _b.len(_v) if _v else 2
        for _key in _v:
            if _n > _budget:
                return _n
            _n += _result_size(_key, _budget - _n)
            if _n > _budget:
                return _n
            _n += _result_size(_v[_key], _budget - _n)
        return _n
    return _b.len(_json.dumps(_v).encode('utf-8'))
# The result envelope and trailing newline take 13 bytes.
if _result_size(_value, _limit - 13) > _limit - 13:
    _b.print('{"output_limit":true}')
else:
    _json.dump({'result': _value}, _sys.stdout)
    _b.print()
"""

BUILTINS = {
    "abs", "all", "any", "bool", "dict", "enumerate", "float", "int", "len",
    "isinstance", "list", "max", "min", "range", "reversed", "round", "sorted", "str", "sum",
    "tuple", "zip",
}
# Existing stored nodes may bind the newly supported name. Preserve those
# bindings while allowing calls to the builtin when it is not shadowed.
RESERVED_BUILTINS = BUILTINS - {"isinstance"}
METHODS = {"get", "items", "keys", "values", "join", "lower", "upper", "strip",
           "startswith", "endswith", "split", "replace"}
TYPES = {"str": "string", "int": "integer", "float": "number", "bool": "boolean",
         "dict": "object", "list": "array"}
SYNTAX = (
    ast.Return, ast.Assign, ast.AugAssign, ast.If, ast.For, ast.While,
    ast.Break, ast.Continue, ast.Pass, ast.Expr,
    ast.Constant, ast.Name, ast.Load, ast.Store, ast.List, ast.Tuple, ast.Dict,
    ast.Subscript, ast.Slice, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
    ast.IfExp, ast.Call, ast.keyword, ast.Attribute, ast.ListComp, ast.DictComp,
    ast.GeneratorExp, ast.comprehension, ast.JoinedStr, ast.FormattedValue,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.USub,
    ast.UAdd, ast.Not, ast.And, ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE,
    ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot,
)


@lru_cache(maxsize=1)
def provenance():
    import micropython_wasm

    path = Path(micropython_wasm.default_wasm_path())
    versions = {
        "micropython-wasm": importlib.metadata.version("micropython-wasm"),
        "wasmtime": importlib.metadata.version("wasmtime"),
        "wasmSha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    if versions != {"micropython-wasm": MICROPYTHON_VERSION,
                    "wasmtime": WASMTIME_VERSION, "wasmSha256": WASM_SHA256}:
        raise Diagnostic("NODE_RUNTIME_MISMATCH")
    return versions


def invalid():
    raise Diagnostic("INVALID_CUSTOM_NODE")


def annotation(node):
    if isinstance(node, ast.Name) and node.id in TYPES:
        return {"type": TYPES[node.id]}
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "list":
        return {"type": "array", "items": annotation(node.slice)}
    invalid()


@lru_cache(maxsize=256)
def validate_guest_source(source):
    # Compile in the guest without calling the function.
    guest(source + "\nprint('null')\n")


def definition(fn):
    """Validate a function AST without evaluating its annotations or body."""
    if not isinstance(fn, ast.FunctionDef) or len(fn.decorator_list) != 1 or not (
        isinstance(fn.decorator_list[0], ast.Name) and fn.decorator_list[0].id == "node"
    ):
        invalid()
    args = fn.args
    if (args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg
            or args.defaults or args.kw_defaults
            or fn.name.startswith("_") or fn.name in RESERVED_BUILTINS):
        invalid()
    params = {}
    for arg in args.args:
        if arg.arg.startswith("_") or arg.arg in params or arg.arg in RESERVED_BUILTINS:
            invalid()
        params[arg.arg] = annotation(arg.annotation)
    result = annotation(fn.returns)
    local = set(params)

    def target(node):
        if isinstance(node, ast.Name) and not node.id.startswith("_") and node.id not in RESERVED_BUILTINS:
            local.add(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for item in node.elts:
                target(item)
        else:
            invalid()

    for stmt in fn.body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Assign):
                for item in node.targets:
                    target(item)
            elif isinstance(node, ast.AugAssign):
                target(node.target)
            elif isinstance(node, (ast.For, ast.comprehension)):
                target(node.target)
    for stmt in fn.body:
        for node in ast.walk(stmt):
            if not isinstance(node, SYNTAX):
                invalid()
            if isinstance(node, ast.Name) and node.id not in local | BUILTINS:
                invalid()
            if isinstance(node, ast.Attribute) and node.attr not in METHODS:
                invalid()
            if isinstance(node, ast.Call):
                if not (
                    isinstance(node.func, ast.Name) and node.func.id in BUILTINS
                    and node.func.id not in local and node.func.id != fn.name
                    or isinstance(node.func, ast.Attribute) and node.func.attr in METHODS
                ) or any(kw.arg is None for kw in node.keywords):
                    invalid()
            if isinstance(node, ast.comprehension) and node.is_async:
                invalid()
            if isinstance(node, ast.Constant) and type(node.value) not in (str, int, float, bool, type(None)):
                invalid()
            if isinstance(node, ast.FormattedValue) and node.format_spec is not None:
                invalid()
    clean = copy.deepcopy(fn)
    clean.decorator_list = []
    clean.returns = None
    for arg in clean.args.args:
        arg.annotation = None
    source = ast.unparse(ast.fix_missing_locations(clean))
    if len(source.encode()) > MAX_SOURCE:
        invalid()
    spec = {
        "name": fn.name,
        "source": source,
        "arguments": {"type": "object", "properties": params, "required": list(params),
                      "additionalProperties": False},
        "result": result,
        "runtime": provenance(),
    }
    spec["digest"] = digest(spec)
    validate_guest_source(source)
    return spec


def guest(code):
    """Run one WASI instance in a disposable process with bounded streams."""
    if len(code.encode()) > 4 * 1024 * 1024:
        raise Diagnostic("NODE_LIMIT")
    env = {"PATH": os.defpath, "LANG": "C.UTF-8"}
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-m", "orcheo.node_worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, close_fds=True,
        )
        try:
            out, _ = proc.communicate(code.encode(), timeout=WALL_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise Diagnostic("NODE_LIMIT") from None
    except OSError:
        raise Diagnostic("NODE_FAILED") from None
    if proc.returncode == 75 or len(out) > MAX_OUTPUT:
        raise Diagnostic("NODE_OUTPUT_LIMIT")
    if proc.returncode in (73, -signal.SIGXCPU):
        raise Diagnostic("NODE_LIMIT")
    if proc.returncode != 0:
        raise Diagnostic("NODE_FAILED")
    try:
        return out.decode("utf-8", "strict")
    except UnicodeError:
        raise Diagnostic("NODE_INVALID_RESULT") from None


def invoke(spec, args):
    if spec["runtime"] != provenance() or digest({k: v for k, v in spec.items() if k != "digest"}) != spec["digest"]:
        raise Diagnostic("NODE_RUNTIME_MISMATCH")
    validate_spec(canonical(spec))
    try:
        if exceeds(args):
            raise Diagnostic("NODE_LIMIT")
        # MicroPython's JSON decoder does not combine escaped surrogate pairs.
        # Transport UTF-8 as ASCII so it sees actual Unicode characters.
        payload = base64.b64encode(canonical(args)).decode("ascii")
    except (ValueError, TypeError, RecursionError):
        raise Diagnostic("NODE_INVALID_RESULT") from None
    code = (
        spec["source"] + "\nimport json as _json, binascii as _bin, sys as _sys, builtins as _b\n"
        + f"_value = {spec['name']}(**_json.loads(_bin.a2b_base64({payload!r}).decode('utf-8')))\n"
        + f"_limit = {MAX_OUTPUT}\n" + RESULT_WRITER
    )
    try:
        value = parse_json(guest(code))
        if value == {"output_limit": True}:
            raise Diagnostic("NODE_OUTPUT_LIMIT")
        if not isinstance(value, dict) or set(value) != {"result"}:
            raise ValueError
        canonical(value)
    except (ValueError, TypeError, RecursionError):
        raise Diagnostic("NODE_INVALID_RESULT") from None
    return value["result"]


@lru_cache(maxsize=256)
def validate_spec(encoded):
    """Revalidate a stored definition before giving it to the guest."""
    spec = json.loads(encoded)
    inverse = {value: key for key, value in TYPES.items()}

    def type_ast(schema):
        if schema.get("type") == "array" and "items" in schema:
            return ast.Subscript(value=ast.Name(id="list", ctx=ast.Load()),
                                 slice=type_ast(schema["items"]), ctx=ast.Load())
        name = inverse.get(schema.get("type"))
        if not name:
            invalid()
        return ast.Name(id=name, ctx=ast.Load())

    try:
        body = ast.parse(spec["source"]).body
        if len(body) != 1 or not isinstance(body[0], ast.FunctionDef):
            invalid()
        fn = body[0]
        fn.decorator_list = [ast.Name(id="node", ctx=ast.Load())]
        for arg in fn.args.args:
            arg.annotation = type_ast(spec["arguments"]["properties"][arg.arg])
        fn.returns = type_ast(spec["result"])
        if definition(fn) != spec:
            invalid()
    except (SyntaxError, KeyError, TypeError, ValueError):
        invalid()
