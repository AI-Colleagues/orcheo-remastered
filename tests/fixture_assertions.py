"""Safe summaries for synthetic fixture failures in acceptance tests."""

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from unittest.mock import patch

from orcheo.compiler import MAX_ITEMS, graph_path, invocation_key, invocation_path
from orcheo.core import Diagnostic
from orcheo.runtime import FixtureExecutor, test_fixture, test_fixtures

# Only fixed diagnostic codes are printable. Never include paths, fixture names,
# arguments, outputs, or arbitrary diagnostic fields in an assertion message.
SAFE_CODES = frozenset({
    "FIXTURE_ASSERTION", "FIXTURE_CALLS_MISMATCH", "FIXTURE_UNUSED_STEPS",
    "FIXTURE_FAILURE_MISMATCH", "FIXTURE_OUTPUT_MISMATCH", "INVALID_FIXTURE",
    "INVALID_ARGUMENT_VALUE", "INVALID_INPUT", "INVALID_NODE_RESULT",
    "NODE_LIMIT", "NODE_OUTPUT_LIMIT", "NODE_FAILED", "NODE_INVALID_RESULT", "NODE_RUNTIME_MISMATCH",
    "INVALID_CUSTOM_NODE", "MISSING_STATE_VALUE", "ITEM_LIMIT", "PAYLOAD_LIMIT",
    "SCHEMA_CHECK_LIMIT", "SERVICE_BUSY", "UNSUPPORTED_IR", "RUN_CANCELLED",
})

GUEST_CODES = frozenset({
    "NODE_LIMIT", "NODE_OUTPUT_LIMIT", "NODE_FAILED", "NODE_INVALID_RESULT", "NODE_RUNTIME_MISMATCH",
    "INVALID_CUSTOM_NODE",
})

_capture = ContextVar("fixture_custom_failure_capture", default=None)
_hook_lock = Lock()
_hook_users = 0
_hook_patch = None


def graph_steps(plan, prefix=()):
    """Yield both iteration containers and leaves at their graph paths."""
    for name in plan.get("route", plan["steps"]):
        path = (*prefix, name)
        yield path
        step = plan["steps"][name]
        if "each" in step:
            yield from graph_steps(step["each"]["plan"], path)


def safe_step(step, plan, *, custom_only=False):
    """Return a canonical key only for a step in this plan."""
    if not isinstance(step, str):
        return None
    try:
        path = invocation_path(step)
        if (not isinstance(path, list) or not path or len(path) % 2 != 1
                or not all(type(part) is str if i % 2 == 0 else
                           type(part) is int and 0 <= part < MAX_ITEMS
                           for i, part in enumerate(path))
                or graph_path(path) not in set(graph_steps(plan))):
            return None
        if custom_only:
            if invocation_key(path) != step:
                return None
            current = plan
            names = graph_path(path)
            for name in names[:-1]:
                current = current["steps"][name]["each"]["plan"]
            if "custom" not in current["steps"][names[-1]]:
                return None
        return invocation_key(path)
    except (ValueError, TypeError, KeyError):
        return None


@contextmanager
def capture_custom_failures(plan):
    """Observe fixture guest failures without changing the exception or its data.

    Keep only the diagnostic identity, code and validated invocation key. The
    identity links the failure actually returned by the graph to its invocation,
    including when several iteration items run concurrently.
    """
    global _hook_users, _hook_patch
    failures = {}
    scope = {"plan": plan, "failures": failures, "active": True}
    # Install one shared hook. Context variables keep independent threads and
    # tasks from observing each other's failures; the last scope restores it.
    with _hook_lock:
        if not _hook_users:
            original = FixtureExecutor.invoke_custom

            async def invoke(executor, step, definition, args):
                current = _capture.get()
                try:
                    return await original(executor, step, definition, args)
                except Diagnostic as exc:
                    code = exc.data.get("code")
                    if (current and current["active"] and isinstance(code, str)
                            and code in GUEST_CODES):
                        known = safe_step(step, current["plan"], custom_only=True)
                        if known is not None:
                            current["failures"][id(exc.data)] = (code, known)
                    raise

            _hook_patch = patch.object(FixtureExecutor, "invoke_custom", invoke)
            _hook_patch.start()
        _hook_users += 1
    token = _capture.set(scope)
    try:
        yield failures
    finally:
        scope["active"] = False
        _capture.reset(token)
        with _hook_lock:
            _hook_users -= 1
            if not _hook_users:
                _hook_patch.stop()
                _hook_patch = None


def with_custom_steps(results, failures):
    """Add test-only attribution to copies of matching workflow diagnostics."""
    def attribute(diagnostic):
        match = failures.get(id(diagnostic))
        if match and diagnostic.get("code") == match[0] and "step" not in diagnostic:
            return {**diagnostic, "step": match[1]}
        return diagnostic

    return [{**result, "workflowDiagnostics": [attribute(d) for d in result.get(
        "workflowDiagnostics", [])]} for result in results]


async def run_fixtures(plan, manifests, fixtures):
    with capture_custom_failures(plan) as failures:
        results = await test_fixtures(plan, manifests, fixtures)
        return with_custom_steps(results, failures)


async def run_fixture(plan, manifests, fixture):
    with capture_custom_failures(plan) as failures:
        result = await test_fixture(plan, manifests, fixture)
        return with_custom_steps([result], failures)[0]


def fixture_summary(results, plan):
    """Return codes and plan known step identifiers for failed fixtures only."""
    messages = []
    for result in results:
        if result.get("ok"):
            continue
        for field in ("workflowDiagnostics", "diagnostics"):
            for diagnostic in result.get(field, []):
                code = diagnostic.get("code")
                if not isinstance(code, str) or code not in SAFE_CODES:
                    continue
                message = code
                step = safe_step(diagnostic.get("step"), plan)
                if step is not None:
                    message += f" step={step}"
                if message not in messages:
                    messages.append(message)
    return "; ".join(messages) or "no safe diagnostic codes"


def assert_fixtures_pass(results, plan):
    if not all(result.get("ok") for result in results):
        raise AssertionError(f"Synthetic fixtures failed: {fixture_summary(results, plan)}")


def publish_checked(plan, publish, *args, **kwargs):
    """Call publication in a success case, reporting only safe fixture details."""
    with capture_custom_failures(plan) as failures:
        try:
            return publish(*args, **kwargs)
        except Diagnostic as exc:
            if exc.data["code"] != "PUBLICATION_FIXTURES_FAILED":
                raise
            results = with_custom_steps(exc.data.get("fixtures", []), failures)
            raise AssertionError(
                "Synthetic publication failed (PUBLICATION_FIXTURES_FAILED): "
                f"{fixture_summary(results, plan)}"
            ) from None
