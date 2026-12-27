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


def test_summary_identifies_iteration_limit_without_exposing_untrusted_steps():
    compiled = compile_source('''from orcheo import StateGraph, START, END, each, item, state, node
@node
def identity(x: int) -> int:
    return x
child = StateGraph(inputs={"x": int})
child.add_node("value", identity(x=state.x))
child.add_edge(START, "value")
child.add_edge("value", END)
sub = child.compile(output=state.value)
graph = StateGraph(inputs={"xs": list[int]})
graph.add_node("rows", each(sub, over=state.xs, inputs={"x": item}, concurrency=3))
graph.add_edge(START, "rows")
graph.add_edge("rows", END)
workflow = graph.compile(name="items", output=state.rows)
''')
    fixture = {"inputs": {"xs": list(range(101))}, "steps": {}, "expectCalls": [],
               "expectOutputs": []}
    results = asyncio.run(run_fixtures(compiled.plan, compiled.manifests, {"case": fixture}))
    assert results[0]["workflowDiagnostics"][0]["code"] == "ITEM_LIMIT"
    assert fixture_summary(results, compiled.plan) == "ITEM_LIMIT step=rows; FIXTURE_OUTPUT_MISMATCH"

    diagnostics = [{"code": "ITEM_LIMIT", "step": step} for step in (
        '["rows", 0, "value"]', '["rows", 1, "private"]',
        '["rows", "value"]', '[0, "rows"]', "value", "private", None,
    )]
    assert fixture_summary([{"ok": False, "diagnostics": diagnostics}], compiled.plan) == (
        'ITEM_LIMIT step=["rows",0,"value"]; ITEM_LIMIT'
    )


def test_summary_recognizes_nested_iteration_containers():
    plan = {"steps": {"rows": {"each": {"plan": {"steps": {
        "inner": {"each": {"plan": {"steps": {"value": {}}}}},
    }}}}}}
    results = [{"ok": False, "workflowDiagnostics": [
        {"code": "ITEM_LIMIT", "step": '["rows",2,"inner"]'},
        {"code": "NODE_LIMIT", "step": '["rows",2,"inner",4,"value"]'},
        {"code": "ITEM_LIMIT", "step": "inner"},
    ]}]
    assert fixture_summary(results, plan) == (
        'ITEM_LIMIT step=["rows",2,"inner"]; '
        'NODE_LIMIT step=["rows",2,"inner",4,"value"]; ITEM_LIMIT'
    )
