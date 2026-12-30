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


def test_compact_labels_keep_complete_step_details(tmp_path):
    result = run_page(tmp_path, PLAN + """
const name = "very_long_" + "x".repeat(50);
const tool = "github_oauth.get_latest_release";
const diagram = planDiagrams({ version: 1, route: [name], steps: { [name]: leaf(tool) } });
const { diagramView } = await import("./console/diagram-view.js");
report({ source: diagram.source, details: diagram.details, text: diagramView({
  version: 1, route: [name], steps: { [name]: leaf(tool) },
}).element.textContent });
""")
    assert ' - read"]' in result["source"]
    assert "class n0 readStep" in result["source"]
    assert "flowchart TD" in result["source"]
    name = "very_long_" + "x" * 50
    assert f'["{name}' not in result["source"]
    assert result["details"] == [{"name": name, "description": "github_oauth.get_latest_release · read"}]
    assert name in result["text"] and "github_oauth.get_latest_release" in result["text"]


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
    assert '#8230;#34;' in result["source"]


def test_compiler_long_paths_keep_comparison_and_iteration_bounds(tmp_path):
    key = "x" * 200
    compiled = compile_source(f'''from orcheo import StateGraph, START, END, node, state, each, item
@node
def identity(x: str) -> str:
    return x
child = StateGraph(inputs={{"x": str}})
child.add_node("value", identity(x=state.x))
child.add_edge(START, "value")
child.add_edge("value", END)
sub = child.compile(output=state.value)
graph = StateGraph(inputs={{"data": dict}})
graph.add_node("first", identity(x="hello"))
graph.add_node("rows", each(sub, over=state.data["{key}"], inputs={{"x": item}}, concurrency=7))
graph.add_edge(START, "first")
graph.add_conditional_edges("first", state.data["{key}"] == "ok", {{True: "rows", False: END}})
graph.add_edge("rows", END)
workflow = graph.compile(name="long-path", output=state.first)
''')
    result = run_page(tmp_path, PLAN + '''
const graph = planDiagrams(compiledPlan);
report({ source: graph.source, children: graph.children });
''', compiledPlan=compiled.plan)
    source = result["source"]
    assert '#8230;' in source
    assert '#61;#61; #34;ok#34;' in source
    assert 'max 100 items #183; 7 concurrent' in source
    assert key not in source
    assert result["children"][0]["name"] == "rows"


def test_compiler_forks_into_multiple_joins_and_direct_edges(tmp_path):
    base = '''from orcheo import StateGraph, START, END, node, state
@node
def step(x: bool) -> bool:
    return x
graph = StateGraph(inputs={"flag": bool})
'''
    cases = [
        (
            ["a", "b", "c", "xnode", "ynode"],
            '''graph.add_edge(START, "a")
graph.add_edge(START, "b")
graph.add_edge(START, "c")
graph.add_edge(["a", "b"], "xnode")
graph.add_edge(["a", "c"], "ynode")
graph.add_edge("xnode", END)
graph.add_edge("ynode", END)
''',
            ["n0 -->|fork| join0", "n0 -->|fork| join1", "n1 --> join0", "n2 --> join1"],
        ),
        (
            ["a", "b", "xnode", "ynode"],
            '''graph.add_edge(START, "a")
graph.add_edge(START, "b")
graph.add_edge(["a", "b"], "xnode")
graph.add_edge("a", "ynode")
graph.add_edge("xnode", END)
graph.add_edge("ynode", END)
''',
            ["n0 -->|fork| join0", "n0 -->|fork| n3", "n1 --> join0"],
        ),
    ]
    for names, edges, expected in cases:
        nodes = "".join(f'graph.add_node("{name}", step(x=state.flag))\n' for name in names)
        source = base + nodes + edges + 'workflow = graph.compile(name="fork-joins", output=state.flag)\n'
        plan = compile_source(source).plan
        assert plan["route"] == names
        result = run_page(tmp_path, PLAN + '''
report({ source: planDiagrams(compiledPlan).source });
''', compiledPlan=plan)
        for arrow in expected:
            assert arrow in result["source"]


def test_compiler_accepted_dense_graph_uses_complete_text_fallback(tmp_path):
    gates = [f"gate{i}" for i in range(8)]
    sources = [f"source{i}" for i in range(9)]
    targets = [f"target{i}" for i in range(40)]
    lines = [
        "from orcheo import StateGraph, START, END, node, state, each, item",
        "@node",
        "def step(x: bool) -> bool:",
        "    return x",
        'child = StateGraph(inputs={"flag": bool})',
        'child.add_node("value", step(x=state.flag))',
        'child.add_edge(START, "value")',
        'child.add_edge("value", END)',
        'sub = child.compile(output=state.value)',
        'graph = StateGraph(inputs={"flag": bool, "items": list})',
    ]
    for name in gates + sources + targets:
        lines.append(f'graph.add_node("{name}", step(x=state.flag))')
    lines.append('graph.add_edge(START, "gate0")')
    for i, gate in enumerate(gates):
        other = gates[i + 1] if i + 1 < len(gates) else sources[-1]
        lines.append(
            f'graph.add_conditional_edges("{gate}", state.flag == True, '
            f'{{True: "{sources[i]}", False: "{other}"}})'
        )
    for source in sources:
        for target in targets:
            lines.append(f'graph.add_edge("{source}", "{target}")')
    lines.append('graph.add_node("rows", each(sub, over=state.items, inputs={"flag": item}, concurrency=7))')
    for target in targets:
        destination = '"rows"' if target == targets[0] else 'END'
        lines.append(f'graph.add_edge("{target}", {destination})')
    lines.append('graph.add_edge("rows", END)')
    lines.append('workflow = graph.compile(name="dense", output=state.flag)')
    plan = compile_source("\n".join(lines)).plan
    assert len(plan["route"]) == 58
    assert len(plan["graph"]["edges"]) == 402
    assert len(plan["graph"]["branches"]) == 8
    result = run_page(tmp_path, PLAN + """
const { diagramView } = await import("./console/diagram-view.js");
const diagram = planDiagrams(compiledPlan);
const view = diagramView(compiledPlan);
report({ outline: diagram.outline, source: diagram.source, text: view.element.textContent });
""", compiledPlan=plan)
    assert result["outline"].count(" → ") == 59
    for source in sources:
        assert f"{source} → {', '.join(targets)}" in result["outline"]
    for target in targets:
        destination = "rows" if target == targets[0] else "__end__"
        assert f"{target} → {destination}" in result["outline"]
    assert "rows · each over state.items · max 100 items · 7 concurrent" in result["outline"]
    assert "gate0: state.flag == true → true: source0, false: gate1" in result["outline"]
    assert "source8" in result["source"] and "target39" in result["source"]
    assert "too large to draw" in result["text"]
    assert result["outline"] in result["text"]


def test_diagram_connection_limits_and_text_safety(tmp_path):
    result = run_page(tmp_path, PLAN + """
const oversized = simple();
oversized.graph = { edges: Array(10501).fill({ from: "__start__", to: "fetch" }), branches: [] };
let rejected = false;
try { planDiagrams(oversized); } catch { rejected = true; }
const attack = complex();
attack.graph.branches[0].test.right = "<script>alert(1)</script>";
const extra = Array.from({ length: 25 }, (_, i) => `extra${i}`);
attack.route.push(...extra);
for (const name of extra) attack.steps[name] = leaf();
attack.graph.edges.push({ from: "ticket", to: extra[0] });
extra.forEach((from, i) => {
  for (const to of extra.slice(i + 1)) attack.graph.edges.push({ from, to });
  attack.graph.edges.push({ from, to: "__end__" });
});
const diagram = planDiagrams(attack);
const { diagramView } = await import("./console/diagram-view.js");
const view = diagramView(attack);
attack.graph.branches[0].test.right = 1;
const exact = { graph: { branches: [{ test: { right: "1.0" } }] } };
const precise = planDiagrams(attack, exact).outline;
report({ rejected, outline: diagram.outline, text: view.element.textContent, precise });
""")
    assert result["rejected"]
    # Labels in the outline are passed through DOM text nodes.
    assert "<script>" in result["outline"]
    assert result["outline"] in result["text"]
    assert "state.verdict.status == 1.0" in result["precise"]


def test_selected_revision_and_fallback(tmp_path):
    result = run_page(tmp_path, PLAN + """
const page = await import("./console/page-recipe.js");
api.history = async () => [{ revision: "new" }, { revision: "old" }];
api.workflow = async () => ({ head: "new", deletedAt: null });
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
