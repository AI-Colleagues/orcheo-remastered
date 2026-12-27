"""Safe summaries for synthetic fixture failures in acceptance tests."""

from orcheo.compiler import MAX_ITEMS, graph_path, invocation_key, invocation_path
from orcheo.core import Diagnostic

# Only fixed diagnostic codes are printable. Never include paths, fixture names,
# arguments, outputs, or arbitrary diagnostic fields in an assertion message.
SAFE_CODES = frozenset({
    "FIXTURE_ASSERTION", "FIXTURE_CALLS_MISMATCH", "FIXTURE_UNUSED_STEPS",
    "FIXTURE_FAILURE_MISMATCH", "FIXTURE_OUTPUT_MISMATCH", "INVALID_FIXTURE",
    "INVALID_ARGUMENT_VALUE", "INVALID_INPUT", "INVALID_NODE_RESULT",
    "NODE_LIMIT", "NODE_FAILED", "NODE_INVALID_RESULT", "NODE_RUNTIME_MISMATCH",
    "INVALID_CUSTOM_NODE", "MISSING_STATE_VALUE", "ITEM_LIMIT", "PAYLOAD_LIMIT",
    "SCHEMA_CHECK_LIMIT", "SERVICE_BUSY", "UNSUPPORTED_IR", "RUN_CANCELLED",
})


def graph_steps(plan, prefix=()):
    """Yield both iteration containers and leaves at their graph paths."""
    for name in plan.get("route", plan["steps"]):
        path = (*prefix, name)
        yield path
        step = plan["steps"][name]
        if "each" in step:
            yield from graph_steps(step["each"]["plan"], path)


def fixture_summary(results, plan):
    """Return codes and plan known step identifiers for failed fixtures only."""
    steps = set(graph_steps(plan))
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
                step = diagnostic.get("step")
                if isinstance(step, str):
                    try:
                        path = invocation_path(step)
                        if (isinstance(path, list) and len(path) % 2 == 1
                                and all(type(part) is str if i % 2 == 0 else
                                        type(part) is int and 0 <= part < MAX_ITEMS
                                        for i, part in enumerate(path))
                                and graph_path(path) in steps):
                            message += f" step={invocation_key(path)}"
                    except (ValueError, TypeError):
                        pass
                if message not in messages:
                    messages.append(message)
    return "; ".join(messages) or "no safe diagnostic codes"


def assert_fixtures_pass(results, plan):
    if not all(result.get("ok") for result in results):
        raise AssertionError(f"Synthetic fixtures failed: {fixture_summary(results, plan)}")


def publish_checked(plan, publish, *args, **kwargs):
    """Call publication in a success case, reporting only safe fixture details."""
    try:
        return publish(*args, **kwargs)
    except Diagnostic as exc:
        if exc.data["code"] != "PUBLICATION_FIXTURES_FAILED":
            raise
        raise AssertionError(
            "Synthetic publication failed (PUBLICATION_FIXTURES_FAILED): "
            f"{fixture_summary(exc.data.get('fixtures', []), plan)}"
        ) from None
