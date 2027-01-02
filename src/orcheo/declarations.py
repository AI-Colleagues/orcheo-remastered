"""Static schedule and webhook declarations in the workflow dialect."""

import ast
import re

from .calendar import CalendarSchedule
from .core import Diagnostic, canonical

NAMES = {"schedule", "webhook"}


def literal(compiler, node):
    if isinstance(node, ast.Dict):
        return {key: literal(compiler, value)
                for key, value in compiler.mapping(node).items()}
    if isinstance(node, ast.List):
        return [literal(compiler, value) for value in node.elts]
    if isinstance(node, ast.Constant) and type(node.value) in (str, int, float, bool, type(None)):
        value = node.value
    elif (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
          and isinstance(node.operand, ast.Constant)
          and type(node.operand.value) in (int, float)):
        value = -node.operand.value
    else:
        compiler.fail("UNSUPPORTED_SYNTAX", node, hint="Trigger arguments must be JSON literals.")
    try:
        canonical(value)
    except ValueError:
        compiler.fail("INVALID_LITERAL", node)
    return value


def collect(compiler, tree):
    """Remove standalone declarations before the graph parser splits graphs."""
    declarations = {}
    body = []
    for stmt in tree.body:
        call = stmt.value if isinstance(stmt, ast.Expr) else None
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id in NAMES):
            body.append(stmt)
            continue
        kind = call.func.id
        allowed = ({"cron", "dtstart", "timezone", "rrule", "inputs"}
                   if kind == "schedule" else {"inputs", "from_payload", "delivery_header", "rate_limit"})
        values = compiler.call(call, 1, allowed)
        name = compiler.string(call.args[0])
        compiler.identifier(name, call.args[0])
        if name in declarations:
            compiler.fail("DUPLICATE_DECLARATION", call)
        if len(declarations) >= 100:
            compiler.fail("PAYLOAD_LIMIT", call)
        args = {key: literal(compiler, value) for key, value in values.items()}
        inputs = args.pop("inputs", {})
        if not isinstance(inputs, dict):
            compiler.fail("INVALID_INPUT", call, path="/inputs")
        if kind == "schedule":
            config = args
            config.setdefault("timezone", "UTC")
            try:
                from .triggers import Cron, zone
                if "cron" in config:
                    if set(config) != {"cron", "timezone"}:
                        raise ValueError
                    Cron(config["cron"])
                    zone(config["timezone"])
                else:
                    CalendarSchedule.from_config(config)
            except (Diagnostic, ValueError, TypeError):
                compiler.fail("INVALID_SCHEDULE", call)
            declarations[name] = {"kind": kind, "inputs": inputs, "schedule": config}
        else:
            mapping = args.get("from_payload", {})
            if not isinstance(mapping, dict) or set(mapping) & set(inputs):
                compiler.fail("INVALID_WEBHOOK", call, path="/from_payload")
            for key, path in mapping.items():
                if (not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key)
                        or not isinstance(path, str) or not path.startswith("/")
                        or len(path) > 256 or re.search(r"~(?![01])", path)):
                    compiler.fail("INVALID_WEBHOOK", call, path="/from_payload")
            header = args.get("delivery_header")
            if header is not None and (
                not isinstance(header, str) or header.lower() != "x-delivery-id"
            ):
                compiler.fail("INVALID_WEBHOOK", call, path="/delivery_header")
            declarations[name] = {"kind": kind, "inputs": inputs, "from_payload": mapping}
            if header:
                declarations[name]["delivery_header"] = header
            rate = args.get("rate_limit")
            if rate is not None:
                from .triggers import check_rate_limit
                try:
                    if not isinstance(rate, dict) or set(rate) != {"requests", "window_seconds"}:
                        raise ValueError
                    check_rate_limit({"requests": rate["requests"], "windowSeconds": rate["window_seconds"]})
                except (Diagnostic, ValueError):
                    compiler.fail("INVALID_WEBHOOK", call, path="/rate_limit")
                declarations[name]["rate_limit"] = rate
    return ast.Module(body=body, type_ignores=[]), declarations
