"""Compile the v1 workflow dialect from Python AST into a canonical JSON plan."""

from __future__ import annotations

from array import array
import ast
import difflib
from itertools import accumulate
import keyword
import re
from dataclasses import dataclass
from typing import Callable

from jsonschema import Draft202012Validator

from .catalog import Catalog
from . import graph_rules
from .core import (
    Diagnostic,
    IR_VERSION,
    MAX_BYTES,
    MAX_STEPS,
    canonical,
    exceeds,
    conflict,
    digest,
    plan_digest,
    pointer,
    source_digest,
)
from .schemas import bounded_error, first_error, schema_validator

START = "__start__"
END = "__end__"
# What a preview's calls, with the inputs written into them, may take.
PREVIEW_BYTES = 4 * MAX_BYTES
TYPES = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "dict": "object",
    "list": "array",
}
CONSTRAINTS = {
    "min_length": "minLength",
    "max_length": "maxLength",
    "minimum": "minimum",
    "maximum": "maximum",
    "min_items": "minItems",
    "max_items": "maxItems",
    "pattern": "pattern",
}
DIALECT = ["END", "Input", "START", "StateGraph", "each", "item", "node", "schedule", "state", "tool", "webhook"]
PLANNED_GRAPH = (
    "Use add_edge for forks and list-source joins, or add_conditional_edges "
    "with a state comparison using == or != and both Boolean destinations."
)
# Repair guidance for syntax outside the v1 dialect. Every diagnostic keeps
# its stable code; the hint says what the dialect accepts instead.
HINTS = {
    "statement": (
        "A workflow holds only the orcheo import, tool(...) definitions, one "
        "StateGraph(...), graph.add_node(...), graph.add_edge(...) and "
        "graph.add_conditional_edges(...) calls, and "
        "workflow = graph.compile(...). Use schedule(...) and webhook(...) "
        "for named trigger declarations. Run orcheo validate --help for the "
        "workflow shape."
    ),
    "module": (
        "Workflows can't import modules or run host Python. Import only from "
        "orcheo: from orcheo import " + ", ".join(DIALECT) + "."
    ),
    "import_order": "Put the orcheo import first, before definitions and the graph.",
    "import_alias": "Import names without renaming them with as.",
    "import_repeat": "Import each name once.",
    "argument": (
        "Arguments are literal JSON values (strings, numbers, booleans, None, "
        "lists and dicts with string keys) or references such as state.owner "
        "and state.fetch.body."
    ),
    "graph_method": "Use add_node, add_edge or add_conditional_edges. " + PLANNED_GRAPH,
    "edges": (
        "Each step must run at most once. Use a list-source join for concurrent "
        "paths and separate incoming edges only for exclusive paths. " + PLANNED_GRAPH
    ),
    "graph": "A workflow declares one StateGraph.",
    "after_compile": (
        "Declare every step and edge before workflow = graph.compile(...). "
        "Trigger declarations may appear anywhere at module scope."
    ),
    "custom_node": (
        "Custom @node functions are planned but not yet supported. Use a tool "
        "from the catalog instead: orcheo nodes search <keyword>."
    ),
    "iteration": (
        "Iterating with each and item is planned but not yet supported. A "
        "workflow cannot iterate over a list yet."
    ),
    "input_type": (
        "Declare an input as str, int, float, bool, dict, list[<type>] or "
        "Input(<type>, <constraint>=<literal>, ...)."
    ),
}
PLANNED_IMPORTS = {}


def server_validator(contract, side="arguments"):
    """The validator for a remote tool's `side` schema, in the dialect it
    declares; None for a local tool, whose schemas are Orcheo's own."""
    if contract.get("decoder") != "remote":
        return None
    return schema_validator(contract[side])


def validation_error(value, schema, limited=None):
    if limited is None:
        error = first_error(value, schema)
    else:
        # A server or a workflow wrote the schema, so checking has limits.
        error = bounded_error(value, schema, limited)
    if error is not None:
        return error
    if not isinstance(schema, dict):
        return None
    if schema.get("x-nonblank") and isinstance(value, str) and not value.strip():
        return []
    if schema.get("x-export-path") and isinstance(value, str):
        filename = value.removeprefix("/exports/")
        if (
            not value.startswith("/exports/")
            or filename in ("", ".", "..")
            or any(c in filename for c in "/\\\0\n\r")
        ):
            return []
    return None


def validate_value(value, schema, code, path, step=None, limited=None):
    where = {} if step is None else {"step": step}
    try:
        error = validation_error(value, schema, limited)
    except Diagnostic as exc:
        raise Diagnostic(
            exc.data["code"], exit_code=exc.exit_code, path=path, **where
        ) from None
    if error is not None:
        path += "".join("/" + pointer(part) for part in error)
        raise Diagnostic(code, path=path, **where)


def validate_inputs(inputs, schema):
    """Check run inputs against the workflow's input schema. The workflow's author
    wrote its patterns, so the check has limits."""
    validate_value(
        inputs,
        schema,
        "INVALID_INPUT",
        "/inputs",
        limited=Draft202012Validator,
    )


def validate_defaults(defaults, schema):
    """Validate a partial input object against the declared input types."""
    if not isinstance(defaults, dict):
        raise Diagnostic("INVALID_INPUT", path="/defaults")
    if exceeds(defaults):
        raise Diagnostic("PAYLOAD_LIMIT", path="/defaults")
    partial = {**schema, "required": []}
    validate_value(defaults, partial, "INVALID_INPUT", "/defaults", limited=Draft202012Validator)
    return defaults


def effective_inputs(plan, overrides):
    """Apply top-level defaults, then validate the complete input object."""
    if not isinstance(overrides, dict):
        raise Diagnostic("INVALID_INPUT", path="/inputs")
    inputs = {**plan.get("defaults", {}), **overrides}
    validate_inputs(inputs, plan["inputs"])
    return inputs


def schema_types(schema):
    """The JSON types a schema allows, as a set, or None when it doesn't
    say. A remote tool may list several, as in ["string", "null"]."""
    kind = schema.get("type")
    if isinstance(kind, str):
        return {kind}
    if isinstance(kind, list) and kind and all(isinstance(k, str) for k in kind):
        return set(kind)
    return None


def keywords_of(schema):
    """The keywords of `schema` to reason from. A boolean schema has none."""
    return schema if isinstance(schema, dict) else {}


def required_names(schema):
    # Before draft 4, `required` was a boolean on the property itself.
    names = schema.get("required")
    return names if isinstance(names, list) else []


def item_schema(schema, index):
    """The schema of an array's item at `index`. A tuple is `prefixItems`, or
    before draft 2020-12 a list of `items`."""
    prefix, rest = schema.get("prefixItems"), schema.get("items", {})
    if isinstance(rest, list):
        prefix, rest = rest, schema.get("additionalItems", {})
    if isinstance(prefix, list) and 0 <= index < len(prefix):
        return prefix[index]
    return rest


def reference(expr):
    return isinstance(expr, dict) and set(expr) == {"$state"}


def children(expr):
    if isinstance(expr, dict):
        return expr.get("$object", expr).items()
    return enumerate(expr) if isinstance(expr, list) else ()


def is_dynamic(expr):
    return reference(expr) or any(is_dynamic(value) for _, value in children(expr))


def literal_value(expr):
    if isinstance(expr, list):
        return [literal_value(value) for value in expr]
    if isinstance(expr, dict):
        return {key: literal_value(value) for key, value in children(expr)}
    return expr


def keyword_name(name):
    """Whether Python can write an argument of this name as a keyword."""
    return name.isidentifier() and not keyword.iskeyword(name)


def unpacked(names):
    """How a step call writes arguments that can't be keywords."""
    return "**{" + ", ".join(f"{name!r}: ..." for name in names) + "}"


def argument_site(call, name):
    """The keyword, or the key in a ** dictionary, that names an argument."""
    for item in call.keywords:
        if item.arg == name:
            return item
        if item.arg is None:
            for key in item.value.keys:
                if key.value == name:
                    return key


MAX_ITEMS = 100
MAX_INVOCATIONS = 10_000
MAX_GRAPH_DEPTH = 5


def write_set(plan):
    return [path[0] if len(path) == 1 else {"path": list(path), "limit": min(MAX_INVOCATIONS, MAX_ITEMS ** (len(path) - 1))}
            for path, step in leaf_steps(plan) if step["effect"] == "write"]


def leaf_steps(plan, prefix=()):
    """Yield graph-qualified leaf steps, including steps in child graphs."""
    for name in plan.get("route", plan["steps"]):
        step = plan["steps"][name]
        path = (*prefix, name)
        if "each" in step:
            yield from leaf_steps(step["each"]["plan"], path)
        else:
            yield path, step


def step_key(path):
    return "/".join(path)


def invocation_key(path):
    return path[0] if len(path) == 1 else canonical(list(path)).decode()


def invocation_path(key):
    import json

    return json.loads(key) if key.startswith("[") else [key]


def graph_path(path):
    return tuple(part for part in path if type(part) is str)


def write_limits(writes):
    limits = {}
    if not isinstance(writes, list):
        raise Diagnostic("INVALID_WRITE_LIMIT")
    for entry in writes:
        if isinstance(entry, str):
            path, limit = (entry,), 1
        elif isinstance(entry, dict) and set(entry) == {"path", "limit"}:
            path, limit = entry["path"], entry["limit"]
            if not isinstance(path, list) or len(path) < 2:
                raise Diagnostic("INVALID_WRITE_LIMIT")
            path = tuple(path)
        else:
            raise Diagnostic("INVALID_WRITE_LIMIT")
        if (not path or not all(isinstance(part, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", part)
                                for part in path)
            or type(limit) is not int or not 1 <= limit <= min(MAX_INVOCATIONS, MAX_ITEMS ** (len(path) - 1))
                or path in limits):
            raise Diagnostic("INVALID_WRITE_LIMIT")
        limits[path] = limit
    return limits


def flat_steps(plan):
    return {step_key(path): step for path, step in leaf_steps(plan)}


def compiler_leaves(compiler, prefix=()):
    for name, (selector, _, _) in compiler.nodes.items():
        path = (*prefix, name)
        if name in compiler.each:
            yield from compiler_leaves(compiler.subgraphs[compiler.each[name]["graph"]], path)
        else:
            yield step_key(path), selector


def bound_item(expr):
    if expr == {"$item": True}:
        return {"$state": ["__item"]}
    if isinstance(expr, dict):
        return {key: bound_item(value) for key, value in expr.items()}
    if isinstance(expr, list):
        return [bound_item(value) for value in expr]
    return expr


@dataclass
class Compilation:
    recipe: str
    source: str
    plan: dict
    manifests: list
    diagnostics: list
    source_map: dict

    @property
    def digest(self):
        return plan_digest(self.plan)


class Compiler:
    def __init__(
        self,
        source,
        filename="workflow.py",
        catalog=None,
        resolve_pin: Callable | None = None,
        defaults=None,
    ):
        self.source = source
        self.filename = filename
        self.catalog = catalog or Catalog()
        self.resolve_pin = resolve_pin
        self.literal_defaults = defaults if isinstance(defaults, dict) else {}
        self.definitions = {}
        self.custom = {}
        self.each = {}
        self.subgraphs = {}
        self.tree = None
        self.budget = [0]
        self.depth = 0
        self.inputs = {}
        self.nodes = {}
        self.edges = []
        self.branches = []
        self.branch_sites = {}
        self.graph_spec = None
        self.available_at = None
        self.final_available = None
        self.parallel = set()
        self.graph = None
        self.root = None
        self.imports = set()
        self.diagnostics = []
        self.manifests = {}
        self.source_map = {}
        self.triggers = {}
        self.trigger_imports = set()
        self.lines = None
        self.columns = {}

    def bind_literal_defaults(self, expr):
        """Pin direct string input defaults used in literal-only tool arguments."""
        if reference(expr):
            path = expr["$state"]
            if (len(path) == 1 and path[0] in self.inputs
                    and isinstance(self.literal_defaults.get(path[0]), str)
                    and self.inputs[path[0]].get("type") == "string"):
                name = path[0]
                value = self.literal_defaults[name]
                # An override must never imply that the reviewed literal changed.
                self.inputs[name]["const"] = value
                return value
            return expr
        if isinstance(expr, list):
            return [self.bind_literal_defaults(value) for value in expr]
        return expr

    def location(self, node):
        # A workflow has a position for every input and argument, so the source
        # is split once and each line is counted once.
        if self.lines is None:
            # Split where Python's parser ends a line. splitlines() also splits
            # on form feeds and other separators, which would shift the line.
            self.lines = [
                line.encode() for line in re.split(r"\r\n?|\n", self.source)
            ]
        line = self.lines[node.lineno - 1]
        column = node.col_offset
        if not line.isascii():
            starts = self.columns.get(node.lineno)
            if starts is None:
                # The characters that start before each byte offset.
                starts = self.columns[node.lineno] = array(
                    "L",
                    accumulate((byte & 0xC0 != 0x80 for byte in line), initial=0),
                )
            column = starts[column]
        return {"file": self.filename, "line": node.lineno, "column": column + 1}

    def fail(self, code, node, **details):
        raise Diagnostic(code, severity="error", source=self.location(node), **details)

    def call(self, expr, positional, names):
        if not isinstance(expr, ast.Call):
            self.fail("UNSUPPORTED_SYNTAX", expr, hint=HINTS["statement"])
        label = ast.unparse(expr.func)
        if len(expr.args) != positional:
            self.fail(
                "UNSUPPORTED_SYNTAX",
                expr,
                hint=f"{label}(...) takes {positional} positional "
                f"argument{'' if positional == 1 else 's'}.",
            )
        result = {}
        for arg in expr.keywords:
            if arg.arg is not None:
                written = [(arg.arg, arg.value, arg)]
            elif names is None and isinstance(arg.value, ast.Dict):
                # A step call takes whatever names its tool has, so it may
                # spell out in a dictionary those Python can't write.
                values = self.mapping(arg.value)
                for key in arg.value.keys:
                    # Refuses, as for a value, a string that isn't valid text.
                    self.expression(key)
                written = zip(values, values.values(), arg.value.keys)
            else:
                self.fail(
                    "UNSUPPORTED_SYNTAX",
                    arg,
                    hint="Pass each keyword argument by name, without **."
                    if names is not None
                    else "Only a dictionary written out in place can follow **, "
                    'such as **{"reply-to": state.sender}.',
                )
            for name, value, site in written:
                if name in result:
                    self.fail(
                        "UNSUPPORTED_SYNTAX", site, hint="Pass each argument once."
                    )
                if names is not None and name not in names:
                    self.fail(
                        "UNSUPPORTED_SYNTAX",
                        site,
                        name=name,
                        expected=sorted(names),
                        hint=f"{label}(...) accepts the keywords {', '.join(sorted(names))}."
                        if names
                        else f"{label}(...) takes no keyword arguments.",
                    )
                result[name] = value
        return result

    def name(self, expr):
        if isinstance(expr, ast.Name):
            return expr.id
        return None

    def string(self, expr):
        if not isinstance(expr, ast.Constant) or type(expr.value) is not str:
            self.fail("EXPECTED_LITERAL_STRING", expr)
        return expr.value

    def identifier(self, name, expr):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) or keyword.iskeyword(name):
            self.fail("INVALID_IDENTIFIER", expr, name=name)
        return name

    def mapping(self, expr):
        if not isinstance(expr, ast.Dict):
            self.fail("EXPECTED_MAPPING", expr)
        result = {}
        for key_node, value in zip(expr.keys, expr.values):
            if key_node is None:
                self.fail(
                    "UNSUPPORTED_SYNTAX", expr, hint="Write each key out, without **."
                )
            key = self.string(key_node)
            if key in result:
                self.fail("DUPLICATE_KEY", key_node)
            result[key] = value
        return result

    def expression(self, expr):
        if isinstance(expr, ast.Name) and expr.id == "item" and getattr(self, "in_each", False):
            return {"$item": True}
        if isinstance(expr, ast.Constant) and type(expr.value) in (
            str,
            int,
            float,
            bool,
            type(None),
        ):
            try:
                canonical(expr.value)
            except ValueError:
                self.fail("INVALID_LITERAL", expr)
            return expr.value
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.USub):
            value = self.expression(expr.operand)
            if type(value) in (int, float):
                return -value
        if isinstance(expr, ast.List):
            return [self.expression(value) for value in expr.elts]
        if isinstance(expr, ast.Dict):
            result = {
                key: self.expression(value) for key, value in self.mapping(expr).items()
            }
            return (
                {"$object": result}
                if "$state" in result or "$object" in result
                else result
            )
        if isinstance(expr, (ast.Attribute, ast.Subscript)):
            path = []
            node = expr
            while isinstance(node, (ast.Attribute, ast.Subscript)):
                if isinstance(node, ast.Attribute):
                    path.append(node.attr)
                else:
                    value = self.expression(node.slice)
                    if type(value) not in (str, int) or (
                        type(value) is int and value < 0
                    ):
                        self.fail("INVALID_STATE_PATH", node)
                    path.append(value)
                node = node.value
            if self.name(node) == "state" and isinstance(path[-1], str):
                return {"$state": list(reversed(path))}
        self.fail("UNSUPPORTED_SYNTAX", expr, hint=HINTS["argument"])

    def input_schema(self, expr):
        if self.name(expr) in TYPES:
            return {"type": TYPES[expr.id]}
        if isinstance(expr, ast.Subscript) and self.name(expr.value) == "list":
            return {"type": "array", "items": self.input_schema(expr.slice)}
        if isinstance(expr, ast.Call) and self.name(expr.func) == "Input":
            values = self.call(expr, 1, set(CONSTRAINTS))
            schema = self.input_schema(expr.args[0])
            for key, value in values.items():
                literal = self.expression(value)
                if is_dynamic(literal) or isinstance(literal, (list, dict)):
                    self.fail("INVALID_INPUT_CONSTRAINT", value)
                allowed_kinds = {
                    "minLength": "string",
                    "maxLength": "string",
                    "pattern": "string",
                    "minItems": "array",
                    "maxItems": "array",
                }
                constraint = CONSTRAINTS[key]
                if (
                    constraint in allowed_kinds
                    and schema.get("type") != allowed_kinds[constraint]
                ):
                    self.fail("INVALID_INPUT_CONSTRAINT", value)
                if constraint in ("minimum", "maximum") and schema.get("type") not in (
                    "integer",
                    "number",
                ):
                    self.fail("INVALID_INPUT_CONSTRAINT", value)
                schema[constraint] = literal
            try:
                Draft202012Validator.check_schema(schema)
            except Exception:
                self.fail("INVALID_INPUT_CONSTRAINT", expr)
            return schema
        self.fail("UNSUPPORTED_INPUT_TYPE", expr, hint=HINTS["input_type"])

    def definition(self, name, expr):
        values = self.call(expr, 1, {"version", "connection"})
        selector = {"tool": self.string(expr.args[0])}
        selector.update({key: self.string(value) for key, value in values.items()})
        self.definitions[name] = selector

    def graph_declaration(self, name, expr):
        if self.graph is not None:
            self.fail("UNSUPPORTED_GRAPH_SHAPE", expr, hint=HINTS["graph"])
        values = self.call(expr, 0, {"inputs"})
        self.graph = name
        if "inputs" in values:
            for key, value in self.mapping(values["inputs"]).items():
                self.identifier(key, value)
                self.inputs[key] = self.input_schema(value)
                self.source_map[f"/inputs/{pointer(key)}"] = self.location(value)

    def assignment(self, stmt):
        if (
            len(stmt.targets) != 1
            or not isinstance(stmt.targets[0], ast.Name)
            or not isinstance(stmt.value, ast.Call)
        ):
            self.fail("UNSUPPORTED_SYNTAX", stmt, hint=HINTS["statement"])
        name = stmt.targets[0].id
        if (
            name in self.definitions
            or name in self.imports
            or name == self.graph
            or self.root
        ):
            self.fail("DUPLICATE_DECLARATION", stmt)
        expr = stmt.value
        if self.name(expr.func) == "tool":
            self.definition(name, expr)
        elif self.name(expr.func) == "StateGraph":
            self.graph_declaration(name, expr)
        elif (
            name == "workflow"
            and isinstance(expr.func, ast.Attribute)
            and self.name(expr.func.value) == self.graph
            and expr.func.attr == "compile"
        ):
            values = self.call(expr, 0, {"name", "output"})
            if set(values) != {"name", "output"}:
                self.fail("INVALID_ROOT", expr)
            recipe = self.string(values["name"])
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", recipe):
                self.fail("INVALID_RECIPE_NAME", values["name"])
            self.root = (recipe, self.expression(values["output"]), values["output"])
        elif isinstance(expr.func, ast.Attribute) and expr.func.attr == "compile":
            self.fail(
                "UNSUPPORTED_SYNTAX",
                stmt,
                hint="Compile the graph once, as workflow = graph.compile(name=..., output={...}).",
            )
        else:
            self.fail("UNSUPPORTED_SYNTAX", stmt, hint=HINTS["statement"])

    def endpoint(self, expr):
        name = self.name(expr)
        if name in ("START", "END"):
            return START if name == "START" else END
        value = self.string(expr)
        self.identifier(value, expr)
        return value

    def builder(self, stmt):
        expr = stmt.value
        if (
            not isinstance(expr, ast.Call)
            or not isinstance(expr.func, ast.Attribute)
            or self.name(expr.func.value) != self.graph
        ):
            self.fail("UNSUPPORTED_SYNTAX", stmt, hint=HINTS["statement"])
        if self.root:
            self.fail("UNSUPPORTED_SYNTAX", stmt, hint=HINTS["after_compile"])
        if expr.func.attr not in ("add_edge", "add_node", "add_conditional_edges"):
            self.fail(
                "UNSUPPORTED_SYNTAX",
                expr,
                name=expr.func.attr,
                expected=["add_edge", "add_node", "add_conditional_edges"],
                hint=HINTS["graph_method"],
            )
        if expr.func.attr == "add_conditional_edges":
            self.call(expr, 3, set())
            source = self.endpoint(expr.args[0])
            test = expr.args[1]
            if (
                not isinstance(test, ast.Compare)
                or len(test.ops) != 1
                or not isinstance(test.ops[0], (ast.Eq, ast.NotEq))
            ):
                self.fail("UNSUPPORTED_SYNTAX", test, hint="Compare a state value with a literal using == or !=.")
            left = self.expression(test.left)
            right = self.expression(test.comparators[0])
            if not reference(left) or is_dynamic(right):
                self.fail("UNSUPPORTED_SYNTAX", test, hint="Compare a state value with a literal using == or !=.")
            mapping = expr.args[2]
            if not isinstance(mapping, ast.Dict) or len(mapping.keys) != 2:
                self.fail("EXPECTED_MAPPING", mapping)
            targets = {}
            for key, value in zip(mapping.keys, mapping.values):
                if not isinstance(key, ast.Constant) or type(key.value) is not bool or key.value in targets:
                    self.fail("EXPECTED_MAPPING", mapping)
                targets[key.value] = self.endpoint(value)
            if set(targets) != {False, True}:
                self.fail("EXPECTED_MAPPING", mapping)
            self.branches.append({
                "from": source,
                "test": {"op": "eq" if isinstance(test.ops[0], ast.Eq) else "ne",
                         "left": left, "right": literal_value(right)},
                "true": targets[True], "false": targets[False],
            })
            self.branch_sites[source] = test
            return
        self.call(expr, 2, set())
        if expr.func.attr == "add_edge":
            source = expr.args[0]
            if isinstance(source, ast.List):
                source = [self.endpoint(item) for item in source.elts]
                if len(source) < 2:
                    self.fail("UNSUPPORTED_GRAPH_SHAPE", expr, hint="A join needs at least two source steps.")
            else:
                source = self.endpoint(source)
            self.edges.append(
                (source, self.endpoint(expr.args[1]), expr)
            )
            return
        step = self.identifier(self.string(expr.args[0]), expr.args[0])
        if step in self.nodes or step in self.inputs:
            self.fail("DUPLICATE_STEP", expr.args[0], step=step)
        node = expr.args[1]
        if isinstance(node, ast.Call) and self.name(node.func) == "each":
            values = self.call(node, 1, {"over", "inputs", "concurrency"})
            child = self.name(node.args[0])
            if child not in self.subgraphs or set(values) != {"over", "inputs", "concurrency"}:
                self.fail("UNSUPPORTED_GRAPH_SHAPE", node, hint="Bind a compiled child graph with over, inputs and concurrency.")
            limit = self.expression(values["concurrency"])
            if type(limit) is not int or not 1 <= limit <= 100:
                self.fail("UNSUPPORTED_GRAPH_SHAPE", values["concurrency"], hint="Use a concurrency from 1 to 100.")
            over = self.expression(values["over"])
            if not reference(over):
                self.fail("UNSUPPORTED_GRAPH_SHAPE", values["over"], hint="Iterate over a state reference.")
            self.in_each = True
            try:
                inputs = {key: self.expression(value) for key, value in self.mapping(values["inputs"]).items()}
            finally:
                self.in_each = False
            self.each[step] = {"graph": child, "over": over, "inputs": inputs, "concurrency": limit}
            self.nodes[step] = ({"each": child}, {}, node)
            self.source_map[f"/steps/{step}"] = self.location(node)
            return
        if (
            not isinstance(node, ast.Call)
            or self.name(node.func) not in self.definitions
        ):
            self.fail("UNKNOWN_DEFINITION", node, step=step)
        args = self.call(node, 0, None)
        self.nodes[step] = (self.definitions[node.func.id], args, node)
        self.source_map[f"/steps/{step}"] = self.location(node)
        for key, value in args.items():
            self.source_map[f"/steps/{step}/args/{pointer(key)}"] = self.location(value)

    def statement_hint(self, stmt):
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            if (
                isinstance(stmt, ast.ImportFrom)
                and stmt.module == "orcheo"
                and stmt.level == 0
            ):
                return HINTS["import_order"]
            return HINTS["module"]
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            self.name(decorator) == "node" for decorator in stmt.decorator_list
        ):
            return HINTS["custom_node"]
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            return HINTS["iteration"] + " " + HINTS["statement"]
        if isinstance(stmt, ast.If):
            return PLANNED_GRAPH + " " + HINTS["statement"]
        return HINTS["statement"]

    def split_graphs(self, tree):
        """Give each graph its own state scope, preserving original AST locations."""
        body = tree.body
        prefix = []
        index = 0
        while index < len(body):
            stmt = body[index]
            if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)
                    and self.name(stmt.value.func) == "StateGraph"):
                break
            prefix.append(stmt)
            index += 1
        if index == len(body):
            return tree
        while index < len(body):
            start = index
            decl = body[index]
            if not (isinstance(decl, ast.Assign) and isinstance(decl.value, ast.Call)
                    and self.name(decl.value.func) == "StateGraph"
                    and len(decl.targets) == 1 and isinstance(decl.targets[0], ast.Name)):
                self.fail("UNSUPPORTED_SYNTAX", decl, hint="Declare graphs in order, then compile each graph.")
            graph = decl.targets[0].id
            index += 1
            while index < len(body):
                stmt = body[index]
                if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)
                        and isinstance(stmt.value.func, ast.Attribute)
                        and stmt.value.func.attr == "compile"):
                    break
                index += 1
            if index == len(body):
                return tree
            stmt = body[index]
            if not (len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
                    and self.name(stmt.value.func.value) == graph):
                self.fail("INVALID_ROOT", stmt)
            alias = stmt.targets[0].id
            if alias == "workflow":
                return ast.Module(body=prefix + body[start:], type_ignores=[])
            if alias in self.subgraphs or alias in self.imports:
                self.fail("DUPLICATE_DECLARATION", stmt)
            import copy
            root = copy.deepcopy(stmt)
            root.targets[0].id = "workflow"
            if not any(kw.arg == "name" for kw in root.value.keywords):
                root.value.keywords.append(ast.keyword(arg="name", value=ast.Constant(value="child")))
            child = Compiler(self.source, self.filename, self.catalog)
            child.tree = ast.Module(body=prefix + body[start:index] + [root], type_ignores=[])
            child.subgraphs = dict(self.subgraphs)
            child.parse()
            self.subgraphs[alias] = child
            index += 1
        return tree

    def parse(self):
        if len(self.source.encode()) > MAX_BYTES:
            raise Diagnostic("PAYLOAD_LIMIT")
        try:
            tree = self.tree or ast.parse(self.source, filename=self.filename)
            if self.tree is None:
                from .declarations import collect
                original = tree
                tree, self.triggers = collect(self, tree)
                self.trigger_imports = {
                    stmt.value.func.id for stmt in original.body
                    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name)
                    and stmt.value.func.id in ("schedule", "webhook")
                }
                tree = self.split_graphs(tree)
        except SyntaxError as exc:
            raise Diagnostic(
                "SYNTAX_ERROR",
                severity="error",
                source={
                    "file": self.filename,
                    "line": exc.lineno,
                    "column": exc.offset,
                },
                hint=exc.msg,
            ) from exc
        allowed = set(DIALECT)
        for index, stmt in enumerate(tree.body):
            if (
                index == 0
                and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue
            if (
                isinstance(stmt, ast.ImportFrom)
                and stmt.module == "orcheo"
                and stmt.level == 0
                and not self.graph
                and not self.definitions
            ):
                for alias in stmt.names:
                    if alias.name not in allowed:
                        self.fail(
                            "UNSUPPORTED_IMPORT",
                            stmt,
                            name=alias.name,
                            expected=DIALECT,
                            hint=HINTS[PLANNED_IMPORTS[alias.name]]
                            if alias.name in PLANNED_IMPORTS
                            else f"{alias.name} isn't part of the workflow dialect. "
                            + HINTS["module"],
                        )
                    if alias.asname:
                        self.fail(
                            "UNSUPPORTED_IMPORT",
                            stmt,
                            name=alias.name,
                            hint=HINTS["import_alias"],
                        )
                    if alias.name in self.imports:
                        self.fail(
                            "UNSUPPORTED_IMPORT",
                            stmt,
                            name=alias.name,
                            hint=HINTS["import_repeat"],
                        )
                    self.imports.add(alias.name)
            elif isinstance(stmt, ast.Assign):
                self.assignment(stmt)
            elif isinstance(stmt, ast.FunctionDef):
                from .nodes import definition

                if self.graph or stmt.name in self.definitions or stmt.name in self.imports:
                    self.fail("DUPLICATE_DECLARATION", stmt)
                spec = definition(stmt)
                selector = {"custom": stmt.name}
                self.custom[stmt.name] = spec
                self.definitions[stmt.name] = selector
            elif isinstance(stmt, ast.Expr):
                self.builder(stmt)
            else:
                self.fail("UNSUPPORTED_SYNTAX", stmt, hint=self.statement_hint(stmt))
        if not self.root:
            raise Diagnostic(
                "INVALID_ROOT",
                hint="End the workflow with workflow = graph.compile(name=..., output={...}).",
            )
        if not self.nodes:
            raise Diagnostic(
                "INVALID_ROOT", hint="Add at least one step with graph.add_node(...)."
            )
        if len(self.nodes) > MAX_STEPS:
            raise Diagnostic(
                "INVALID_ROOT", hint=f"A workflow has at most {MAX_STEPS} steps."
            )
        required = {"StateGraph", "START", "END"} | self.trigger_imports
        if any("tool" in selector for selector in self.definitions.values()):
            required.add("tool")
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in allowed:
                required.add(node.id)
        if not required <= self.imports:
            raise Diagnostic(
                "MISSING_ORCHEO_IMPORT", expected=sorted(required - self.imports)
            )
        return tree

    def route(self):
        starts = [start for start, _, _ in self.edges if isinstance(start, str)]
        ends = [end for _, end, _ in self.edges]
        if (
            self.branches
            or any(isinstance(start, list) for start, _, _ in self.edges)
            or len(starts) != len(set(starts))
            or len(ends) != len(set(ends))
        ):
            edges = [(start, end) for start, end, _ in self.edges]
            route, self.available_at, self.final_available, self.parallel = graph_rules.analyze(
                self.nodes, edges, self.branches
            )
            self.graph_spec = {
                "edges": [{"from": start, "to": end} for start, end in edges],
                "branches": self.branches,
            }
            return route
        outgoing = {}
        incoming = set()
        for start, end, node in self.edges:
            if (
                start not in self.nodes
                and start != START
                or end not in self.nodes
                and end != END
            ):
                self.fail("UNKNOWN_ENDPOINT", node)
            if start in outgoing or end in incoming:
                self.fail("UNSUPPORTED_GRAPH_SHAPE", node, hint=HINTS["edges"])
            outgoing[start] = end
            incoming.add(end)
        route = []
        current = START
        while current != END:
            if current not in outgoing:
                raise Diagnostic("UNREACHABLE_STEP", step=current)
            current = outgoing[current]
            if current in route:
                raise Diagnostic("CYCLE", step=current)
            if current != END:
                route.append(current)
        if set(route) != set(self.nodes):
            raise Diagnostic(
                "UNREACHABLE_STEP", expected=sorted(set(self.nodes) - set(route))
            )
        return route

    def inferred_schema(self, expr, available, node, path, step):
        if reference(expr):
            root, *parts = expr["$state"]
            if root not in available:
                self.fail("UNAVAILABLE_STATE_VALUE", node, path=path, step=step)
            schema = available[root]
            uncertain = False
            for part in parts:
                kinds = schema_types(schema)
                if kinds and "object" in kinds and type(part) is str:
                    properties = schema.get("properties", {})
                    if (
                        part not in properties
                        and schema.get("additionalProperties") is False
                    ):
                        self.fail("UNKNOWN_STATE_PATH", node, step=step, path=path)
                    # A nullable object may be null when the step runs.
                    uncertain |= len(kinds) > 1
                    uncertain |= part not in required_names(schema)
                    schema = keywords_of(properties.get(part, {}))
                elif kinds and "array" in kinds and type(part) is int:
                    uncertain = True
                    schema = keywords_of(item_schema(schema, part))
                elif not kinds:
                    uncertain = True
                    schema = {}
                else:
                    self.fail("INVALID_STATE_PATH", node, step=step, path=path)
            if uncertain:
                self.runtime_check(node, path, step)
            return schema
        if isinstance(expr, dict):
            return {
                "type": "object",
                "properties": {
                    key: self.inferred_schema(
                        value, available, node, path + "/" + pointer(key), step
                    )
                    for key, value in children(expr)
                },
            }
        if isinstance(expr, list):
            return {
                "type": "array",
                "prefixItems": [
                    self.inferred_schema(
                        value, available, node, path + "/" + str(index), step
                    )
                    for index, value in enumerate(expr)
                ],
            }
        kind = {
            str: "string",
            int: "integer",
            float: "number",
            bool: "boolean",
            type(None): "null",
        }[type(expr)]
        # JSON Schema counts a number with no fraction, such as 3.0, as one.
        if kind == "number" and expr.is_integer():
            kind = "integer"
        return {"type": kind}

    def runtime_check(self, node, path, step):
        """Note a value the compiler can't prove valid; the runtime checks
        it before the step's call."""
        warning = {
            "severity": "warning",
            "code": "RUNTIME_STATE_CHECK",
            "step": step,
            "path": path,
            "source": self.location(node),
        }
        if warning not in self.diagnostics:
            self.diagnostics.append(warning)

    def check_expression(self, expr, inferred, expected, node, path, step, server):
        # A server may write a schema as a boolean, which has no keywords.
        shape = keywords_of(expected)
        # Either side may list several types, as a nullable value does.
        actual = schema_types(inferred)
        accepted = schema_types(shape)
        if actual and accepted:
            if "number" in accepted:
                accepted = accepted | {"integer"}
            # A number read from state may turn out to be whole, as an
            # integer argument needs. The value check settles it.
            whole = "integer" in accepted and "number" in actual and reference(expr)
            if not (actual & accepted or whole):
                self.fail(
                    "INVALID_ARGUMENT_TYPE",
                    node,
                    step=step,
                    path=path,
                    expected=shape["type"],
                )
            if actual - accepted:
                # It may have another type when the step runs.
                self.runtime_check(node, path, step)
        if shape.get("x-literal") and is_dynamic(expr):
            self.fail("LITERAL_ARGUMENT_REQUIRED", node, step=step, path=path)
        if not is_dynamic(expr):
            try:
                error = validation_error(literal_value(expr), expected, server)
            except Diagnostic as exc:
                if exc.data["code"] == "SERVICE_BUSY":
                    raise
                self.fail(exc.data["code"], node, step=step, path=path)
            if error is not None:
                self.fail("INVALID_ARGUMENT_VALUE", node, step=step, path=path)
        elif not reference(expr) and isinstance(expr, dict):
            properties = shape.get("properties", {})
            keys = dict(children(expr))
            if set(required_names(shape)) - keys.keys():
                self.fail("INVALID_ARGUMENT_VALUE", node, step=step, path=path)
            for key, value in keys.items():
                if (
                    key not in properties
                    and shape.get("additionalProperties") is False
                ):
                    self.fail(
                        "INVALID_ARGUMENT_VALUE",
                        node,
                        step=step,
                        path=f"{path}/{pointer(key)}",
                    )
                self.check_expression(
                    value,
                    inferred.get("properties", {}).get(key, {}),
                    properties.get(key, {}),
                    node,
                    f"{path}/{pointer(key)}",
                    step,
                    server,
                )
        elif isinstance(expr, list):
            for index, value in enumerate(expr):
                self.check_expression(
                    value,
                    inferred.get("prefixItems", [])[index],
                    item_schema(shape, index),
                    node,
                    f"{path}/{index}",
                    step,
                    server,
                )

    def compile(self):
        self.parse()
        route = self.route()
        schemas = {}
        steps = {}
        for step in route:
            self.budget[0] += 1
            if self.budget[0] > MAX_STEPS:
                self.fail("UNSUPPORTED_GRAPH_SHAPE", self.nodes[step][2], hint="A workflow has at most 100 expanded steps.")
            available = dict(self.inputs)
            prior = self.available_at.get(step, set()) if self.available_at is not None else set(schemas)
            available.update({name: schemas[name] for name in prior})
            selector, args, node = self.nodes[step]
            if step in self.each:
                if self.depth >= MAX_GRAPH_DEPTH:
                    self.fail("UNSUPPORTED_GRAPH_SHAPE", node, hint="A workflow supports at most five nested collections.")
                config = self.each[step]
                template = self.subgraphs[config["graph"]]
                def resolve_child(name, selected, parent=step):
                    return self.resolve_pin(step_key((parent, name)), selected)

                child = Compiler(self.source, self.filename, self.catalog,
                                 resolve_child if self.resolve_pin else None)
                child.tree = template.tree
                child.subgraphs = template.subgraphs
                child.budget = self.budget
                child.depth = self.depth + 1
                compiled = child.compile()
                self.manifests.update({digest(m): m for m in compiled.manifests})
                over_schema = self.inferred_schema(config["over"], available, node, f"/steps/{step}/over", step)
                if over_schema.get("type") not in (None, "array"):
                    self.fail("INVALID_ARGUMENT_VALUE", node, step=step, path=f"/steps/{step}/over")
                item_schema = over_schema.get("items", {})
                child_inputs = compiled.plan["inputs"]["properties"]
                if set(config["inputs"]) != set(child_inputs):
                    self.fail("MISSING_ARGUMENT", node, step=step, expected=sorted(child_inputs))
                for key, expr in config["inputs"].items():
                    rewritten = bound_item(expr)
                    inferred = self.inferred_schema(rewritten, {**available, "__item": item_schema}, node,
                                                    f"/steps/{step}/inputs/{pointer(key)}", step)
                    self.check_expression(rewritten, inferred, child_inputs[key], node,
                                          f"/steps/{step}/inputs/{pointer(key)}", step, None)
                steps[step] = {"selector": selector, "effect": "read", "args": {},
                               "each": {"plan": compiled.plan, "over": config["over"],
                                        "inputs": config["inputs"], "concurrency": config["concurrency"]}}
                schemas[step] = {"type": "array", "items": child.output_schema}
                continue
            custom = self.custom.get(selector.get("custom"))
            if custom:
                tool = "custom." + custom["name"]
                contract = {"summary": "Sandboxed custom node", "effect": "read",
                            "arguments": custom["arguments"], "result": custom["result"],
                            "decoder": "custom"}
                manifest = {"package": "custom", "version": custom["digest"],
                            "tools": {custom["name"]: contract}}
                pin = {"version": custom["digest"], "manifestDigest": digest(manifest),
                       "connection": "custom", "connectionId": "builtin_micropython",
                       "policyVersion": "1", "contractFingerprint": custom["digest"]}
            else:
                tool = selector["tool"]
                pin = self.resolve_pin(step, selector) if self.resolve_pin else None
            package = tool.partition(".")[0]
            recommended = self.catalog.manifests.get(
                (package, self.catalog.recommended.get(package)), {}
            )
            if custom:
                pass
            elif pin is None and "version" in selector and recommended.get("kind") == "remote":
                manifest = recommended
            elif pin is None:
                manifest, contract = self.catalog.resolve_selector(selector)
            else:
                manifest, contract = self.catalog.resolve(
                    tool, pin["version"] if pin else selector.get("version"),
                    pin.get("manifestDigest") if pin else None,
                )
            if step in self.parallel and contract["effect"] == "write":
                self.fail(
                    "UNSUPPORTED_GRAPH_SHAPE", node, step=step,
                    hint="Place write steps after a join so they run alone.",
                )
            if manifest.get("kind") == "remote" and "version" in selector:
                self.fail(
                    "REMOTE_TOOL_VERSION",
                    node,
                    step=step,
                    tool=tool,
                    hint="A remote tool has no package version. Remove version=; "
                    "the step pins the tool's fingerprint when it is resolved.",
                )
            manifest_hash = digest(manifest)
            self.manifests[manifest_hash] = manifest
            if pin:
                if pin["manifestDigest"] != manifest_hash:
                    raise conflict("PIN_MANIFEST_MISMATCH", step=step)
            else:
                pin = {
                    "version": manifest["version"],
                    "manifestDigest": manifest_hash,
                    "connection": selector.get("connection", manifest["package"]),
                }
            properties = contract["arguments"]["properties"]
            for key in args:
                if key not in properties:
                    close = difflib.get_close_matches(key, properties, n=1)
                    details = {
                        "step": step,
                        "path": f"/steps/{step}/args/{pointer(key)}",
                        "expected": list(properties),
                        "tool": tool,
                        "repairCommands": [
                            ["orcheo", "nodes", "search", tool, "--json"],
                            ["orcheo", "nodes", "show", tool, "--json"],
                        ],
                    }
                    if close:
                        rename = close[0]
                        if not keyword_name(rename):
                            rename += f", written as {unpacked(close[:1])}"
                        details["hint"] = (
                            f"Run the catalog search and inspection in repairCommands to confirm "
                            f"the reviewed arguments. Rename {key} to {rename}."
                        )
                    self.fail("UNKNOWN_ARGUMENT", argument_site(node, key), **details)
            missing = set(required_names(contract["arguments"])) - args.keys()
            if missing:
                details = {"step": step, "expected": sorted(missing)}
                odd = [name for name in sorted(missing) if not keyword_name(name)]
                if odd:
                    details["hint"] = (
                        "Python can't write these as keywords. Pass them as "
                        f"{unpacked(odd)}."
                    )
                self.fail("MISSING_ARGUMENT", node, **details)
            bound = {}
            for key, arg in args.items():
                expr = self.expression(arg)
                path = f"/steps/{step}/args/{pointer(key)}"
                expected = properties[key]
                if keywords_of(expected).get("x-literal"):
                    expr = self.bind_literal_defaults(expr)
                inferred = self.inferred_schema(expr, available, arg, path, step)
                server = server_validator(contract)
                self.check_expression(
                    expr, inferred, expected, arg, path, step, server
                )
                bound[key] = expr
            steps[step] = {
                "tool": tool,
                "selector": selector,
                "pin": pin,
                "effect": contract["effect"],
                "args": bound,
            }
            if custom:
                steps[step]["custom"] = custom
            schemas[step] = contract["result"]
        for branch in self.branches:
            source = branch["from"]
            available = dict(self.inputs)
            available.update({name: schemas[name] for name in self.available_at[source] | {source}})
            self.inferred_schema(
                branch["test"]["left"], available, self.branch_sites[source],
                f"/branches/{source}/test", source,
            )
        recipe, output, node = self.root
        available = dict(self.inputs)
        final = self.final_available if self.final_available is not None else set(schemas)
        available.update({name: schemas[name] for name in final})
        self.output_schema = self.inferred_schema(output, available, node, "/output", None)
        self.source_map["/output"] = self.location(node)
        input_schema = {
            "type": "object",
            "properties": self.inputs,
            "required": sorted(self.inputs),
            "additionalProperties": False,
        }
        plan = {
            "version": IR_VERSION,
            "inputs": input_schema,
            "steps": steps,
            "route": route,
            "output": output,
        }
        if self.graph_spec is not None:
            plan["graph"] = self.graph_spec
        if self.triggers:
            plan["triggers"] = self.triggers
        return Compilation(
            recipe,
            self.source,
            plan,
            list(self.manifests.values()),
            self.diagnostics,
            self.source_map,
        )


def declared_name(source):
    """The recipe name a source compiles to, found without a catalog."""
    compiler = Compiler(source, "workflow.py")
    compiler.parse()
    return compiler.root[0]


def compile_source(source, filename="workflow.py", catalog=None, resolve_pin=None, defaults=None):
    result = Compiler(source, filename, catalog, resolve_pin, defaults).compile()
    if defaults is not None:
        validate_defaults(defaults, result.plan["inputs"])
        if defaults:
            result.plan["defaults"] = defaults
            result.plan["inputs"]["required"] = sorted(set(result.plan["inputs"]["required"]) - defaults.keys())
    for name, trigger in result.plan.get("triggers", {}).items():
        schema = result.plan["inputs"]
        fixed = trigger["inputs"]
        validate_defaults(fixed, schema)
        mapped = set(trigger.get("from_payload", {}))
        if (mapped - schema["properties"].keys()
                or set(schema["required"]) - fixed.keys() - mapped):
            raise Diagnostic("INVALID_INPUT", path=f"/triggers/{name}/inputs")
    return result


def check_lock(lock):
    try:
        if lock["version"] != 1 or lock["kind"] not in ("candidate", "published"):
            raise ValueError
        plan = lock["plan"]
        if plan["version"] != IR_VERSION or plan_digest(plan) != lock["planDigest"]:
            raise ValueError
        if "defaults" in plan:
            validate_defaults(plan["defaults"], plan["inputs"])
            if set(plan["inputs"]["required"]) != set(plan["inputs"]["properties"]) - plan["defaults"].keys():
                raise ValueError
        catalog = Catalog(lock["manifests"])
        for _, step in leaf_steps(plan):
            pin = step["pin"]
            manifest, contract = catalog.resolve(step["tool"], pin["version"], pin.get("manifestDigest"))
            if "custom" in step:
                spec = step["custom"]
                from .nodes import provenance
                if (spec["runtime"] != provenance()
                    or digest({k: v for k, v in spec.items() if k != "digest"}) != spec["digest"]
                    or pin["contractFingerprint"] != spec["digest"]
                    or step["selector"] != {"custom": spec["name"]}
                    or step["tool"] != "custom." + spec["name"]
                    or contract["arguments"] != spec["arguments"]
                    or contract["result"] != spec["result"]
                    or pin["connectionId"] != "builtin_micropython"
                    or pin["connection"] != "custom" or pin["policyVersion"] != "1"):
                    raise ValueError
                if digest(manifest) != pin["manifestDigest"] or step["effect"] != "read":
                    raise ValueError
                continue
            if contract.get(
                "upstreamFingerprint", pin.get("contractFingerprint")
            ) != pin.get("contractFingerprint"):
                raise ValueError
            if (
                digest(manifest) != pin["manifestDigest"]
                or step["effect"] != contract["effect"]
                or not pin["connectionId"]
                or not pin["policyVersion"]
            ):
                raise ValueError
            if (
                step["selector"]["tool"] != step["tool"]
                or step["selector"].get("version", pin["version"]) != pin["version"]
                or step["selector"].get("connection", manifest["package"])
                != pin["connection"]
            ):
                raise ValueError
        return catalog
    except (KeyError, TypeError, ValueError, Diagnostic) as exc:
        raise conflict("INVALID_LOCK") from exc


def compile_locked(source, filename, lock, defaults=None):
    catalog = check_lock(lock)
    stored_defaults = lock["plan"].get("defaults")
    if defaults is None:
        defaults = stored_defaults
    if source_digest(source) == lock["sourceDigest"] and canonical(defaults) == canonical(stored_defaults):
        compiler = Compiler(source, filename)
        compiler.parse()
        if compiler.root[0] != lock["recipe"]:
            raise conflict("LOCK_RECIPE_MISMATCH")
        return Compilation(
            lock["recipe"],
            source,
            lock["plan"],
            lock["manifests"],
            lock.get("diagnostics", []),
            lock.get("sourceMap", {}),
        )

    def resolve(step, selector):
        previous = flat_steps(lock["plan"]).get(step)
        if not previous or selector != previous["selector"]:
            raise conflict("PIN_RESOLUTION_REQUIRED", step=step)
        return previous["pin"]

    result = compile_source(source, filename, catalog, resolve, defaults)
    if result.recipe != lock["recipe"]:
        raise conflict("LOCK_RECIPE_MISMATCH")
    return result


def approval(workspace, recipe, revision, plan_hash):
    return {
        "workspace": workspace,
        "recipe": recipe,
        "revision": revision,
        "planDigest": plan_hash,
    }


def preview(compilation, inputs=None, lock=None):
    from .runtime import resolve_value

    plan = compilation.plan
    if inputs is not None:
        inputs = effective_inputs(plan, inputs)
    elif "defaults" in plan:
        # A symbolic preview can still show the known values.
        inputs = plan["defaults"]
    calls = []
    def preview_steps(current, prefix=(), count=1, values=None):
        for name in current["route"]:
            definition = current["steps"][name]
            path = (*prefix, name)
            if "each" in definition:
                config = definition["each"]
                size = MAX_ITEMS
                try:
                    collection = resolve_value(config["over"], values or {}, name, "")
                    if isinstance(collection, list):
                        size = len(collection)
                except Diagnostic:
                    pass
                yield from preview_steps(config["plan"], path, count * size)
            else:
                yield path, definition, count, values

    for path, definition, count, values in preview_steps(plan, values=inputs):
        step = step_key(path)
        args = {}
        for key, expr in definition["args"].items():
            try:
                args[key] = resolve_value(expr, values or {}, step, "")
            except Diagnostic:
                args[key] = expr
        calls.append(
            {
                "step": step,
                **definition,
                "args": args,
                "bindingResolved": bool(definition["pin"].get("connectionId")),
                **({"path": list(path), "possibleInvocations": count} if len(path) > 1 else {}),
            }
        )
    # An input named by many arguments is written out in full for each.
    if exceeds(calls, PREVIEW_BYTES):
        raise Diagnostic("PAYLOAD_LIMIT", path="/inputs")
    data = {
        "recipe": compilation.recipe,
        "planDigest": compilation.digest,
        "plan": plan,
        "calls": calls,
        "writeSet": write_set(plan),
        "sourceMap": compilation.source_map,
    }
    if "defaults" in plan:
        # Preserve numeric spelling when a browser edits the values.
        data["defaultTexts"] = {name: canonical(value).decode() for name, value in plan["defaults"].items()}
    if (
        lock
        and lock["kind"] == "published"
        and source_digest(compilation.source) == lock["sourceDigest"]
        and compilation.digest == lock["planDigest"]
        and compilation.recipe == lock["recipe"]
    ):
        data["approval"] = approval(
            lock["workspace"], lock["recipe"], lock["revision"], compilation.digest
        )
    return data
