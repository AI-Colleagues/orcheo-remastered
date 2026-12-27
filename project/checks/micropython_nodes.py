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
import unittest
from pathlib import Path

from micropython_wasm import MicroPythonWasmError, default_wasm_path, run


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "pr_triage.py"
LIMITS = dict(memory_bytes=16 * 1024 * 1024, fuel=20_000_000, wall_timeout_seconds=1.0)
PINS = {
    "micropython-wasm": "0.1a2",
    "wasmtime": "51.0.0",
    "wasmSha256": "1c054a4d21d4a6589bc568821ebf562889988ddaaf8a17a2e2985a56cf228051",
}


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
