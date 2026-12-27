"""Check the live drill's evidence rules without contacting a service."""

import argparse
import importlib
from pathlib import Path

import pytest

from orcheo.catalog import Catalog


@pytest.fixture
def live_workflow(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "project/checks"))
    return importlib.import_module("linux_live_workflow")


def test_workspace_defaults_do_not_reserve_hosted_github_name():
    catalog = Catalog()
    assert "github_oauth" not in {package for package, _ in catalog.manifests}


def test_no_notes_evidence_requires_a_successful_read_and_withheld_write(live_workflow):
    run = {"state": "failed", "steps": [
        {"step": "fetch", "state": "succeeded", "sent": True},
        {"step": "save", "state": "failed", "sent": False,
         "diagnostic": {"code": "INVALID_ARGUMENT_VALUE"}},
    ]}
    live_workflow.check_no_notes(run)
    for step, change in [(0, {"state": "failed"}), (0, {"sent": False}),
                         (1, {"sent": True}), (1, {"diagnostic": {"code": "ACCESS_DENIED"}})]:
        changed = {**run, "steps": [dict(item) for item in run["steps"]]}
        changed["steps"][step].update(change)
        with pytest.raises(AssertionError):
            live_workflow.check_no_notes(changed)


def test_no_notes_repository_is_explicit(live_workflow):
    assert live_workflow.repository("acme/widget") == {"owner": "acme", "repo": "widget"}
    for value in ("", "acme", "/widget", "acme/widget/extra", "acme/white space"):
        with pytest.raises(argparse.ArgumentTypeError):
            live_workflow.repository(value)
