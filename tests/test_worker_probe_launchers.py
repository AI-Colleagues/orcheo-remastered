"""Verify drill launchers and fault hooks without starting services."""

import sys

import pytest

from orcheo.mcp import StdioSession
from orcheo.worker import Worker
from project.checks import m6_candidate_upgrade, worker_fault_probe, worker_lost_reply


@pytest.mark.parametrize("module,arguments,method", [
    (worker_fault_probe, ["--marker", "marker", "--survivor", "survivor"], "send_call"),
    (worker_lost_reply, ["--marker", "marker"], "call_result"),
])
def test_drill_uses_bounded_probe_with_hook(monkeypatch, module, arguments, method):
    original = getattr(StdioSession, method)
    monkeypatch.setattr(StdioSession, method, original)
    monkeypatch.setattr(module, "local_service", lambda: object())
    monkeypatch.setattr(sys, "argv", ["probe", *arguments])
    calls = []

    def probe(worker):
        assert getattr(StdioSession, method) is not original
        calls.append(worker)

    monkeypatch.setattr(Worker, "probe", probe)
    module.main()
    assert len(calls) == 1


def test_candidate_launcher_starts_supervised_worker(monkeypatch):
    import orcheo.cli
    import orcheo.workflow_tasks

    service = object()
    calls = []
    monkeypatch.setattr(orcheo.cli, "local_service", lambda: service)
    monkeypatch.setattr(
        orcheo.workflow_tasks, "serve_worker",
        lambda value, **options: calls.append((value, options)),
    )
    worker, beat = m6_candidate_upgrade.candidate_worker_commands("python")
    assert worker[:2] == ["python", "-c"]
    assert beat == ["python", "-m", "orcheo.cli", "beat"]
    exec(worker[2], {})
    assert calls == [(service, {"synthetic": True})]
