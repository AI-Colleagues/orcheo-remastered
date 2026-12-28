"""Published plan diagrams use synthetic plans and a local console server."""
from console_page import needs_node, run_page

from orcheo.compiler import compile_source
from orcheo.core import canonical

pytestmark = needs_node

PLAN = """
const { planDiagrams } = await import("./console/plan-diagram.js");
const leaf = (tool = "demo.read") => ({ tool, effect: "read" });
const simple = (name = "fetch") => ({
  version: 1, route: [name], steps: { [name]: leaf() }, inputs: { type: "object", properties: {} },
});
const complex = () => ({
  version: 1,
  route: ["checks", "reviews", "verdict", "rows", "ticket"],
  steps: {
    checks: leaf(), reviews: leaf(), verdict: leaf(),
    rows: { effect: "read", each: { over: { $state: ["verdict", "items"] }, concurrency: 3, plan: simple("child") } },
    ticket: { tool: "demo.write", effect: "write" },
  },
  graph: {
    edges: [
      { from: "__start__", to: "checks" }, { from: "__start__", to: "reviews" },
      { from: ["checks", "reviews"], to: "verdict" },
      { from: "rows", to: "ticket" }, { from: "ticket", to: "__end__" },
    ],
    branches: [{ from: "verdict", test: { op: "eq", left: { $state: ["verdict", "status"] }, right: "ok" }, true: "rows", false: "__end__" }],
  },
});
"""


def test_mermaid_preserves_forks_joins_branches_and_iteration(tmp_path):
    result = run_page(tmp_path, PLAN + """
const graph = planDiagrams(complex());
report({ source: graph.source, children: graph.children });
""")
    source = result["source"]
    assert 'start -->|fork| n0' in source
    assert 'start -->|fork| n1' in source
    assert 'n0 --> join0' in source and 'n1 --> join0' in source
    assert 'join0 --> n2' in source and 'Wait for all' in source
    assert 'branch0 -->|true| n3' in source and 'branch0 -->|false| finish' in source
    assert 'max 100 items' in source and '3 concurrent' in source
    assert result["children"][0]["name"] == "rows"
    assert "child" in result["children"][0]["diagram"]["source"]


def test_invalid_and_untrusted_plans(tmp_path):
    result = run_page(tmp_path, PLAN + """
const bad = [
  null, {}, { ...simple(), version: 2 },
  { ...simple(), route: ["<script>"] },
  { ...simple(), graph: { edges: [{ from: "__start__", to: "fetch" }, { from: "fetch", to: "fetch" }], branches: [] } },
  { ...complex(), steps: { ...complex().steps, rows: { each: { concurrency: 0 } } } },
];
const rejected = bad.map((plan) => { try { planDiagrams(plan); return false; } catch { return true; } });
const attack = complex();
attack.graph.branches[0].test.right = '\\n"] --> injected["<script>alert(1)</script>';
report({ rejected, source: planDiagrams(attack).source });
""")
    assert all(result["rejected"])
    assert "<script>" not in result["source"]
    assert '\n"] --> injected' not in result["source"]


def test_compiler_accepted_long_branch_label_is_bounded(tmp_path):
    literal = "x" * 200
    compiled = compile_source(f'''from orcheo import StateGraph, START, END, node, state
@node
def first(x: str) -> str:
    return x
graph = StateGraph(inputs={{"x": str}})
graph.add_node("first", first(x=state.x))
graph.add_edge(START, "first")
graph.add_conditional_edges("first", state.first == "{literal}", {{True: END, False: END}})
workflow = graph.compile(name="long-label", output=state.first)
''')
    result = run_page(tmp_path, PLAN + '''
const graph = planDiagrams(compiledPlan);
report({ source: graph.source });
''', compiledPlan=compiled.plan)
    assert 'branch0' in result["source"]
    assert 'state.first #61;#61;' in result["source"]
    assert literal not in result["source"]
    assert '#8230;' in result["source"]


def test_selected_revision_and_fallback(tmp_path):
    result = run_page(tmp_path, PLAN + """
const page = await import("./console/page-recipe.js");
api.history = async () => [{ revision: "new" }, { revision: "old" }];
api.revisionText = async (_, revision) => ({
  revision, parent: "new", lock: { plan: revision === "new" ? simple("newstep") : simple("oldstep") },
});
let leave = dom.mount(page, { params: { recipe: "notes", revision: "new" } });
await dom.settle();
const first = dom.text();
leave();
leave = dom.mount(page, { params: { recipe: "notes", revision: "old" } });
await dom.settle();
const second = dom.text();
leave();
api.revisionText = async () => ({ revision: "bad", parent: "new", lock: {} });
dom.mount(page, { params: { recipe: "notes", revision: "bad" } });
await dom.settle();
report({ first, second, fallback: dom.text() });
""")
    assert "newstep" in result["first"]
    assert "oldstep" in result["second"] and "newstep" not in result["second"]
    assert "diagram is unavailable" in result["fallback"]
    assert "Source" in result["fallback"]


def test_compiler_preserves_numeric_literals_and_state_paths(tmp_path):
    source = '''from orcheo import StateGraph, START, END, node, state, each, item
@node
def identity(x: str) -> str:
    return x
child = StateGraph(inputs={"x": str})
child.add_node("value", identity(x=state.x))
child.add_edge(START, "value")
child.add_edge("value", END)
sub = child.compile(output=state.value)
graph = StateGraph(inputs={"data": dict, "x": float})
graph.add_node("first", identity(x="hello"))
graph.add_node("rows", each(sub, over=state.data["a.b"], inputs={"x": item}, concurrency=2))
graph.add_edge(START, "first")
graph.add_conditional_edges("first", state.data["a.b"][0] == LITERAL, {True: "rows", False: END})
graph.add_edge("rows", END)
workflow = graph.compile(name="literal-paths", output=state.first)
'''
    literals = ["1.0", "9007199254740993", '{"values": [1.0, 9007199254740993, "1.0"]}']
    for literal in literals:
        compiled = compile_source(source.replace("LITERAL", literal))
        lock_text = canonical({"plan": compiled.plan}).decode()
        result = run_page(tmp_path, PLAN + '''
const { exactPlan } = await import("./console/plan-diagram.js");
const graph = planDiagrams(compiledPlan, exactPlan(lockText));
report({ source: graph.source });
''', compiledPlan=compiled.plan, lockText=lock_text)
        diagram = result["source"]
        assert 'state.data#91;#34;a.b#34;#93;#91;0#93;' in diagram
        assert 'each over state.data#91;#34;a.b#34;#93;' in diagram
        if literal == "1.0":
            assert '#61;#61; 1.0' in diagram
        elif literal == "9007199254740993":
            assert '#61;#61; 9007199254740993' in diagram
        else:
            assert '1.0#44;9007199254740993#44;' in diagram

    key = 'a"b' + chr(92) + 'c'
    escaped = source.replace('["a.b"]', f"[{key!r}]")
    compiled = compile_source(escaped.replace("LITERAL", "1.0"))
    result = run_page(tmp_path, PLAN + """
report({ source: planDiagrams(compiledPlan).source });
""", compiledPlan=compiled.plan)
    assert 'state.data#91;#34;a#92;#34;b#92;#92;c#34;#93;#91;0#93;' in result["source"]
    assert "number unavailable" in result["source"]

    indexed = source.replace("[0] == LITERAL", "[9007199254740993] == 1.0")
    compiled = compile_source(indexed)
    result = run_page(tmp_path, PLAN + '''
const { exactPlan } = await import("./console/plan-diagram.js");
report({ source: planDiagrams(compiledPlan, exactPlan(lockText)).source });
''', compiledPlan=compiled.plan, lockText=canonical({"plan": compiled.plan}).decode())
    assert '#91;9007199254740993#93;' in result["source"]
