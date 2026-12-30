import ast
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fixture_assertions import assert_fixtures_pass, run_fixture

from orcheo.compiler import compile_source
from orcheo.core import Diagnostic
from orcheo.nodes import MAX_OUTPUT, definition, guest, invoke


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
    for code, expected in (("while True: pass", "NODE_LIMIT"),
                           ("print('x' * 100000)", "NODE_OUTPUT_LIMIT")):
        with pytest.raises(Diagnostic) as exc:
            guest(code)
        assert exc.value.data["code"] == expected
    with pytest.raises(Diagnostic) as exc:
        guest("raise Exception('private guest output')")
    assert "private" not in str(exc.value.data)


def test_parent_deadline_terminates_guest(monkeypatch):
    from orcheo import nodes

    monkeypatch.setattr(nodes, "WALL_SECONDS", 0.000001)
    with pytest.raises(Diagnostic) as exc:
        nodes.guest("print('private')")
    assert exc.value.data == {"code": "NODE_LIMIT"}


def test_guest_epoch_starts_after_slow_compilation(tmp_path, monkeypatch):
    import threading
    import time
    from unittest.mock import Mock

    from wasmtime import Config, Engine, Linker, Module, Store, Trap, TrapCode, wat2wasm
    from orcheo.node_worker import run_module

    config = Config()
    config.epoch_interruption = True
    config.consume_fuel = True
    engine = Engine(config)
    original_compile = Module.from_file
    original_timer = threading.Timer
    compiled = False

    def slow_compile(*args):
        nonlocal compiled
        # Simulate compilation taking longer than the guest epoch budget.
        time.sleep(0.12)
        module = original_compile(*args)
        compiled = True
        return module

    def short_timer(delay, callback):
        assert delay == 1.5
        assert compiled
        return original_timer(0.01, callback)

    monkeypatch.setattr(Module, "from_file", slow_compile)
    for name, body in (("finite", ""), ("infinite", "(loop br 0)")):
        compiled = False
        path = tmp_path / (name + ".wasm")
        path.write_bytes(wat2wasm(f'(module (func (export "_start") {body}))'))
        store = Store(engine)
        # Bound the loop even if epoch interruption stops working.
        store.set_fuel(2_000_000_000)
        if name == "finite":
            # Check ordering without a real timer racing the short guest.
            def inactive_timer(delay, callback):
                assert delay == 1.5
                assert compiled
                return Mock()

            with monkeypatch.context() as patch:
                patch.setattr(threading, "Timer", inactive_timer)
                run_module(engine, Linker(engine), store, str(path))
        else:
            with monkeypatch.context() as patch:
                patch.setattr(threading, "Timer", short_timer)
                with pytest.raises(Trap) as exc:
                    run_module(engine, Linker(engine), store, str(path))
            assert exc.value.trap_code == TrapCode.INTERRUPT


def test_concurrent_guest_processes_exit_cleanly():
    def run(index):
        if index % 2:
            with pytest.raises(Diagnostic) as exc:
                guest("raise Exception('private')")
            assert exc.value.data == {"code": "NODE_FAILED"}
        else:
            assert guest(f"print({index})") == f"{index}\n"

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(run, range(16)))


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

    assert_fixtures_pass([run(compiled, fixture)], compiled.plan)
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


def test_malformed_guest_output_is_rejected(monkeypatch):
    from orcheo import nodes

    function = spec("@node\ndef f(x: int) -> int:\n    return x")
    for output in ("private traceback", '{"result": 1}\nextra', '{"other": 1}',
                   '{"result": 1, "result": 2}', '{"result": NaN}',
                   r'{"result": "\ud800"}'):
        monkeypatch.setattr(nodes, "guest", lambda _code, **_kwargs: output)
        with pytest.raises(Diagnostic) as exc:
            nodes.invoke(function, {"x": 1})
        assert exc.value.data == {"code": "NODE_INVALID_RESULT"}


def test_nested_unicode_round_trip_and_output_budget():
    function = spec("@node\ndef f(value: dict) -> dict:\n    return value")
    data = {"日本語😀": ["café", {"العربية": "𐐷 👩🏽‍💻\n\\\""}], "é": None}
    assert invoke(function, {"value": data}) == data
    assert invoke(function, {"value": {"text": "😀" * 1000}}) == {"text": "😀" * 1000}
    with pytest.raises(Diagnostic) as exc:
        invoke(function, {"value": {"text": "x" * (2 * 1024 * 1024)}})
    assert exc.value.data == {"code": "NODE_LIMIT"}
    with pytest.raises(Diagnostic) as exc:
        invoke(function, {"value": {"text": "\ud800"}})
    assert exc.value.data == {"code": "NODE_INVALID_RESULT"}


@pytest.mark.parametrize("body,result_type", [
    ("return 'x' * 70000", "str"),
    ("return {'nested': ['é🚀' * 20000]}", "dict"),
    ("""return '"' * 40000""", "str"),
    (r"return '\n' * 40000", "str"),
    (r"return '\r' * 33000", "str"),
    ("""return '"' * 65520""", "str"),
    (r"return {'nested': ['\r\n\t\x00\x08\\\"é🚀' * 4000]}", "dict"),
])
def test_custom_node_reports_oversized_results(body, result_type):
    function = spec(f"@node\ndef f() -> {result_type}:\n    {body}")
    with pytest.raises(Diagnostic) as exc:
        invoke(function, {})
    assert exc.value.data == {"code": "NODE_OUTPUT_LIMIT"}


@pytest.mark.parametrize("body", [
    """return 'a' * 32 + '"' * 40000""",
    r"return 'a' * 32 + '\x00' * 12000",
    r"return 'a' * 20000 + '\r' * 25000",
    r"return '\x1e' * 12000",
    r"return '\x1f' * 12000",
    # No single escape dominates, and the escaped suffix starts late.
    f"return {{'nested': ['a' * 4000 + {''.join(chr(i) for i in range(32))!r} * 400]}}",
    """return ['a' * 30000, 'a' * 32 + '"' * 18000]""",
])
def test_custom_node_reports_late_and_mixed_escapes(body):
    function = spec(f"@node\ndef f() -> dict:\n    {body}")
    with pytest.raises(Diagnostic) as exc:
        invoke(function, {})
    assert exc.value.data == {"code": "NODE_OUTPUT_LIMIT"}


@pytest.mark.parametrize("expression,expected", [
    ("'a' * 65520", "a" * 65520),
    ("""'"' * 32760""", '"' * 32760),
    (r"'a' * 32 + '\x00' * 10000", "a" * 32 + "\x00" * 10000),
    (r"('\x1e' + '\x1f') * 5450", "\x1e\x1f" * 5450),
])
def test_large_results_within_budget_are_not_misclassified(expression, expected):
    function = spec(f"@node\ndef f() -> str:\n    return {expression}")
    assert invoke(function, {}) == expected


@pytest.mark.parametrize("expression", [
    repr("".join(chr(i) for i in range(32)) + '"\\é😀'),
    repr({"nested": ["\b\f\x1e", "é😀", None, True, 12, 1.5]}),
    "{1: 'one', None: 'none', (2, 3): 'tuple'}",
])
def test_result_wire_matches_micro_python_json_byte_budget(expression, monkeypatch):
    from orcheo import nodes

    function = spec(f"@node\ndef f() -> dict:\n    return {{'value': {expression}}}")
    # Include the outer object in the reference, matching the node result.
    reference = guest(f"import json\nprint(json.dumps({{'result': {{'value': {expression}}}}}))\n")
    size = len(reference.encode("utf-8"))
    monkeypatch.setattr(nodes, "MAX_OUTPUT", size)
    assert nodes.invoke(function, {}) == json.loads(reference)["result"]
    monkeypatch.setattr(nodes, "MAX_OUTPUT", size - 1)
    with pytest.raises(Diagnostic) as exc:
        nodes.invoke(function, {})
    assert exc.value.data == {"code": "NODE_OUTPUT_LIMIT"}


@pytest.mark.parametrize("wire", [
    '{"result": \x1ex}',
    '{"result": \x1ex\x1fX\x1e}',
    '{"result": \x1ex\x1f\x1e}',
    '{"result": \x1ex\x1e, "result": 2}',
    '{"result": NaN}',
    '{"result": \x1ex\x1e} trailing',
    '{"result": \x1dtrailing',
])
def test_result_wire_rejects_malformed_frames(wire, monkeypatch):
    from orcheo import nodes

    function = spec("@node\ndef f() -> str:\n    return 'x'")
    monkeypatch.setattr(nodes, "guest", lambda _code, **_kwargs: wire)
    with pytest.raises(Diagnostic) as exc:
        nodes.invoke(function, {})
    assert exc.value.data == {"code": "NODE_INVALID_RESULT"}


@pytest.mark.parametrize("fragment", ["x", "\r", '"', "\\", "\x00", "é🚀", "\r\n\t\x08\\\"é🚀"])
def test_custom_node_escaped_results_at_budget(fragment):
    import json

    def encoded_size(value):
        return len((json.dumps({"result": {"nested": [value]}},
                               ensure_ascii=False, separators=(", ", ": ")) + "\n").encode())
    count = (MAX_OUTPUT - encoded_size("")) // (encoded_size(fragment) - encoded_size(""))
    # Construct the result in the guest rather than spending its fuel on
    # decoding a large input. Small results also exercise the encoder.
    for n in (10, count + 1):
        function = spec(f"@node\ndef f() -> dict:\n    return {{'nested': [{fragment!r} * {n}]}}")
        if n == 10:
            assert invoke(function, {}) == {"nested": [fragment * n]}
        else:
            with pytest.raises(Diagnostic) as exc:
                invoke(function, {})
            assert exc.value.data == {"code": "NODE_OUTPUT_LIMIT"}


@pytest.mark.parametrize("fragment", ["x", "\r", '"', "😀"])
def test_custom_node_valid_result_near_byte_budget(fragment, monkeypatch):
    from orcheo import nodes

    # Lower the wrapper's budget so valid JSON serialization fits guest fuel.
    monkeypatch.setattr(nodes, "MAX_OUTPUT", 1024)
    import json
    unit_size = len(json.dumps(fragment, ensure_ascii=False).encode()) - 2
    count = (1024 - 15) // unit_size
    function = spec(f"@node\ndef f() -> str:\n    return {fragment!r} * {count}")
    assert invoke(function, {}) == fragment * count
    function = spec(f"@node\ndef f() -> str:\n    return {fragment!r} * {count + 1}")
    with pytest.raises(Diagnostic) as exc:
        invoke(function, {})
    assert exc.value.data == {"code": "NODE_OUTPUT_LIMIT"}


@pytest.mark.parametrize("fragment", ["x", r"\n", "😀"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_guest_output_byte_boundary(fragment, delta):
    size = len(fragment.encode("utf-8"))
    count, remainder = divmod(MAX_OUTPUT + delta, size)
    code = (f"import sys\nsys.stdout.write({fragment!r} * {count}"
            f" + 'x' * {remainder})\n")
    if delta > 0:
        with pytest.raises(Diagnostic) as exc:
            guest(code)
        assert exc.value.data == {"code": "NODE_OUTPUT_LIMIT"}
    else:
        assert len(guest(code).encode("utf-8")) == MAX_OUTPUT + delta


def test_guest_combined_stream_budget():
    with pytest.raises(Diagnostic) as exc:
        guest(f"import sys\nsys.stdout.write('x' * {MAX_OUTPUT - 1})\n"
              "sys.stderr.write('xx')\n")
    assert exc.value.data == {"code": "NODE_OUTPUT_LIMIT"}


@pytest.mark.parametrize("body", [
    "return 'x' * 65530",
    "return '😀' * 16384",
    r"return '\n' * 32768",
])
def test_custom_node_reports_results_over_budget_at_boundary(body):
    function = spec(f"@node\ndef f() -> str:\n    {body}")
    with pytest.raises(Diagnostic) as exc:
        invoke(function, {})
    assert exc.value.data == {"code": "NODE_OUTPUT_LIMIT"}


def test_stored_node_cannot_bypass_ast_validation():
    from orcheo.core import digest

    function = spec("@node\ndef f(x: int) -> int:\n    return x")
    function["source"] = "def f(x):\n    import os\n    return x"
    function["digest"] = digest({k: v for k, v in function.items() if k != "digest"})
    with pytest.raises(Diagnostic) as exc:
        invoke(function, {"x": 1})
    assert exc.value.data["code"] == "INVALID_CUSTOM_NODE"


@pytest.mark.parametrize("body,code", [
    ("return 1 / 0", "NODE_FAILED"),
    ("while True: pass", "NODE_LIMIT"),
    ("return 1", "INVALID_NODE_RESULT"),
    ("return 'x'", "NODE_LIMIT"),
])
def test_failed_custom_node_blocks_dependent_write(body, code, monkeypatch):
    from orcheo.runtime import Executor, execute

    source = f"""from orcheo import StateGraph, START, END, node, state, tool
@node
def compute() -> str:
    {body}
write = tool("filesystem.write_file", version="1.0.0")
graph = StateGraph()
graph.add_node("bad", compute())
graph.add_node("save", write(path="/exports/x.md", content=state.bad))
graph.add_edge(START, "bad")
graph.add_edge("bad", "save")
graph.add_edge("save", END)
workflow = graph.compile(name="bad-node", output=state.save)
"""
    compiled = compile_source(source)
    if body == "return 'x'":
        from orcheo import nodes
        monkeypatch.setattr(nodes, "WALL_SECONDS", 0.000001)

    class NoWrites(Executor):
        async def invoke(self, *_):
            pytest.fail("A dependent write was dispatched")

    with pytest.raises(Diagnostic) as exc:
        asyncio.run(execute(compiled.plan, compiled.manifests, {}, NoWrites()))
    assert exc.value.data["code"] == code


def test_custom_node_checks_json_types():
    function = spec("""@node
def classify(value: dict) -> str:
    if isinstance(value.get("items"), list):
        return "list"
    return "other"
""")
    assert invoke(function, {"value": {"items": []}}) == "list"
    assert invoke(function, {"value": {"items": "text"}}) == "other"


@pytest.mark.parametrize("source,args,expected", [
    ('@node\ndef f(isinstance: str) -> str:\n    return isinstance', {"isinstance": "ok"}, "ok"),
    ('@node\ndef f(value: str) -> str:\n    isinstance = value\n    return isinstance',
     {"value": "ok"}, "ok"),
    ('@node\ndef isinstance(value: str) -> str:\n    return value', {"value": "ok"}, "ok"),
])
def test_stored_nodes_can_bind_new_builtin_name(monkeypatch, source, args, expected):
    from orcheo import nodes

    # Create the spec with the allowlist from before isinstance was added.
    with monkeypatch.context() as old:
        old.setattr(nodes, "BUILTINS", nodes.BUILTINS - {"isinstance"})
        old.setattr(nodes, "RESERVED_BUILTINS", nodes.BUILTINS)
        stored = spec(source)
    nodes.validate_spec.cache_clear()
    assert invoke(stored, args) == expected


def test_shadowed_builtin_cannot_be_called():
    with pytest.raises(Diagnostic, match="INVALID_CUSTOM_NODE"):
        spec('@node\ndef f(isinstance: str) -> bool:\n    return isinstance("x", str)')
