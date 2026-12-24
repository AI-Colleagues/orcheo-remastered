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


def first_error(value, schema, validator=Draft202012Validator):
    """The path to the first way `value` breaks `schema`, or None when it
    fits. A reference that can't be resolved here makes nothing fit."""
    try:
        error = next(validator(schema, registry=Registry()).iter_errors(value), None)
    except Unresolvable:
        return []
    return None if error is None else list(error.absolute_path)


def refers_outside(schema):
    """Whether a reference anywhere in `schema` leaves the schema."""
    pending = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            for key in REFERENCES:
                if isinstance(node.get(key), str) and not node[key].startswith("#"):
                    return True
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return False
