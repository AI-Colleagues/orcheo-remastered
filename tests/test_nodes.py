import ast
import asyncio
from pathlib import Path

import pytest

from orcheo.compiler import compile_source
from orcheo.core import Diagnostic
from orcheo.nodes import definition, guest, invoke
from orcheo.runtime import test_fixture as run_fixture


def spec(source):
    return definition(ast.parse(source).body[0])


@pytest.mark.parametrize("body", [
    "return external", "import os\n    return 1", "return x.__class__",
    "return open('x')", "return [v for v in x if missing]",
    "return (lambda: 1)()", "return x ** 100",
])
def test_rejects_unsupported_nodes_without_running(body):
    with pytest.raises(Diagnostic) as exc:
        spec("@node\ndef f(x: int) -> int:\n    " + body)
    assert exc.value.data["code"] == "INVALID_CUSTOM_NODE"


def test_isolated_guest_limits_and_no_shared_state():
    assert guest("marker = 1\nprint(marker)") == "1\n"
    assert guest("print('marker' in globals())") == "False\n"
    for code in ("while True: pass", "print('x' * 100000)"):
        with pytest.raises(Diagnostic) as exc:
            guest(code)
        assert exc.value.data["code"] == "NODE_LIMIT"
    with pytest.raises(Diagnostic) as exc:
        guest("raise Exception('private guest output')")
    assert "private" not in str(exc.value.data)


def test_custom_nodes_run_in_fixtures_and_cannot_be_stubbed():
    source = """from orcheo import StateGraph, START, END, node, state
@node
def classify(x: int) -> str:
    if x < 0:
        return "failed"
    return "ready"
graph = StateGraph(inputs={"x": int})
graph.add_node("verdict", classify(x=state.x))
graph.add_edge(START, "verdict")
graph.add_edge("verdict", END)
workflow = graph.compile(name="classify", output=state.verdict)
"""
    compiled = compile_source(source)
    fixture = {"inputs": {"x": -1}, "steps": {}, "expectCalls": [], "expectOutputs": "failed"}
    def run(compilation, data):
        return asyncio.run(run_fixture(compilation.plan, compilation.manifests, data))

    assert run(compiled, fixture)["ok"]
    stub = {**fixture, "steps": {"verdict": {"returns": "failed"}}}
    assert not run(compiled, stub)["ok"]
    changed = compile_source(source.replace('"failed"', '"pending"'))
    assert not run(changed, fixture)["ok"]
    bad = compile_source(source.replace('return "failed"', "return 1"))
    result = run(bad, fixture)
    assert result["workflowDiagnostics"][0]["code"] == "INVALID_NODE_RESULT"


def test_trusted_example_nodes():
    source = (Path(__file__).parents[1] / "project/examples/pr_triage.py").read_text()
    functions = {fn.name: definition(fn) for fn in ast.parse(source).body
                 if isinstance(fn, ast.FunctionDef)}
    assert invoke(functions["classify"], {
        "number": 4, "checks": {"failed": True}, "reviews": {}
    }) == {"number": 4, "status": "ci_failed"}
    assert invoke(functions["render"], {"rows": [{"number": 4, "status": "ready"}]}) == "#4 — ready"
