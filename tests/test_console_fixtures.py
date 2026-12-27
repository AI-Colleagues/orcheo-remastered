"""The console's starting fixtures, checked by the real fixture executor.

Needs `node` to run the console's module; skipped where it isn't installed.
"""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fixture_assertions import assert_fixtures_pass

from orcheo import runtime
from orcheo.catalog import Catalog
from orcheo.compiler import compile_source

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "src/orcheo/console/fixtures.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node isn't installed")


def node(expression, **values):
    """Evaluate a JavaScript expression with the module's exports in scope."""
    script = MODULE.read_text() + "".join(
        f"\nconst {name} = {json.dumps(value)};" for name, value in values.items()
    )
    script += f"\nprocess.stdout.write(JSON.stringify({expression}));"
    done = subprocess.run(
        [NODE, "--input-type=module"],
        input=script,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(done.stdout)


def compiled_lock(source):
    compiled = compile_source(source, catalog=Catalog())
    return compiled, {"plan": compiled.plan, "manifests": compiled.manifests}


def run(compiled, fixture):
    [result] = asyncio.run(
        runtime.test_fixtures(
            compiled.plan, compiled.manifests, {"success.json": fixture}
        )
    )
    return result


def test_a_starting_fixture_passes_for_the_example_recipe():
    compiled, lock = compiled_lock((ROOT / "project/examples/release.py").read_text())
    fixture = node("fixtureSkeleton(lock)", lock=lock)
    assert fixture["expectCalls"] == ["fetch", "save"]
    assert fixture["steps"]["save"]["expectArgs"] == {
        "path": "/exports/latest.md",
        "content": fixture["steps"]["fetch"]["returns"]["body"],
    }
    result = run(compiled, fixture)
    assert_fixtures_pass([result], compiled.plan)
    assert result["workflowOutcome"] == "succeeded"


def test_a_starting_fixture_follows_input_constraints_and_nested_arguments():
    source = (ROOT / "project/examples/release.py").read_text()
    source = source.replace(
        '"repo": Input(str, min_length=1),',
        '"repo": Input(str, min_length=30, max_length=40),\n'
        '    "count": Input(int, minimum=5),',
    ).replace(
        'output={"tag": state.fetch.tag_name}',
        'output={"tag": state.fetch.tag_name, "seen": [state.count, state.repo]}',
    )
    compiled, lock = compiled_lock(source)
    fixture = node("fixtureSkeleton(lock)", lock=lock)
    assert fixture["inputs"]["count"] == 5 and len(fixture["inputs"]["repo"]) == 30
    result = run(compiled, fixture)
    assert_fixtures_pass([result], compiled.plan)


def test_what_the_plan_would_send_follows_the_fixture():
    _, lock = compiled_lock((ROOT / "project/examples/release.py").read_text())
    fixture = {
        "inputs": {"owner": "octo", "repo": "demo"},
        "steps": {"fetch": {"returns": {"tag_name": "v1", "body": "Notes."}}},
    }
    planned = "[plannedArgs(lock, 'save', fixture), plannedArgs(lock, 'fetch', fixture)]"
    assert node(planned, lock=lock, fixture=fixture) == [
        {"path": "/exports/latest.md", "content": "Notes."},
        {"owner": "octo", "repo": "demo"},
    ]
    del fixture["steps"]["fetch"]["returns"]["body"]
    assert node("plannedArgs(lock, 'save', fixture) ?? null", lock=lock, fixture=fixture) is None


def test_a_starting_fixture_omits_custom_nodes_and_handles_collections():
    from project.checks.m7_triage import compile_triage

    compiled = compile_triage()
    lock = {"plan": compiled.plan, "manifests": compiled.manifests}
    fixture = node("fixtureSkeleton(lock)", lock=lock)
    assert "verdict" not in fixture["steps"] and "digest" not in fixture["steps"]
    assert_fixtures_pass([run(compiled, fixture)], compiled.plan)
