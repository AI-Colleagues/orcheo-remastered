"""JSON Schema checks that never fetch, and that stop in time.

A tool's schema comes from its server, and jsonschema would retrieve whatever
one of its references names, over the network or from a file. Here only a
reference into the schema itself resolves. A server can also write a small
schema that takes hours to check against, so such a check runs in a child
process that can be killed.
"""

from __future__ import annotations

import json
import math
import signal
import subprocess
import sys

from jsonschema import Draft202012Validator
from jsonschema.validators import validator_for
from referencing import Registry
from referencing.exceptions import Unresolvable

from .core import Diagnostic

REFERENCES = ("$ref", "$dynamicRef", "$recursiveRef")
# Keywords whose values are instances, not schemas.
INSTANCE_KEYWORDS = ("const", "default", "enum", "examples")
# Keywords whose values map names to schemas, so that a key there is a name,
# whatever it spells.
NAME_MAPS = (
    "$defs",
    "definitions",
    "dependencies",
    "dependentSchemas",
    "patternProperties",
    "properties",
)
# Keywords that let a small schema ask for unbounded work: following
# references, or revisiting what other subschemas evaluated, can take time
# exponential in the schema's size, so can matching a pattern, and
# `uniqueItems` can compare every pair.
COSTLY = REFERENCES + (
    "pattern",
    "patternProperties",
    "unevaluatedItems",
    "unevaluatedProperties",
    "uniqueItems",
)
# Without those, work grows with the schema's size times the value's. Up to
# this product of their bytes, a check is quick enough to run in this process.
INLINE_PRODUCT = 10**8
# What a check in a child process may take.
CHECK_SECONDS = 5
CHECK_BYTES = 512 * 1024 * 1024


def schema_validator(schema):
    """The validator for the dialect `schema` declares."""
    return validator_for(schema, default=Draft202012Validator)


def first_error(value, schema, validator=Draft202012Validator):
    """The path to the first way `value` breaks `schema`, or None when it
    fits. A reference that can't be resolved here makes nothing fit."""
    try:
        error = next(validator(schema, registry=Registry()).iter_errors(value), None)
    except Unresolvable:
        return []
    return None if error is None else list(error.absolute_path)


def bounded_error(value, schema, validator=Draft202012Validator, seconds=None):
    """`first_error` for a schema a server wrote. Neither a regular expression
    nor a chain of references can be interrupted here, so a check that could
    take long runs in a child process, and one that doesn't finish there
    raises `SCHEMA_CHECK_LIMIT`."""
    sizes = len(json.dumps(schema)) * len(json.dumps(value))
    if sizes <= INLINE_PRODUCT and not any(
        key in COSTLY for key, _ in keywords(schema)
    ):
        return first_error(value, schema, validator)
    seconds = CHECK_SECONDS if seconds is None else seconds
    request = {
        "value": value,
        "schema": schema,
        "dialect": validator.META_SCHEMA["$schema"],
    }
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-m", "orcheo.schemas", str(seconds)],
            input=json.dumps(request).encode(),
            capture_output=True,
            timeout=seconds,
            env={},
            check=True,
        )
        return json.loads(done.stdout)["path"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        raise Diagnostic("SCHEMA_CHECK_LIMIT") from None


def keywords(schema):
    """Every keyword in `schema` and the schemas inside it, with its value. A
    key that is only a name, such as a property's, or part of a value, such as
    an example, isn't one."""
    pending = [(schema, False)]
    while pending:
        node, names = pending.pop()
        if isinstance(node, list):
            pending.extend((item, False) for item in node)
        if not isinstance(node, dict):
            continue
        if names:
            pending.extend((value, False) for value in node.values())
            continue
        for key, value in node.items():
            yield key, value
            if key not in INSTANCE_KEYWORDS:
                pending.append((value, key in NAME_MAPS))


def refers_outside(schema):
    """Whether a reference in `schema`, or in a schema inside it, leaves it.
    A `$ref` that is only part of a value, such as an example, isn't one."""
    return any(
        key in REFERENCES and isinstance(value, str) and not value.startswith("#")
        for key, value in keywords(schema)
    )


def check_in_child(seconds):
    """Run the check `bounded_error` wrote to stdin, within its limits."""
    # Ends this process if its parent can't: left at its default, SIGALRM
    # stops even a running regular expression.
    signal.alarm(math.ceil(seconds) + 1)
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (CHECK_BYTES, CHECK_BYTES))
    except (ImportError, OSError, ValueError):
        pass  # macOS refuses an address space limit.
    request = json.load(sys.stdin.buffer)
    validator = validator_for(
        {"$schema": request["dialect"]}, default=Draft202012Validator
    )
    error = first_error(request["value"], request["schema"], validator)
    sys.stdout.write(json.dumps({"path": error}))


if __name__ == "__main__":
    check_in_child(float(sys.argv[1]))
