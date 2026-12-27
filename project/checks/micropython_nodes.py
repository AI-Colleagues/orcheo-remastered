# /// script
# requires-python = ">=3.11"
# dependencies = ["micropython-wasm==0.1a2", "wasmtime==51.0.0"]
# ///
"""Compatibility check for the trusted triage example.

Run with uv run --script. To check a candidate runtime, change the pins above.
"""

import ast
import hashlib
import importlib.metadata
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from micropython_wasm import MicroPythonWasmError, RunResult, default_wasm_path
from wasmtime import (
    Config, Engine, ExitTrap, Func, FuncType, Linker, Module, Store, Trap,
    ValType, WasiConfig, WasmtimeError,
)


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "pr_triage.py"
LIMITS = dict(memory_bytes=16 * 1024 * 1024, fuel=20_000_000, wall_timeout_seconds=1.0)
PINS = {
    "micropython-wasm": "0.1a2",
    "wasmtime": "51.0.0",
    "wasmSha256": "1c054a4d21d4a6589bc568821ebf562889988ddaaf8a17a2e2985a56cf228051",
}


def run_module(engine, linker, store, path, wall_timeout_seconds):
    """Compile before starting the guest's epoch deadline."""
    # The upstream run() starts its timer before Module.from_file. Compilation
    # can exceed the guest budget on a contended CI runner.
    module = Module.from_file(engine, str(path))
    store.set_epoch_deadline(1)
    timer = threading.Timer(wall_timeout_seconds, engine.increment_epoch)
    timer.daemon = True
    timer.start()
    try:
        instance = linker.instantiate(store, module)
        start = instance.exports(store).get("_start")
        if not isinstance(start, Func):
            raise MicroPythonWasmError("WASI module does not export a callable _start")
        start(store)
    finally:
        timer.cancel()
        timer.join()


def run(code, *, memory_bytes, fuel, wall_timeout_seconds):
    """Run the pinned artifact with a bounded guest and a fresh WASI instance.

    This trusted-fixture check mirrors the package runner's limits and imports.
    Production uses the separately confined worker with bounded stream capture.
    """
    config = Config()
    config.consume_fuel = True
    config.epoch_interruption = True
    config.wasm_exceptions = True
    config.max_wasm_stack = 512 * 1024
    engine = Engine(config)
    store = Store(engine)
    store.set_limits(memory_size=memory_bytes, instances=1, memories=1,
                     tables=8, table_elements=10_000)
    store.set_fuel(fuel)
    stdout, stderr = [], []
    wasi = WasiConfig()
    wasi.argv = ["micropython", "-c", code]
    wasi.env = []
    wasi.stdout_custom = stdout.append
    wasi.stderr_custom = stderr.append
    store.set_wasi(wasi)
    linker = Linker(engine)
    linker.define_wasi()

    def denied_host_call(*_):
        raise Trap("Host calls are disabled")

    linker.define(store, "micropython_wasm", "host_call",
                  Func(store, FuncType([ValType.i32()] * 6, [ValType.i32()]), denied_host_call))
    linker.define(store, "micropython_wasm", "host_result_cap",
                  Func(store, FuncType([], [ValType.i32()]), lambda: 0))
    try:
        run_module(engine, linker, store, default_wasm_path(), wall_timeout_seconds)
    except ExitTrap as exc:
        if exc.code:
            raise MicroPythonWasmError(f"guest exited with code {exc.code}") from exc
    except Trap as exc:
        raise MicroPythonWasmError(f"guest trapped: {exc}") from exc
    except WasmtimeError as exc:
        raise MicroPythonWasmError(f"wasmtime error: {exc}") from exc
    return RunResult(stdout=b"".join(stdout).decode("utf-8", "replace"),
                     stderr=b"".join(stderr).decode("utf-8", "replace"),
                     fuel_remaining=store.get_fuel())


def extract_nodes():
    source = EXAMPLE.read_text(encoding="utf-8")
    return {
        fn.name: ast.get_source_segment(source, fn)
        for fn in ast.parse(source).body
        if isinstance(fn, ast.FunctionDef)
        and len(fn.decorator_list) == 1
        and isinstance(fn.decorator_list[0], ast.Name)
        and fn.decorator_list[0].id == "node"
    }


def invoke(name, **args):
    """Run one extracted definition with JSON fixtures in a fresh WASI instance."""
    definition = extract_nodes()[name]
    payload = json.dumps(args, ensure_ascii=False, allow_nan=False)
    code = (
        f"{definition}\n"
        "import json\n"
        f"value = {name}(**json.loads({payload!r}))\n"
        'print(json.dumps({"result": value}))\n'
    )
    result = run(code, **LIMITS)
    if result.stderr:
        raise ValueError("Unexpected guest diagnostics")
    envelope = json.loads(result.stdout)
    if not isinstance(envelope, dict) or set(envelope) != {"result"}:
        raise ValueError("Expected one result envelope")
    return envelope["result"]


class MicroPythonNodes(unittest.TestCase):
    def test_epoch_starts_after_compilation(self):
        events = []
        engine, linker, store = Mock(), Mock(), Mock()
        module = object()
        start = Mock(spec=Func, side_effect=lambda _: events.append("execute"))
        linker.instantiate.return_value.exports.return_value.get.return_value = start
        timer = Mock()
        timer.start.side_effect = lambda: events.append("timer")
        timer.cancel.side_effect = lambda: events.append("cancel")
        timer.join.side_effect = lambda: events.append("join")
        store.set_epoch_deadline.side_effect = lambda _: events.append("deadline")

        def compile_module(*_):
            events.append("compile")
            return module

        with patch.object(Module, "from_file", side_effect=compile_module), \
             patch.object(threading, "Timer", return_value=timer) as make_timer:
            run_module(engine, linker, store, "artifact.wasm", 1.0)
        self.assertEqual(events, ["compile", "deadline", "timer", "execute", "cancel", "join"])
        make_timer.assert_called_once_with(1.0, engine.increment_epoch)
        self.assertTrue(timer.daemon)
        linker.instantiate.assert_called_once_with(store, module)

    def test_artifact(self):
        actual = {name: importlib.metadata.version(name)
                  for name in ("micropython-wasm", "wasmtime")}
        actual["wasmSha256"] = hashlib.sha256(Path(default_wasm_path()).read_bytes()).hexdigest()
        self.assertEqual(actual, PINS)

    def test_triage(self):
        rows = []
        for number, (failed, passed, changes, approved, status) in enumerate(
            [
                (True, False, True, False, "ci_failed"),
                (False, True, True, False, "revise"),
                (False, True, False, True, "ready"),
                (False, False, False, True, "pending"),
            ],
            start=1,
        ):
            row = invoke(
                "classify",
                number=number,
                checks={"failed": failed, "passed": passed},
                reviews={"changes_requested": changes, "approved": approved},
            )
            self.assertEqual(row, {"number": number, "status": status})
            rows.append(row)
        self.assertEqual(
            invoke("render", rows=rows),
            "#1 — ci_failed\n#2 — revise\n#3 — ready\n#4 — pending",
        )

    def test_fresh_guest(self):
        run("marker = 1", **LIMITS)
        self.assertEqual(
            run("print('marker' in globals())", **LIMITS).stdout, "False\n"
        )

    def test_fuel_exhaustion(self):
        with self.assertRaisesRegex(MicroPythonWasmError, "fuel"):
            run("while True: pass", **{**LIMITS, "fuel": 1_000_000})


if __name__ == "__main__":
    unittest.main()
