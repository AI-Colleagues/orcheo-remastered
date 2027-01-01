"""Regression checks for shared workspace lifecycle operations."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
import os
import threading
from types import SimpleNamespace

from cryptography.fernet import Fernet
import pytest

from orcheo import celery_app, shared_beat
from orcheo.core import Diagnostic
from orcheo.workspace_router import NoRoom, WorkspaceRouter
from orcheo.worker import Worker, execution_slot
from orcheo.triggers import view
from test_service import TOKEN, compatibility, environment, publish, submit


def fake_router(existing, built):
    """A router whose lookups and workspace APIs need no database."""
    @asynccontextmanager
    async def lifespan(app):
        yield

    def build(workspace):
        built.append(workspace)
        return SimpleNamespace(application=lambda: object(), lifespan=lifespan, close=lambda: None)

    router = WorkspaceRouter(None, None, None)
    router.existing, router.build = existing, build
    return router


def test_slow_unknown_workspace_does_not_block_cached_workspace():
    async def scenario():
        started, release = threading.Event(), threading.Event()

        def existing(ids):
            if "missing" in ids:
                started.set()
                release.wait(5)
            return {id for id in ids if id != "missing"}

        router = fake_router(existing, [])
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


def test_unknown_workspaces_never_take_room_in_the_cache(monkeypatch):
    monkeypatch.setattr("orcheo.workspace_router.MAX_CACHED", 2)

    async def scenario():
        started, release = threading.Event(), threading.Event()
        lookups, built = [], []

        def existing(ids):
            lookups.append(len(ids))
            if any(id.startswith("fake") for id in ids):
                started.set()
                release.wait(5)
            return {id for id in ids if id.startswith("real")}

        router = fake_router(existing, built)
        cached = await router.acquire("real0")
        cached.users -= 1
        flood = [asyncio.create_task(router.acquire(f"fake{i}")) for i in range(50)]
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert list(router.entries) == ["real0"] and not router.pending
            # A workspace that isn't cached waits for its turn, and is found.
            late = asyncio.create_task(router.acquire("real1"))
            await asyncio.sleep(0)
        finally:
            release.set()
        assert await asyncio.gather(*flood) == [None] * 50
        assert await asyncio.wait_for(late, 2) is not None
        assert built == ["real0", "real1"] and list(router.entries) == ["real0", "real1"]
        # One lookup at a time, however many IDs arrived.
        assert lookups == [1, 50, 1]
        await router.shutdown()

    asyncio.run(scenario())


def test_a_cache_of_busy_workspaces_is_refused_as_busy(monkeypatch):
    monkeypatch.setattr("orcheo.workspace_router.MAX_CACHED", 1)

    async def scenario():
        router = fake_router(set, [])
        busy = await router.acquire("first")
        sent = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)

        path = "/w/second/workspace"
        await router({"type": "http", "method": "GET", "path": path,
                      "raw_path": path.encode()}, receive, send)
        assert sent[0]["status"] == 503
        assert b"SERVICE_BUSY" in sent[1]["body"]
        with pytest.raises(NoRoom):
            await router.acquire("second")
        # Once the first is idle, the second takes its place.
        busy.users -= 1
        assert await router.acquire("second") is not None
        assert list(router.entries) == ["second"]
        await router.shutdown()

    asyncio.run(scenario())


def test_a_failed_lookup_reaches_every_caller_and_is_retried():
    async def scenario():
        failing = True

        def existing(ids):
            if failing:
                raise OSError("database unavailable")
            return set(ids)

        router = fake_router(existing, [])
        results = await asyncio.gather(
            router.acquire("one"), router.acquire("two"), return_exceptions=True
        )
        assert [type(result) for result in results] == [OSError, OSError]
        failing = False
        assert await router.acquire("one") is not None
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


def shared_handlers(monkeypatch, **worker):
    """The shared worker's task handlers, with no database or execution slot."""
    from orcheo import workflow_tasks

    handlers = {}
    monkeypatch.setattr(workflow_tasks, "create_app", lambda **kw: handlers.update(kw) or kw)
    monkeypatch.setattr("orcheo.workspaces.exists", lambda storage: True)
    selected = SimpleNamespace(storage=object(), remotes=SimpleNamespace(
        refresh_background=lambda: (_ for _ in ()).throw(ValueError())
    ))
    monkeypatch.setattr("orcheo.workspaces.service_for", lambda *a, **kw: selected)
    stub = SimpleNamespace(**{"ownership": nullcontext, "recovered": True, **worker})
    monkeypatch.setattr("orcheo.worker.Worker", lambda *a, **kw: stub)
    workflow_tasks.shared_worker_app(SimpleNamespace(development=True))
    return handlers


def failing(code):
    def fail(*args):
        raise Diagnostic(code)

    return fail


def test_shared_background_failure_does_not_exit_worker(monkeypatch):
    assert shared_handlers(monkeypatch)["oauth_refresh_handler"]("test") is False


@pytest.mark.parametrize("code", ["WORKSPACE_PAUSED", "HISTORY_STATE_UNREADABLE"])
def test_a_workspace_that_cannot_run_does_not_stop_the_shared_worker(monkeypatch, code):
    handlers = shared_handlers(monkeypatch, run_once=failing(code))
    assert handlers["run_handler"]("test", "run") is True


@pytest.mark.parametrize("worker", [
    {"recovered": False},  # Paused: ownership succeeds, but recovery waits.
    {"ownership": failing("HISTORY_UNVERIFIED")},
    {"ownership": failing("HISTORY_STATE_UNREADABLE")},
])
def test_shared_recovery_queues_no_retry_of_its_own(monkeypatch, worker):
    # False would make the task queue itself again, on top of Beat's next scan.
    assert shared_handlers(monkeypatch, **worker)["recovery_handler"]("test") is True


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_beat_alone_retries_the_recovery_of_a_paused_workspace(tmp_path, monkeypatch):
    from orcheo import workflow_tasks

    key = Fernet.generate_key().decode()
    service, _, _ = environment(tmp_path, key=key)
    compatibility(service)
    run, _, _ = submit(service, publish(service))
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert worker.claim(run["id"])[0]["state"] == "running"  # never finished

    def pause(paused):
        service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), paused)

    pause(True)
    monkeypatch.setenv("ORCHEO_DSN", service.storage.dsn)
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(service.storage.directory))
    monkeypatch.setenv("ORCHEO_PAYLOAD_KEY", key)
    monkeypatch.delenv("ORCHEO_PROFILES", raising=False)
    sent = []
    for module in (celery_app, shared_beat):
        monkeypatch.setattr(module, "send_recovery",
                            lambda app, workspace, **options: sent.append(workspace))
    # The database is shared with other tests, so Beat does nothing else here.
    for name in ("send_run", "send_maintenance", "send_oauth_refresh", "send_mail_poll"):
        monkeypatch.setattr(shared_beat, name, lambda *args: None)
    monkeypatch.setattr(shared_beat, "Publications", lambda storage: SimpleNamespace(
        reconcile=lambda: 0, next_due=lambda: None))
    app = workflow_tasks.shared_worker_app(SimpleNamespace(development=True), synthetic=True)
    beat = shared_beat.SharedBeat(app, lazy=True)
    recover = app.tasks[celery_app.RECOVER_TASK]

    for scan in (1, 2):
        beat.reconcile_at = 0
        beat.tick()
        recover(service.workspace)
        # One message for each scan, from Beat, and none from the task.
        assert sent.count(service.workspace) == scan
    pause(False)
    recover(service.workspace)
    assert service.get_run(TOKEN, run["id"])["state"] == "failed"


def test_other_run_failures_still_stop_the_shared_worker(monkeypatch):
    handlers = shared_handlers(monkeypatch, run_once=failing("WORKER_OPERATIONAL_FAILURE"))
    with pytest.raises(SystemExit):
        handlers["run_handler"]("test", "run")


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
