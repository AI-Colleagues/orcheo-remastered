"""Regression checks for shared workspace lifecycle operations."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
import os
from types import SimpleNamespace

import pytest

from orcheo.core import Diagnostic
from orcheo.workspace_router import WorkspaceRouter
from orcheo.worker import execution_slot
from orcheo.triggers import view


def test_slow_unknown_workspace_does_not_block_cached_workspace():
    async def scenario():
        router = WorkspaceRouter(None, None, None)
        import threading

        started, release = threading.Event(), threading.Event()

        @asynccontextmanager
        async def lifespan(app):
            yield

        api = SimpleNamespace(application=lambda: object(), lifespan=lifespan, close=lambda: None)

        def build(workspace):
            if workspace == "missing":
                started.set()
                release.wait(5)
                return None
            return api

        router.build = build
        entry = await router.acquire("known")
        entry.users -= 1
        pending = asyncio.create_task(router.acquire("missing"))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            cached = await asyncio.wait_for(router.acquire("known"), 1)
            assert cached is entry
            cached.users -= 1
        finally:
            release.set()
            assert await pending is None
            await router.shutdown()

    asyncio.run(scenario())


def test_local_worker_reclaims_only_a_dead_process_marker(tmp_path, monkeypatch):
    storage = SimpleNamespace(directory=tmp_path, workspace="test")
    marker = tmp_path / "test.worker-active"
    marker.write_text('{"pid": %d, "group": null}' % os.getpid())
    with pytest.raises(Diagnostic, match="WORKER_CLEANUP_UNCONFIRMED"):
        with execution_slot(storage, development=True):
            pass

    def missing(pid, signal):
        raise ProcessLookupError

    monkeypatch.setattr("orcheo.worker.os.kill", missing)
    with execution_slot(storage, development=True):
        assert marker.exists()
    assert not marker.exists()


def test_shared_background_failure_does_not_exit_worker(monkeypatch):
    from orcheo import workflow_tasks

    handlers = {}
    monkeypatch.setattr(workflow_tasks, "create_app", lambda **kw: handlers.update(kw) or kw)
    monkeypatch.setattr("orcheo.workspaces.exists", lambda storage: True)
    selected = SimpleNamespace(storage=object(), remotes=SimpleNamespace(
        refresh_background=lambda: (_ for _ in ()).throw(ValueError())
    ))
    monkeypatch.setattr("orcheo.workspaces.service_for", lambda *a, **kw: selected)
    monkeypatch.setattr("orcheo.worker.Worker", lambda *a, **kw: SimpleNamespace(
        ownership=lambda: nullcontext()
    ))
    workflow_tasks.shared_worker_app(SimpleNamespace(development=True))
    assert handlers["oauth_refresh_handler"]("test") is False


def test_shared_webhook_paths_include_workspace():
    trigger = {"id": "trg_1", "recipe": "notes", "declaration": "release",
               "kind": "webhook", "webhook": {"scheme": "workspace"}}
    result = view(trigger, "team")
    assert result["webhook"]["path"] == "/w/team/hooks/trg_1"
    assert result["webhook"]["namedPath"] == "/w/team/hooks/notes/release"
    assert view(trigger)["webhook"]["path"] == "/hooks/trg_1"


def test_managed_upgrade_refuses_multiple_workspaces(monkeypatch):
    from orcheo import deploy

    monkeypatch.setattr(deploy, "run", lambda *a, **kw: b'["default", "team"]')
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED") as exc:
        deploy.require_single_workspace(deploy.ROOT)
    assert exc.value.data["step"] == "shared-workspace-upgrade-requires-manual-coordination"
    monkeypatch.setattr(deploy, "run", lambda *a, **kw: b'["default"]')
    deploy.require_single_workspace(deploy.ROOT)


def test_shared_runtime_check_retries_only_busy_slot(monkeypatch):
    from orcheo.server_registration import check_shared_runtime

    calls = []

    def api(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise Diagnostic("WORKER_SLOT_HELD")
        return {"contractTestsPassed": True}

    monkeypatch.setattr("orcheo.server_registration.time.sleep", lambda _: None)
    assert check_shared_runtime(api)["contractTestsPassed"]
    assert len(calls) == 2


def test_key_usage_is_throttled_before_connecting():
    from orcheo.service import Service
    import threading
    from collections import OrderedDict

    calls = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, *args):
            pass

    def connect():
        calls.append(True)
        return Connection()

    service = Service.__new__(Service)
    service.storage = SimpleNamespace(connect=connect)
    service.workspace = "test"
    service.key_usage_seen = OrderedDict()
    service.key_usage_lock = threading.Lock()
    service.record_key_use("example")
    service.record_key_use("example")
    assert len(calls) == 1
