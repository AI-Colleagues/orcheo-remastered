"""Workflow delivery, scheduling and recovery at the Celery boundary."""

import os

import pytest

from orcheo.background import Publications, next_schedule
from orcheo.worker import Worker
from orcheo import workflow_tasks
from test_service import TOKEN, compatibility, environment, publish, submit
from test_triggers import Clock, schedule

needs_database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)

REDIS_PROCESS = '''
import os, sys
from orcheo import celery_app
original = celery_app.create_app
def isolated(*args, **kwargs):
    app = original(*args, **kwargs)
    app.conf.broker_transport_options = {
        **app.conf.broker_transport_options, "global_keyprefix": os.environ["TEST_PREFIX"]
    }
    return app
celery_app.create_app = isolated
from orcheo.workflow_tasks import configured_service, serve_worker, serve_beat
if sys.argv[1] == "worker":
    serve_worker(configured_service(), synthetic=True)
else:
    serve_beat()
'''


@needs_database
@pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_REDIS_URL"), reason="requires disposable Redis"
)
def test_paused_worker_recovers_interrupted_write_on_resume_without_deliveries(tmp_path):
    import json
    import subprocess
    import sys
    import time

    from cryptography.fernet import Fernet

    key = Fernet.generate_key()
    service, _, exports = environment(tmp_path, key=key)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        claimed, _ = worker.claim(run["id"])
        with service.storage.transaction(write=True, session=worker.session) as (conn, _, _):
            claimed["steps"]["save"] = {
                "step": "save", "effect": "write", "state": "dispatching",
            }
            service.update_run(conn, claimed)
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"profiles": service.profiles}))
    marker = tmp_path / "retry-observed"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "ORCHEO_DSN": os.environ["ORCHEO_TEST_DSN"],
        "ORCHEO_WORKSPACE": service.workspace,
        "ORCHEO_STATE_DIR": str(service.storage.directory),
        "ORCHEO_PAYLOAD_KEY": key.decode(),
        "ORCHEO_PROFILES": str(profiles),
        "ORCHEO_BROKER_URL": os.environ["ORCHEO_TEST_REDIS_URL"],
        "TEST_PREFIX": "test_" + service.workspace + ":",
        "TEST_MARKER": str(marker),
    }
    # Observe a real paused retry and shorten its delay for this test only.
    script = REDIS_PROCESS.replace(
        "from orcheo.workflow_tasks import",
        '''celery_app.RECOVERY_RETRY_SECONDS = 1
original_recovery = celery_app.send_recovery
def observe_recovery(app, workspace, *, countdown=0):
    if countdown:
        from pathlib import Path
        Path(os.environ["TEST_MARKER"]).touch()
    return original_recovery(app, workspace, countdown=countdown)
celery_app.send_recovery = observe_recovery
from orcheo.workflow_tasks import''',
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, "worker"], env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not marker.exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        assert service.get_run(TOKEN, run["id"])["state"] == "running"
        service.storage.pause(admin, False)
        while service.get_run(TOKEN, run["id"])["state"] == "running":
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        recovered = service.get_run(TOKEN, run["id"])
        assert recovered["state"] == "unknown"
        assert recovered["steps"][0]["state"] == "unknown"
        assert not (exports / "attempts").exists()
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@needs_database
def test_redelivery_claims_only_the_named_run_and_never_repeats_a_write(tmp_path):
    service, _, exports = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    first, _, _ = submit(service, published)
    second, _, _ = submit(service, published)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert worker.run_once(second["id"])
        assert not worker.run_once(second["id"])
        assert service.get_run(TOKEN, first["id"])["state"] == "queued"
    assert service.get_run(TOKEN, second["id"])["state"] == "succeeded"
    assert (exports / "latest.md").read_text() == "Improved search."
    with service.storage.transaction() as (conn, _, _):
        ids = conn.execute(
            "SELECT run_id FROM run_publications WHERE workspace_id=%s",
            (service.workspace,),
        ).fetchall()
    assert ids == [{"run_id": first["id"]}]


@needs_database
def test_broker_failure_leaves_intent_and_restart_republishes(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    publications = Publications(service.storage)

    def unavailable(*_):
        raise OSError("private broker failure")

    assert not publications.publish_one(unavailable)
    assert service.get_run(TOKEN, run["id"])["state"] == "queued"
    # Advance only the test's publication deadline. A publisher that crashed
    # after send can produce the same ID again after its lease expires.
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE run_publications SET next_attempt=clock_timestamp() "
            "WHERE workspace_id=%s AND run_id=%s", (service.workspace, run["id"]),
        )
    sent = []
    assert Publications(service.storage).publish_one(lambda *ids: sent.append(ids))
    assert sent == [(service.workspace, run["id"])]
    service.cancel(TOKEN, run["id"])
    assert not publications.publish_one(lambda *ids: sent.append(ids))


@needs_database
def test_scheduler_shares_the_legacy_lock_and_fires_once(tmp_path, monkeypatch):
    from orcheo.compiler import approval
    from orcheo.triggers import Scheduler
    from test_service import RECIPE

    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    reviewed = approval(service.workspace, RECIPE, published["revision"], published["planDigest"])
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    schedule(service, published, reviewed, cron="* * * * *")
    monkeypatch.setattr(workflow_tasks, "configured_service", lambda: service)
    due = next_schedule(service.storage)
    clock.moment = due
    legacy = Scheduler(service, clock=clock)
    try:
        assert legacy.leader()
        assert workflow_tasks.workflow_schedule_handler(service.storage, due) == []
    finally:
        legacy.close()
    [firing] = workflow_tasks.workflow_schedule_handler(service.storage, due)
    assert firing["outcome"] == "started"
    assert workflow_tasks.workflow_schedule_handler(service.storage, due) == []
    assert next_schedule(service.storage) > due
    with service.storage.transaction() as (conn, _, _):
        assert conn.execute(
            "SELECT run_id FROM run_publications WHERE workspace_id=%s", (service.workspace,),
        ).fetchone()["run_id"] == firing["run"]


@needs_database
def test_interrupted_target_is_unknown_and_redelivery_cannot_claim_it(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        claimed, _ = worker.claim(run["id"])
        with service.storage.transaction(write=True, session=worker.session) as (conn, _, _):
            claimed["steps"]["save"] = {"state": "dispatching", "effect": "write"}
            service.update_run(conn, claimed)
    with Worker(service, synthetic=True).ownership():
        pass  # Ownership recovery ran before any new claim.
    assert service.get_run(TOKEN, run["id"])["state"] == "unknown"
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert not worker.run_once(run["id"])


@needs_database
def test_beat_cleans_while_paused_and_publishes_after_resume(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from psycopg.types.json import Jsonb

    from orcheo import celery_app

    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    finished, _, _ = submit(service, published)
    later, _, _ = submit(service, published)
    queued, _, _ = submit(service, published)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert worker.run_once(finished["id"])
        assert worker.run_once(later["id"])
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE runs SET record=record || %s WHERE workspace_id=%s AND id=%s",
            (Jsonb({"finished": old}), service.workspace, finished["id"]),
        )
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)
    monkeypatch.setenv("ORCHEO_DSN", os.environ["ORCHEO_TEST_DSN"])
    monkeypatch.setenv("ORCHEO_WORKSPACE", service.workspace)
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(service.storage.directory))
    monkeypatch.setattr(workflow_tasks, "configured_service", lambda: service)
    clock = [0]
    monkeypatch.setattr(celery_app, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    sent = []
    monkeypatch.setattr(celery_app, "send_run", lambda app, *ids: sent.append(ids))
    app = celery_app.create_app(cleanup_handler=workflow_tasks.workflow_cleanup_handler)
    beat = celery_app.OrcheoBeat(app=app, lazy=True)
    monkeypatch.setattr(beat.signal, "wait", lambda *args, **kwargs: None)
    try:
        beat.tick()
        with service.storage.transaction() as (conn, _, _):
            record = service.run_record(conn, finished["id"])
            assert record["payloadExpired"] and "inputs" not in record
            intent = conn.execute(
                "SELECT attempts FROM run_publications WHERE workspace_id=%s AND run_id=%s",
                (service.workspace, queued["id"]),
            ).fetchone()
            assert intent == {"attempts": 0}
        assert sent == []
        assert service.get_run(TOKEN, queued["id"])["state"] == "queued"
        # A second payload becomes eligible after startup, while still paused.
        with service.storage.transaction(write=True) as (conn, _, _):
            conn.execute(
                "UPDATE runs SET record=record || %s WHERE workspace_id=%s AND id=%s",
                (Jsonb({"finished": old}), service.workspace, later["id"]),
            )
        clock[0] = 3599
        beat.tick()
        with service.storage.transaction() as (conn, _, _):
            assert "inputs" in service.run_record(conn, later["id"])
        clock[0] = 3600
        beat.tick()
        with service.storage.transaction() as (conn, _, _):
            record = service.run_record(conn, later["id"])
            assert record["payloadExpired"] and "inputs" not in record
        assert sent == []
        service.storage.pause(admin, False)
        beat.tick()
        assert sent == [(service.workspace, queued["id"])]
    finally:
        beat.close()


@needs_database
def test_beat_expires_history_after_startup_while_worker_is_idle(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from psycopg.types.json import Jsonb

    from orcheo import celery_app

    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    monkeypatch.setenv("ORCHEO_DSN", os.environ["ORCHEO_TEST_DSN"])
    monkeypatch.setenv("ORCHEO_WORKSPACE", service.workspace)
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(service.storage.directory))
    monkeypatch.setattr(workflow_tasks, "configured_service", lambda: service)
    clock = [0]
    monkeypatch.setattr(celery_app, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    calls = []

    def cleanup(storage):
        calls.append(clock[0])
        if len(calls) == 2:
            raise OSError("temporary failure")
        workflow_tasks.workflow_cleanup_handler(storage)

    app = celery_app.create_app(cleanup_handler=cleanup)
    beat = celery_app.OrcheoBeat(app=app, lazy=True)
    monkeypatch.setattr(beat.signal, "wait", lambda *args, **kwargs: None)
    worker = Worker(service, synthetic=True)
    try:
        with worker.ownership():
            assert worker.run_once(run["id"])
            beat.tick()  # Startup cleanup; the worker then remains idle.
            old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
            with service.storage.transaction(write=True) as (conn, _, _):
                conn.execute(
                    "UPDATE runs SET record=record || %s WHERE workspace_id=%s AND id=%s",
                    (Jsonb({"finished": old}), service.workspace, run["id"]),
                )
                conn.execute(
                    "UPDATE events SET created=%s WHERE workspace_id=%s", (old, service.workspace),
                )
                conn.execute(
                    "INSERT INTO firings(workspace_id,trigger_id,key,record,created) "
                    "VALUES (%s,'test','old','{}',%s)", (service.workspace, old),
                )
            clock[0] = 3599
            beat.tick()
            assert calls == [0]
            clock[0] = 3600
            beat.tick()  # Failed cleanup remains due for a bounded retry.
            clock[0] = 3629
            beat.tick()
            assert calls == [0, 3600]
            clock[0] = 3630
            beat.tick()
            assert calls == [0, 3600, 3630]
            with service.storage.transaction() as (conn, _, _):
                record = service.run_record(conn, run["id"])
                assert record["payloadExpired"] and "inputs" not in record and "outputs" not in record
                for table in ("events", "firings"):
                    assert not conn.execute(
                        f"SELECT 1 FROM {table} WHERE workspace_id=%s", (service.workspace,),
                    ).fetchone()
    finally:
        beat.close()


@needs_database
@pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_REDIS_URL"), reason="requires disposable Redis"
)
def test_real_beat_and_supervised_worker_execute_queued_and_scheduled_runs(tmp_path):
    import json
    import subprocess
    import sys
    import time
    from datetime import datetime, timedelta, timezone

    from cryptography.fernet import Fernet

    from orcheo.service import runtime_id
    from test_service import RECIPE

    key = Fernet.generate_key()
    service, _, exports = environment(tmp_path, key=key)
    service.runtime = runtime_id()
    published = publish(service)
    compatibility(service)
    manual, _, reviewed = submit(service, published)
    trigger = schedule(service, published, reviewed, cron="* * * * *")
    # Set a due time within the grace period independently of the minute
    # boundary and the time needed to start the two subprocesses.
    due = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE triggers SET record=jsonb_set(record, '{schedule,next}', to_jsonb(%s::text)) "
            "WHERE workspace_id=%s AND id=%s",
            (due, service.workspace, trigger["id"]),
        )
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"profiles": service.profiles}))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "ORCHEO_DSN": os.environ["ORCHEO_TEST_DSN"],
        "ORCHEO_WORKSPACE": service.workspace,
        "ORCHEO_STATE_DIR": str(service.storage.directory),
        "ORCHEO_PAYLOAD_KEY": key.decode(),
        "ORCHEO_PROFILES": str(profiles),
        "ORCHEO_BROKER_URL": os.environ["ORCHEO_TEST_REDIS_URL"],
        "TEST_PREFIX": "test_" + service.workspace + ":",
    }
    # Prefix all Redis keys to keep this exercise isolated from other workers.
    processes = []
    try:
        for role in ("worker", "beat"):
            processes.append(subprocess.Popen(
                [sys.executable, "-c", REDIS_PROCESS, role], env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ))
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            assert all(proc.poll() is None for proc in processes)
            firings = service.triggers.firings(TOKEN, trigger["id"])["firings"]
            started = [f for f in firings if f["outcome"] == "started" and f["run"]]
            if started and service.get_run(TOKEN, started[0]["run"])["state"] == "succeeded":
                break
            time.sleep(0.1)
        else:
            pytest.fail("Beat and worker did not complete the scheduled run")
        assert service.get_run(TOKEN, manual["id"])["state"] == "succeeded"
        assert started[0]["outcome"] == "started"
        assert (exports / "latest.md").read_text() == "Improved search."
        assert service.get_run(TOKEN, started[0]["run"])["recipe"] == RECIPE
    finally:
        for proc in processes:
            proc.terminate()
        for proc in processes:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@needs_database
@pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_REDIS_URL"), reason="requires disposable Redis"
)
def test_real_redis_workers_only_consume_their_workspace(tmp_path):
    import json
    import subprocess
    import sys
    import time

    from cryptography.fernet import Fernet
    from redis import Redis

    from orcheo.celery_app import BrokerSettings, create_app, send_run, workspace_queue
    from orcheo.core import new_id
    from orcheo.service import runtime_id

    prefix = "test_" + new_id() + ":"
    broker = os.environ["ORCHEO_TEST_REDIS_URL"]
    producer = create_app(BrokerSettings(broker))
    producer.conf.broker_transport_options = {
        **producer.conf.broker_transport_options, "global_keyprefix": prefix,
    }
    fixtures = []
    for name in ("first", "second"):
        directory = tmp_path / name
        key = Fernet.generate_key()
        service, _, exports = environment(directory, key=key)
        service.runtime = runtime_id()
        published = publish(service)
        compatibility(service)
        run, _, _ = submit(service, published)
        profiles = directory / "profiles.json"
        profiles.write_text(json.dumps({"profiles": service.profiles}))
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "ORCHEO_DSN": os.environ["ORCHEO_TEST_DSN"],
            "ORCHEO_WORKSPACE": service.workspace,
            "ORCHEO_STATE_DIR": str(service.storage.directory),
            "ORCHEO_PAYLOAD_KEY": key.decode(),
            "ORCHEO_PROFILES": str(profiles),
            "ORCHEO_BROKER_URL": broker,
            "TEST_PREFIX": prefix,
        }
        fixtures.append((service, run["id"], exports, env))

    processes = []

    def start(env):
        processes.append(subprocess.Popen(
            [sys.executable, "-c", REDIS_PROCESS, "worker"], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))

    def wait_for(service, run_id):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            assert all(proc.poll() is None for proc in processes)
            if service.get_run(TOKEN, run_id)["state"] == "succeeded":
                return
            time.sleep(0.1)
        pytest.fail("Workspace worker did not execute its run")

    first, second = fixtures
    try:
        # Send the second workspace's message first while only the first
        # worker is running. It must remain available for the second worker.
        send_run(producer, second[0].workspace, second[1])
        send_run(producer, first[0].workspace, first[1])
        start(first[3])
        wait_for(first[0], first[1])
        assert second[0].get_run(TOKEN, second[1])["state"] == "queued"
        with Redis.from_url(broker) as redis:
            assert redis.llen(prefix + workspace_queue(second[0].workspace)) == 1
        start(second[3])
        wait_for(second[0], second[1])
        for _, _, exports, _ in fixtures:
            assert (exports / "latest.md").read_text() == "Improved search."
    finally:
        for proc in processes:
            proc.terminate()
        for proc in processes:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
