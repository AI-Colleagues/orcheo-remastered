"""JSON Schema checks that never fetch.

A tool's schema comes from its server, and jsonschema would retrieve whatever
one of its references names, over the network or from a file. Here only a
reference into the schema itself resolves.
"""

from __future__ import annotations

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import Unresolvable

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


def first_error(value, schema, validator=Draft202012Validator):
    """The path to the first way `value` breaks `schema`, or None when it
    fits. A reference that can't be resolved here makes nothing fit."""
    try:
        error = next(validator(schema, registry=Registry()).iter_errors(value), None)
    except Unresolvable:
        return []
    return None if error is None else list(error.absolute_path)


def refers_outside(schema):
    """Whether a reference in `schema`, or in a schema inside it, leaves it.
    A `$ref` that is only part of a value, such as an example, isn't one."""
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
            if key in REFERENCES and isinstance(value, str):
                if not value.startswith("#"):
                    return True
            elif key not in INSTANCE_KEYWORDS:
                pending.append((value, key in NAME_MAPS))
    return False
