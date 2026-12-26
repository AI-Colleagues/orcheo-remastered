"""Runs the console's page modules in node, on the stand-in DOM in
console_dom.mjs. Tests that use it are skipped where node isn't installed."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONSOLE = ROOT / "src/orcheo/console"
DOM = Path(__file__).with_name("console_dom.mjs")
NODE = shutil.which("node")

needs_node = pytest.mark.skipif(NODE is None, reason="node isn't installed")

PRELUDE = """
import * as dom from "./console_dom.mjs";
const { api, ApiError, setToken } = await import("./console/api.js");
const report = (value) => process.stdout.write(JSON.stringify(value), () => process.exit(0));
"""


def run_page(tmp_path, scenario, **values):
    """Run a scenario and return what it passes to `report`. `values` are
    constants in its scope."""
    work = tmp_path / "console-page"
    shutil.copytree(CONSOLE, work / "console")
    # Says that the console's .js files are modules, on every version of node.
    (work / "console/package.json").write_text('{"type": "module"}')
    shutil.copy(DOM, work / DOM.name)
    constants = "".join(
        f"const {name} = {json.dumps(value)};\n" for name, value in values.items()
    )
    (work / "scenario.mjs").write_text(PRELUDE + constants + scenario)
    done = subprocess.run(
        [NODE, "scenario.mjs"],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=60,
    )
    shutil.rmtree(work)
    assert done.returncode == 0 and done.stdout, done.stderr
    return json.loads(done.stdout)
