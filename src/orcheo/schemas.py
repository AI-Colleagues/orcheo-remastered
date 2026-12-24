"""JSON Schema checks that never fetch, and that stop in time.

A tool's schema comes from its server, and a recipe's input schema from whoever
wrote the recipe. jsonschema would retrieve whatever one of its references
names, over the network or from a file. Here only a reference into the schema
itself resolves. Either author can also write a small schema that takes hours
or gigabytes to check against, so such a check runs in a child process that can
be killed, and only a few run at once.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import math
import signal
import subprocess
import sys
import threading
import time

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
CHECK_BYTES = 256 * 1024 * 1024
# A check whose address space came this close to its limit may have lost a
# failed allocation, so its verdict isn't used.
CHECK_MARGIN = CHECK_BYTES // 8
# How many such processes run at once. Two fit in the API unit's memory limit.
SLOTS = threading.BoundedSemaphore(2)
# Checks of a recipe or values that a caller is only trying out hold at most one
# of the two, so they leave the other for runs, deliveries and publications.
CALLER_SLOT = threading.BoundedSemaphore(1)
# What all the checks for one such request may take, and how long one of them
# waits for another request's to end.
CALLER_SECONDS = 30
CALLER_WAIT = 1
# Recent verdicts, so that a check made before the workspace lock is taken isn't
# made again under it. One that didn't finish may only have met a busy host.
VERDICTS = OrderedDict()
VERDICT_LIMIT = 256
UNFINISHED_SECONDS = 60
guard = threading.Lock()
# The seconds left to the request whose caller is trying something out.
allowance = ContextVar("allowance", default=None)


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


@contextmanager
def caller_checks():
    """Bound together the checks made for a recipe or values that a caller is
    only trying out. See CALLER_SLOT and CALLER_SECONDS."""
    token = allowance.set([CALLER_SECONDS])
    try:
        yield
    finally:
        allowance.reset(token)


@contextmanager
def slot(trying, seconds):
    """Hold a place to run a check process, waiting at most `seconds` for it."""
    deadline = time.monotonic() + (min(seconds, CALLER_WAIT) if trying else seconds)
    held = []
    try:
        for semaphore in (CALLER_SLOT, SLOTS) if trying else (SLOTS,):
            if not semaphore.acquire(timeout=max(0, deadline - time.monotonic())):
                raise Diagnostic("SERVICE_BUSY", exit_code=1)
            held.append(semaphore)
        yield
    finally:
        for semaphore in held:
            semaphore.release()


def recall(key):
    """A remembered verdict: the path in a tuple, `()` for a check that didn't
    finish, or None when there is none."""
    with guard:
        verdict, expires = VERDICTS.get(key, (None, 0))
        return verdict if time.monotonic() < expires else None


def remember(key, verdict):
    with guard:
        expires = time.monotonic() + UNFINISHED_SECONDS if verdict == () else math.inf
        VERDICTS[key] = (verdict, expires)
        VERDICTS.move_to_end(key)
        while len(VERDICTS) > VERDICT_LIMIT:
            VERDICTS.popitem(last=False)


def check_in_process(request, seconds):
    """Run one check in a child process. Returns its verdict, as `recall` does."""
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-m", "orcheo.schemas", str(seconds)],
            input=request.encode(),
            capture_output=True,
            timeout=seconds,
            env={},
            check=True,
        )
        return (json.loads(done.stdout)["path"],)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return ()


def bounded_error(value, schema, validator=Draft202012Validator, seconds=None):
    """`first_error` for a schema a server or a recipe wrote. Neither a regular
    expression nor a chain of references can be interrupted here, so a check
    that could take long runs in a child process. One that doesn't finish there
    raises `SCHEMA_CHECK_LIMIT`, and `SERVICE_BUSY` means too many are running
    to start another."""
    encoded_schema, encoded_value = json.dumps(schema), json.dumps(value)
    if len(encoded_schema) * len(encoded_value) <= INLINE_PRODUCT and not any(
        key in COSTLY for key, _ in keywords(schema)
    ):
        return first_error(value, schema, validator)
    dialect = validator.META_SCHEMA["$schema"]
    key = (
        dialect,
        hashlib.sha256(encoded_schema.encode()).digest(),
        hashlib.sha256(encoded_value.encode()).digest(),
    )
    verdict = recall(key)
    if verdict is None:
        seconds = CHECK_SECONDS if seconds is None else seconds
        left = allowance.get()
        if left is not None:
            seconds = min(seconds, left[0])
        if seconds <= 0:
            raise Diagnostic("SCHEMA_CHECK_LIMIT")
        request = json.dumps({"value": value, "schema": schema, "dialect": dialect})
        with slot(left is not None, seconds):
            started = time.monotonic()
            verdict = check_in_process(request, seconds)
            if left is not None:
                left[0] -= time.monotonic() - started
        # With less than the full time, not finishing says nothing for others.
        if verdict or seconds >= CHECK_SECONDS:
            remember(key, verdict)
    if not verdict:
        raise Diagnostic("SCHEMA_CHECK_LIMIT")
    path = verdict[0]
    return None if path is None else list(path)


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


def ran_short():
    """Whether this process's address space came near its limit. A failed
    allocation doesn't always surface as an error: a check that ran out of
    memory has answered that a value fits when it doesn't."""
    if sys.platform != "linux":
        return False  # Only Linux enforces the limit.
    import resource

    limit = resource.getrlimit(resource.RLIMIT_AS)[0]
    if limit == resource.RLIM_INFINITY:
        return False
    # Anything that goes wrong here raises, which also refuses the verdict.
    with open("/proc/self/status", "rb") as status:
        fields = dict(line.split(b":", 1) for line in status)
    return int(fields[b"VmPeak"].split()[0]) * 1024 > limit - CHECK_MARGIN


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
    if ran_short():
        sys.exit("The check ran short of memory")
    sys.stdout.write(json.dumps({"path": error}))


if __name__ == "__main__":
    check_in_child(float(sys.argv[1]))
