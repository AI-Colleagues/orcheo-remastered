"""Versioned input defaults use synthetic workflows and disposable storage only."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from example_catalog import example_catalog
from orcheo.compiler import (
    approval, compile_locked, compile_source, effective_inputs, preview,
)
from orcheo.core import Diagnostic
from orcheo.runtime import Executor, execute
from orcheo.triggers import Triggers, evaluate
from test_service import (
    INPUTS, RECIPE, SOURCE, TOKEN, compatibility, environment, fixtures, work,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "project/examples/release.py"
SOURCE_OFFLINE = EXAMPLE.read_text()


def compile_example(defaults=None):
    return compile_source(SOURCE_OFFLINE, catalog=example_catalog(), defaults=defaults)


def test_defaults_are_typed_partial_and_part_of_the_digest():
    plain = compile_example()
    assert "defaults" not in plain.plan
    assert plain.plan["inputs"]["required"] == ["owner", "repo"]
    compiled = compile_example({"owner": "acme"})
    assert compiled.plan["inputs"]["required"] == ["repo"]
    assert compiled.plan["defaults"] == {"owner": "acme"}
    assert compiled.digest != plain.digest
    assert compile_example({"owner": "other"}).digest != compiled.digest
    assert effective_inputs(compiled.plan, {"repo": "widget"}) == INPUTS
    assert effective_inputs(compiled.plan, {"owner": "other", "repo": "widget"}) == {
        "owner": "other", "repo": "widget",
    }
    for defaults in ({"owner": ""}, {"owner": 1}, {"unknown": "x"}, [], "text"):
        with pytest.raises(Diagnostic, match="INVALID_INPUT"):
            compile_example(defaults)
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        effective_inputs(compiled.plan, {})
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        effective_inputs(plain.plan, {"repo": "widget"})


def test_explicit_falsy_values_replace_top_level_defaults():
    source = SOURCE_OFFLINE.replace(
        '"owner": Input(str, min_length=1),',
        '"owner": Input(str, min_length=1), "limit": int, "dry_run": bool, "label": str, "options": dict,',
    )
    defaults = {"owner": "acme", "repo": "widget", "limit": 300, "dry_run": True,
                "label": "default", "options": {"a": 1, "b": 2}}
    plan = compile_source(source, catalog=example_catalog(), defaults=defaults).plan
    assert effective_inputs(plan, {"limit": 0, "dry_run": False, "label": "",
                                 "options": {"a": None}}) == {
        "owner": "acme", "repo": "widget", "limit": 0, "dry_run": False,
        "label": "", "options": {"a": None},
    }
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        effective_inputs(plan, {"limit": None})


def test_numeric_defaults_retain_exact_json_values():
    source = SOURCE_OFFLINE.replace(
        '"owner": Input(str, min_length=1),',
        '"owner": Input(str, min_length=1), "large": int, "decimal": int,',
    )
    defaults = json.loads('{"large":9007199254740993,"decimal":1.0}')
    compiled = compile_source(source, catalog=example_catalog(), defaults=defaults)
    resolved = effective_inputs(compiled.plan, {"owner": "acme", "repo": "widget"})
    assert resolved["large"] == 9007199254740993
    assert type(resolved["decimal"]) is float
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        effective_inputs(compiled.plan, {"owner": "acme", "repo": "widget", "decimal": 1.5})


def test_preview_and_execution_share_effective_inputs():
    compiled = compile_example({"owner": "acme", "repo": "widget"})
    result = preview(compiled, {"repo": "other"})
    assert result["calls"][0]["args"] == {"owner": "acme", "repo": "other"}

    class Recorder(Executor):
        def __init__(self):
            self.calls = []

        async def invoke(self, step, definition, contract, args):
            self.calls.append((step, args))
            if step == "fetch":
                return {"tag_name": "v1", "body": "Example"}
            return "File written"

    recorder = Recorder()
    outputs = asyncio.run(execute(compiled.plan, compiled.manifests, {"repo": "other"}, recorder))
    assert recorder.calls[0][1] == result["calls"][0]["args"]
    assert outputs == {"tag": "v1"}
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        preview(compiled, {"repo": None})


def test_cli_companion_and_locked_edits(tmp_path):
    source = tmp_path / "workflow.py"
    source.write_text(SOURCE_OFFLINE)
    defaults = source.with_suffix(".defaults.json")
    defaults.write_text(json.dumps({"owner": "acme"}))
    command = [sys.executable, "-m", "orcheo.cli", "validate", str(source), "--json"]
    env = {**os.environ, "ORCHEO_CATALOG": str(ROOT / "project/examples/github-catalog.json")}
    result = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
    digest = json.loads(result.stdout)["data"]["planDigest"]
    defaults.write_text('{"owner":"other"}')
    changed = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
    assert json.loads(changed.stdout)["data"]["planDigest"] != digest
    defaults.write_text('{"owner":null}')
    invalid = subprocess.run(command, env=env, capture_output=True, text=True)
    assert invalid.returncode == 2
    assert json.loads(invalid.stdout)["diagnostics"][0]["code"] == "INVALID_INPUT"


def test_trigger_defaults_fixed_and_mapped_precedence():
    plan = compile_example({"owner": "acme", "repo": "widget"}).plan
    Triggers.check_inputs(plan, "schedule", {})
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        Triggers.check_inputs(plan, "schedule", {"repo": None})
    webhook = {"inputs": {"repo": "/repo"}, "conditions": {}}
    Triggers.check_inputs(plan, "webhook", {"owner": "fixed"}, webhook)
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        Triggers.check_inputs(plan, "webhook", {"repo": "fixed"}, webhook)
    matched, _, inputs, problem = evaluate(webhook, {"owner": "fixed"}, {"repo": "mapped"})
    assert matched and problem is None
    assert effective_inputs(plan, inputs) == {"owner": "fixed", "repo": "mapped"}


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_published_defaults_are_immutable_and_runs_deduplicate(tmp_path):
    service, _, _ = environment(tmp_path)
    defaults = {"owner": "acme", "repo": "widget"}
    candidate = service.resolve(TOKEN, RECIPE, SOURCE, "new", defaults=defaults)
    lock = candidate["lock"]
    data = fixtures(lock)
    for fixture in data.values():
        fixture["inputs"] = {}
    published = service.publish(TOKEN, RECIPE, SOURCE, "new", lock, candidate["planDigest"],
                                data, candidate["planDigest"])
    defaults["repo"] = "changed"
    revision = published["revision"]
    stored = service.get_revision(TOKEN, RECIPE, revision)
    assert stored["lock"]["plan"]["defaults"] == INPUTS
    assert compile_locked(SOURCE, "workflow.py", stored["lock"]).digest == published["planDigest"]
    edited = compile_locked(SOURCE + "\n# synthetic edit\n", "workflow.py", stored["lock"])
    assert edited.plan["defaults"] == INPUTS
    changed = compile_locked(SOURCE, "workflow.py", stored["lock"], {"owner": "acme"})
    assert changed.digest != published["planDigest"]
    assert "approval" not in preview(changed, INPUTS, stored["lock"])
    compatibility(service)
    reviewed = approval(service.workspace, RECIPE, revision, published["planDigest"])
    key = service.epoch(TOKEN)["epoch"] + ":" + "a" * 32
    previewed = service.preview_revision(TOKEN, RECIPE, revision, {})
    assert previewed["calls"][0]["args"] == INPUTS
    first = service.submit(TOKEN, RECIPE, revision, {}, ["save"], reviewed, key)
    again = service.submit(TOKEN, RECIPE, revision, INPUTS, ["save"], reviewed, key)
    assert first["id"] == again["id"]
    with service.storage.transaction() as (conn, _, _):
        run = service.run_record(conn, first["id"])
    assert service.decrypt(run["inputs"]) == INPUTS
    work(service)
    assert service.get_run(TOKEN, first["id"])["state"] == "succeeded"
    with pytest.raises(Diagnostic, match="REQUEST_KEY_CONFLICT"):
        service.submit(TOKEN, RECIPE, revision, {"repo": "empty"}, ["save"], reviewed, key)
    # A subsequent revision can change defaults without changing the prior one.
    second = service.resolve(TOKEN, RECIPE, SOURCE, revision, defaults={"owner": "acme"})
    assert second["planDigest"] != published["planDigest"]
    service.publish(TOKEN, RECIPE, SOURCE, revision, second["lock"], None,
                    fixtures(second["lock"]), second["planDigest"])
    assert service.get_revision(TOKEN, RECIPE, revision)["lock"]["plan"]["defaults"] == INPUTS


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_scheduled_and_mapped_firings_use_revision_defaults(tmp_path):
    from datetime import datetime, timezone

    service, _, _ = environment(tmp_path)
    candidate = service.resolve(TOKEN, RECIPE, SOURCE, "new", defaults=INPUTS)
    published = service.publish(
        TOKEN, RECIPE, SOURCE, "new", candidate["lock"], candidate["planDigest"],
        fixtures(candidate["lock"]), candidate["planDigest"],
    )
    compatibility(service)
    reviewed = approval(service.workspace, RECIPE, published["revision"], published["planDigest"])
    service.triggers.clock = lambda: datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)
    target = {"recipe": RECIPE, "revision": published["revision"], "approval": reviewed}
    schedule = service.triggers.create(TOKEN, {
        **target, "inputs": {"repo": "empty"},
        "schedule": {"cron": "0 9 * * *", "timezone": "UTC"},
    })
    [firing] = service.triggers.fire_due(datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc))
    assert firing["outcome"] == "started"

    def run_inputs(run):
        with service.storage.transaction() as (conn, _, _):
            record = service.run_record(conn, run)
        return service.decrypt(record["inputs"])

    assert run_inputs(firing["run"]) == {"owner": "acme", "repo": "empty"}
    secret = "synthetic-webhook-secret"
    hook = service.triggers.create(TOKEN, {
        **target, "inputs": {"owner": "fixed"},
        "webhook": {"scheme": "bearer", "inputs": {"repo": "/repo"}}, "secret": secret,
    })
    sample = service.triggers.map(TOKEN, hook["id"], {"delivery": {"repo": "mapped"}})
    assert sample["inputs"] == {"owner": "fixed", "repo": "mapped"}
    status, firing = service.triggers.deliver(
        hook["id"], {"Authorization": f"Bearer {secret}"}, b'{"repo":"mapped"}'
    )
    assert status == 202
    assert run_inputs(firing["run"]) == sample["inputs"]
    assert schedule["revision"] == published["revision"]
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        service.triggers.create(TOKEN, {
            **target, "inputs": {"repo": "fixed"},
            "webhook": {"scheme": "bearer", "inputs": {"repo": "/repo"}},
        })
