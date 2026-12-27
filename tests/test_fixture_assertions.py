"""Exercise the safe failure messages used by synthetic acceptance checks."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fixture_assertions import (
    assert_fixtures_pass, capture_custom_failures, fixture_summary, publish_checked,
    run_fixtures, safe_step,
)

from orcheo import nodes
from orcheo.compiler import compile_source
from orcheo.core import Diagnostic
from orcheo.runtime import FixtureExecutor, test_fixtures as raw_fixtures


def test_guest_limit_and_fixture_mismatch_have_distinct_safe_messages(monkeypatch):
    compiled = compile_source('''from orcheo import StateGraph, START, END, node, state
@node
def first(x: int) -> int:
    return x
@node
def second(x: int) -> int:
    return x
graph = StateGraph(inputs={"x": int})
graph.add_node("start_value", first(x=state.x))
graph.add_node("verdict", second(x=state.start_value))
graph.add_edge(START, "start_value")
graph.add_edge("start_value", "verdict")
graph.add_edge("verdict", END)
workflow = graph.compile(name="classify", output=state.verdict)
''')
    fixture = {"inputs": {"x": 1}, "steps": {}, "expectCalls": [], "expectOutputs": 2}

    def run():
        return asyncio.run(run_fixtures(compiled.plan, compiled.manifests, {"case": fixture}))

    with pytest.raises(AssertionError) as mismatch:
        assert_fixtures_pass(run(), compiled.plan)
    assert str(mismatch.value) == "Synthetic fixtures failed: FIXTURE_OUTPUT_MISMATCH"

    failure = Diagnostic("NODE_LIMIT", payload="private guest data")

    def limit(code):
        if "def second" in code:
            raise failure
        return '{"result":1}'

    monkeypatch.setattr(nodes, "guest", limit)
    with pytest.raises(AssertionError) as limit_error:
        assert_fixtures_pass(run(), compiled.plan)
    assert str(limit_error.value) == (
        "Synthetic fixtures failed: NODE_LIMIT step=verdict; FIXTURE_OUTPUT_MISMATCH"
    )

    # The production result and original exception remain unchanged.
    raw = asyncio.run(raw_fixtures(compiled.plan, compiled.manifests, {"case": fixture}))
    assert raw[0]["workflowDiagnostics"] == [failure.data]
    with capture_custom_failures(compiled.plan):
        with pytest.raises(Diagnostic) as raised:
            asyncio.run(FixtureExecutor(fixture).invoke_custom("verdict", {
                "custom": compiled.plan["steps"]["verdict"]["custom"]
            }, {"x": 1}))
    assert raised.value is failure

    def failed_publish():
        results = asyncio.run(raw_fixtures(compiled.plan, compiled.manifests, {"case": fixture}))
        raise Diagnostic("PUBLICATION_FIXTURES_FAILED", fixtures=results, token="private token")

    with pytest.raises(AssertionError) as publication:
        publish_checked(compiled.plan, failed_publish)
    assert str(publication.value) == (
        "Synthetic publication failed (PUBLICATION_FIXTURES_FAILED): "
        "NODE_LIMIT step=verdict; FIXTURE_OUTPUT_MISMATCH"
    )


def test_guest_capture_rejects_unknown_steps_and_codes(monkeypatch):
    plan = {"steps": {"guest": {"custom": {}}, "tool": {}}}
    assert safe_step("guest", plan, custom_only=True) == "guest"
    for step in ("tool", "private", '["guest",0,"private"]', '["guest"]'):
        assert safe_step(step, plan, custom_only=True) is None

    async def fail(*_args):
        raise Diagnostic("PRIVATE_TOKEN", payload="private")

    monkeypatch.setattr(FixtureExecutor, "invoke_custom", fail)
    with capture_custom_failures(plan) as failures:
        with pytest.raises(Diagnostic):
            asyncio.run(FixtureExecutor({}).invoke_custom("guest", {}, {}))
    assert not failures


def test_overlapping_capture_scopes_restore_and_attribute_independently(monkeypatch):
    async def fail(*_args):
        raise Diagnostic("NODE_LIMIT", payload="private")

    monkeypatch.setattr(FixtureExecutor, "invoke_custom", fail)
    original = FixtureExecutor.invoke_custom
    plan = {"steps": dict(guest={"custom": {}})}
    first_entered, second_entered, first_exited = Event(), Event(), Event()

    def invoke():
        with pytest.raises(Diagnostic) as raised:
            asyncio.run(FixtureExecutor({}).invoke_custom("guest", {}, {}))
        return raised.value.data

    def first():
        with capture_custom_failures(plan) as failures:
            first_entered.set()
            assert second_entered.wait(5)
            diagnostic = invoke()
        first_exited.set()
        return failures, diagnostic

    def second():
        assert first_entered.wait(5)
        with capture_custom_failures(plan) as failures:
            second_entered.set()
            assert first_exited.wait(5)
            diagnostic = invoke()
        return failures, diagnostic

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(first), pool.submit(second)
        (first_failures, first_data), (second_failures, second_data) = a.result(), b.result()

    assert FixtureExecutor.invoke_custom is original
    assert first_failures == {id(first_data): ("NODE_LIMIT", "guest")}
    assert second_failures == {id(second_data): ("NODE_LIMIT", "guest")}


def test_overlapping_async_capture_scopes_are_isolated(monkeypatch):
    async def fail(*_args):
        raise Diagnostic("NODE_LIMIT")

    monkeypatch.setattr(FixtureExecutor, "invoke_custom", fail)
    original = FixtureExecutor.invoke_custom
    plan = {"steps": dict(guest={"custom": {}})}

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def capture(first):
            with capture_custom_failures(plan) as failures:
                if first:
                    entered.set()
                    await release.wait()
                else:
                    await entered.wait()
                    release.set()
                with pytest.raises(Diagnostic) as raised:
                    await FixtureExecutor({}).invoke_custom("guest", {}, {})
            return failures, raised.value.data

        return await asyncio.gather(capture(True), capture(False))

    results = asyncio.run(run())
    assert FixtureExecutor.invoke_custom is original
    for failures, diagnostic in results:
        assert failures == {id(diagnostic): ("NODE_LIMIT", "guest")}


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
