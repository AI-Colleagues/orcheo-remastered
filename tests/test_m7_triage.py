import asyncio
import json

import pytest
from fixture_assertions import assert_fixtures_pass

from orcheo.compiler import compile_source, preview, write_limits, write_set
from orcheo.core import Diagnostic
from orcheo.runtime import Executor, execute, test_fixtures as run_fixtures
from project.checks.m7_triage import ROOT, compile_triage

FIXTURES = ROOT / "project/examples/pr-triage-fixtures"


def fixtures():
    return {p.name: json.loads(p.read_text()) for p in FIXTURES.glob("*.json")}


def test_triage_fixtures_and_mutation():
    compiled = compile_triage()
    results = asyncio.run(run_fixtures(compiled.plan, compiled.manifests, fixtures()))
    assert_fixtures_pass(results, compiled.plan)
    assert write_set(compiled.plan) == [{"path": ["rows", "ticket"], "limit": 100}, "notify"]
    source = (ROOT / "project/examples/pr_triage.py").read_text()
    changed = compile_triage(source.replace('status = "ci_failed"', 'status = "pending"'))
    results = asyncio.run(run_fixtures(changed.plan, changed.manifests, fixtures()))
    mixed = next(result for result in results if result["file"] == "mixed.json")
    assert not mixed["ok"]
    assert "FIXTURE_CALLS_MISMATCH" in {d["code"] for d in mixed["diagnostics"]}


def test_no_slack_example_returns_digest_without_notification():
    source = (ROOT / "project/examples/pr_triage_no_slack.py").read_text()
    compiled = compile_triage(source)
    cases = fixtures()
    for fixture in cases.values():
        fixture["inputs"].pop("channel")
        fixture["steps"].pop("notify", None)
        fixture["expectCalls"] = [step for step in fixture["expectCalls"] if step != "notify"]
        rows = fixture["expectOutputs"]
        fixture["expectOutputs"] = {
            "rows": rows,
            "digest": "\n".join(f"#{row['number']} — {row['status']}" for row in rows),
        }
    results = asyncio.run(run_fixtures(compiled.plan, compiled.manifests, cases))
    assert_fixtures_pass(results, compiled.plan)
    assert write_set(compiled.plan) == [{"path": ["rows", "ticket"], "limit": 100}]


def test_scopes_and_write_limits():
    source = (ROOT / "project/examples/pr_triage.py").read_text()
    for changed in (
        source.replace("number=state.pr.number", "number=item"),
        source.replace('"pr": item', '"pr": state.checks'),
        source.replace("output=state.rows", "output=state.checks"),
        source.replace("concurrency=5", "concurrency=0"),
    ):
        with pytest.raises(Diagnostic):
            compile_triage(changed)
    limits = write_limits([{"path": ["rows", "ticket"], "limit": 2}, "notify"])
    assert limits == {("rows", "ticket"): 2, ("notify",): 1}
    for bad in ([{"path": ["rows", "ticket"], "limit": 101}],
                [{"path": ["rows", "ticket"], "limit": 0}],
                ["notify", "notify"]):
        with pytest.raises(Diagnostic):
            write_limits(bad)


def test_preview_shows_conditional_write_path_and_bound():
    compiled = compile_triage()
    result = preview(compiled)
    ticket = next(call for call in result["calls"] if call["step"] == "rows/ticket")
    assert ticket["path"] == ["rows", "ticket"]
    assert ticket["possibleInvocations"] == 100
    assert {"path": ["rows", "ticket"], "limit": 100} in result["writeSet"]


def test_item_and_tool_concurrency_and_order():
    compiled = compile_triage()
    fixture = fixtures()["mixed.json"]

    class Slow(Executor):
        def __init__(self):
            self.active = self.peak = 0
            self.items = {}
            self.peak_items = 0
            self.calls = []

        async def invoke(self, step, definition, contract, args):
            self.calls.append(step)
            self.active += 1
            self.peak = max(self.peak, self.active)
            path = definition["_invocation"]
            item = path[1] if len(path) > 1 else None
            if item is not None:
                self.items[item] = self.items.get(item, 0) + 1
                self.peak_items = max(self.peak_items, len(self.items))
            try:
                await asyncio.sleep(0.01 * (6 - args.get("number", 0)))
                return fixture["steps"][step]["returns"]
            finally:
                self.active -= 1
                if item is not None:
                    self.items[item] -= 1
                    if not self.items[item]:
                        del self.items[item]

    async def run(item_limit, tool_limit):
        plan = json.loads(json.dumps(compiled.plan))
        plan["steps"]["rows"]["each"]["concurrency"] = item_limit
        executor = Slow()
        output = await execute(plan, compiled.manifests, fixture["inputs"], executor,
                               tool_concurrency=tool_limit)
        assert output == fixture["expectOutputs"]
        assert executor.calls.count("notify") == 1
        return executor.peak, executor.peak_items

    peak, items = asyncio.run(run(1, 8))
    assert peak == 2 and items == 1
    peak, items = asyncio.run(run(5, 8))
    assert peak > 2 and items > 1
    peak, items = asyncio.run(run(5, 2))
    assert peak == 2 and items <= 2


def test_item_limit_before_any_child_dispatch():
    source = """from orcheo import StateGraph, START, END, each, item, state, node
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
"""
    compiled = compile_source(source)
    with pytest.raises(Diagnostic) as exc:
        asyncio.run(execute(compiled.plan, compiled.manifests, {"xs": list(range(101))}, Executor()))
    assert exc.value.data["code"] == "ITEM_LIMIT"
