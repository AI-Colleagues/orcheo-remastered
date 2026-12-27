"""Exercise the safe failure messages used by synthetic acceptance checks."""

import asyncio

import pytest
from fixture_assertions import assert_fixtures_pass, fixture_summary, publish_checked

from orcheo import nodes
from orcheo.compiler import compile_source
from orcheo.core import Diagnostic
from orcheo.runtime import test_fixtures as run_fixtures


def test_guest_limit_and_fixture_mismatch_have_distinct_safe_messages(monkeypatch):
    compiled = compile_source('''from orcheo import StateGraph, START, END, node, state
@node
def classify(x: int) -> str:
    return "ready"
graph = StateGraph(inputs={"x": int})
graph.add_node("verdict", classify(x=state.x))
graph.add_edge(START, "verdict")
graph.add_edge("verdict", END)
workflow = graph.compile(name="classify", output=state.verdict)
''')
    fixture = {"inputs": {"x": 1}, "steps": {}, "expectCalls": [], "expectOutputs": "wrong"}

    def run():
        return asyncio.run(run_fixtures(compiled.plan, compiled.manifests, {"case": fixture}))

    with pytest.raises(AssertionError) as mismatch:
        assert_fixtures_pass(run(), compiled.plan)
    assert str(mismatch.value) == "Synthetic fixtures failed: FIXTURE_OUTPUT_MISMATCH"

    def limit(_code):
        raise Diagnostic("NODE_LIMIT", payload="private guest data")

    monkeypatch.setattr(nodes, "guest", limit)
    with pytest.raises(AssertionError) as limit_error:
        assert_fixtures_pass(run(), compiled.plan)
    assert str(limit_error.value) == (
        "Synthetic fixtures failed: NODE_LIMIT; FIXTURE_OUTPUT_MISMATCH"
    )

    def failed_publish():
        raise Diagnostic("PUBLICATION_FIXTURES_FAILED", fixtures=run(), token="private token")

    with pytest.raises(AssertionError) as publication:
        publish_checked(compiled.plan, failed_publish)
    assert str(publication.value) == (
        "Synthetic publication failed (PUBLICATION_FIXTURES_FAILED): "
        "NODE_LIMIT; FIXTURE_OUTPUT_MISMATCH"
    )


def test_summary_only_prints_known_codes_and_plan_steps():
    plan = {"steps": {"fetch": {}}, "route": ["fetch"]}
    results = [{"ok": False, "file": "private.json", "outputs": "private output",
                "workflowDiagnostics": [{"code": "NODE_LIMIT", "step": "fetch",
                                         "path": "private path", "payload": "private"}],
                "diagnostics": [{"code": "FIXTURE_ASSERTION", "step": "private"},
                                {"code": "PRIVATE_TOKEN", "step": "fetch"}]}]
    assert fixture_summary(results, plan) == "NODE_LIMIT step=fetch; FIXTURE_ASSERTION"
