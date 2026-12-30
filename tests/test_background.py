"""Synthetic transport, publication and schedule recovery checks."""

import json
import os
import socket
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.types.json import Jsonb

from orcheo.background import (
    Publications,
    ScheduleSignal,
    next_schedule,
    task_ids,
)
from orcheo.celery_app import BrokerSettings, TASK, create_app, send_run, workspace_queue
from orcheo.core import new_id
from orcheo.service import token_hash
from orcheo.storage import Storage
from orcheo.worker import Worker

needs_db = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)


def test_publish_one_propagates_other_lease_diagnostics(monkeypatch):
    from types import SimpleNamespace

    from orcheo.core import Diagnostic

    publications = Publications(SimpleNamespace(workspace="test"))

    def unverified():
        raise Diagnostic("HISTORY_UNVERIFIED")

    monkeypatch.setattr(publications, "lease", unverified)
    with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
        publications.publish_one(lambda *_: pytest.fail("must not publish"))


@pytest.fixture
def storage(tmp_path):
    if not os.environ.get("ORCHEO_TEST_DSN"):
        pytest.skip("requires disposable PostgreSQL")
    store = Storage(os.environ["ORCHEO_TEST_DSN"], "test_" + new_id(), tmp_path)
    store.initialize("operator", token_hash("synthetic"), ["execute"])
    return store


def insert_run(store, *, enqueue=True):
    run_id = "run_" + new_id()
    with store.transaction(write=True) as (conn, _, _):
        conn.execute(
            "INSERT INTO recipes(workspace_id,id) VALUES (%s,'test') ON CONFLICT DO NOTHING",
            (store.workspace,),
        )
        conn.execute(
            "INSERT INTO revisions(workspace_id,recipe,id,record) VALUES (%s,'test','rev','{}') "
            "ON CONFLICT DO NOTHING", (store.workspace,),
        )
        conn.execute(
            """INSERT INTO runs(workspace_id,id,recipe,revision,actor,request_key,record)
               VALUES (%s,%s,'test','rev','operator',%s,%s)""",
            (store.workspace, run_id, run_id, Jsonb({"id": run_id, "state": "queued"})),
        )
        if enqueue:
            from orcheo.background import enqueue as add

            add(conn, store.workspace, run_id)
    return run_id


@needs_db
def test_migrate_reports_installed_schema_version(storage, monkeypatch, capsys):
    from cryptography.fernet import Fernet

    from orcheo import cli
    from orcheo.storage import SCHEMA_VERSION

    monkeypatch.setenv("ORCHEO_DSN", os.environ["ORCHEO_TEST_DSN"])
    monkeypatch.setenv("ORCHEO_WORKSPACE", storage.workspace)
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(storage.directory))
    monkeypatch.setenv("ORCHEO_PAYLOAD_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(sys, "argv", ["orcheo", "migrate", "--json"])
    assert cli.main() == 0
    response = json.loads(capsys.readouterr().out)
    with storage.connect() as conn:
        installed = conn.execute("SELECT max(version) AS version FROM schema_migrations").fetchone()
    assert response["data"]["schemaVersion"] == installed["version"] == SCHEMA_VERSION


def test_transport_accepts_only_ids_and_fails_closed():
    app = create_app(BrokerSettings("redis://127.0.0.1:6379/0"))
    run_id = "run_" + new_id()
    assert task_ids("workspace", run_id) == ("workspace", run_id)
    for workspace, record in [("secret@example.com", run_id), ("workspace", "payload")]:
        with pytest.raises(ValueError):
            app.tasks[TASK].run(workspace, record)
    with pytest.raises(RuntimeError, match="not enabled"):
        app.tasks[TASK].run("workspace", run_id)
    assert app.conf.task_acks_late and app.conf.task_reject_on_worker_lost
    assert app.conf.task_ignore_result and app.conf.worker_prefetch_multiplier == 1
    assert app.amqp.router.route({}, TASK, ["workspace", run_id], {})["queue"].name == workspace_queue("workspace")
    assert workspace_queue("workspace") != workspace_queue("Workspace")
    with pytest.raises(ValueError):
        workspace_queue("invalid workspace")
    with pytest.raises(ValueError) as error:
        BrokerSettings.from_env({"ORCHEO_BROKER_URL": "bad://private-password"})
    assert "private-password" not in str(error.value)
    assert "private-password" not in repr(BrokerSettings("redis://:private-password@host/0"))


@needs_db
def test_outage_crash_and_duplicate_publications(storage):
    run_id = insert_run(storage, enqueue=False)
    publications = Publications(storage)
    assert publications.reconcile() == 1
    assert publications.reconcile() == 0
    sent = []

    def lost_ack(workspace, record):
        sent.append((workspace, record))
        raise ConnectionError("private broker details")

    assert not publications.publish_one(lost_ack)
    assert sent == [(storage.workspace, run_id)]
    assert publications.lease() is None
    with storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE run_publications SET next_attempt=clock_timestamp() WHERE workspace_id=%s",
            (storage.workspace,),
        )
    lease = publications.lease()
    assert lease[0] == run_id
    # A publisher dies after sending, before recording the acknowledgment.
    with storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE run_publications SET lease_until=clock_timestamp() WHERE workspace_id=%s",
            (storage.workspace,),
        )
    assert publications.publish_one(lambda *ids: sent.append(ids))
    assert sent[0] == sent[1]
    # Even a successful publish is retried if the broker subsequently loses it.
    with storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE run_publications SET next_attempt=clock_timestamp() WHERE workspace_id=%s",
            (storage.workspace,),
        )
    assert publications.publish_one(lambda *ids: sent.append(ids))
    # A stale completion cannot overwrite a newer lease.
    publications.complete(lease, sent=False)
    assert publications.lease() is None


@needs_db
def test_specific_claim_deduplicates_without_executing(storage, tmp_path):
    from orcheo.service import Service
    from cryptography.fernet import Fernet

    # Minimal records suffice because access is denied before execution.
    first, second = insert_run(storage), insert_run(storage)
    service = Service(storage, Fernet.generate_key())
    with storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE runs SET record=record || %s WHERE workspace_id=%s",
            (Jsonb({"recipe": "test", "revision": "rev", "actor": "missing",
                    "steps": {}, "diagnostics": [], "order": []}), storage.workspace),
        )
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        claimed, _ = worker.claim(second)
        assert claimed["id"] == second and claimed["state"] == "failed"
        assert worker.claim(second) is None
        with storage.transaction() as (conn, _, _):
            assert conn.execute(
                "SELECT record->>'state' AS state FROM runs WHERE workspace_id=%s AND id=%s",
                (storage.workspace, first),
            ).fetchone()["state"] == "queued"
            assert conn.execute(
                "SELECT 1 FROM run_publications WHERE workspace_id=%s AND run_id=%s",
                (storage.workspace, second),
            ).fetchone() is None


@needs_db
def test_schedule_notification_commit_restart_and_rescan(storage):
    signal = ScheduleSignal(storage, max_wait=0.1)
    signal.listen()
    due = datetime.now(timezone.utc) + timedelta(minutes=5)
    record = {"kind": "schedule", "state": "active", "schedule": {"next": due.isoformat()}}
    try:
        assert next_schedule(storage) is None
        with storage.transaction(write=True) as (conn, _, _):
            conn.execute(
                "INSERT INTO triggers(workspace_id,id,record) VALUES (%s,'trigger',%s)",
                (storage.workspace, Jsonb(record)),
            )
        notification = list(signal.conn.notifies(timeout=2, stop_after=1))
        assert len(notification) == 1 and notification[0].payload == ""
        assert next_schedule(storage) == due
        signal.close()
        # The listener is disconnected while a change commits.
        earlier = due - timedelta(minutes=2)
        record["schedule"]["next"] = earlier.isoformat()
        with storage.transaction(write=True) as (conn, _, _):
            conn.execute(
                "UPDATE triggers SET record=%s WHERE workspace_id=%s AND id='trigger'",
                (Jsonb(record), storage.workspace),
            )
        signal.listen()
        assert next_schedule(storage) == earlier
        start = time.monotonic()
        signal.wait(earlier)
        assert time.monotonic() - start < 1
        record["state"] = "paused"
        with storage.transaction(write=True) as (conn, _, _):
            conn.execute(
                "UPDATE triggers SET record=%s WHERE workspace_id=%s AND id='trigger'",
                (Jsonb(record), storage.workspace),
            )
        assert next_schedule(storage) is None
    finally:
        signal.close()


needs_redis = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_REDIS_URL"), reason="requires disposable Redis"
)


def isolated_redis_app():
    app = create_app(BrokerSettings(os.environ["ORCHEO_TEST_REDIS_URL"]))
    # Isolate all broker keys from other test and application queues.
    app.conf.broker_transport_options = {
        **app.conf.broker_transport_options, "global_keyprefix": "test_" + new_id() + ":"
    }
    return app


@needs_redis
def test_redis_message_contains_only_ids():
    app = isolated_redis_app()
    workspace, run_id = "test_" + new_id(), "run_" + new_id()
    send_run(app, workspace, run_id)
    with app.connection_for_read() as conn:
        with conn.SimpleQueue(workspace_queue(workspace)) as queue:
            message = queue.get(block=False)
            try:
                assert message.payload == [[workspace, run_id], {}, {"callbacks": None,
                    "errbacks": None, "chain": None, "chord": None}]
                assert message.headers["task"] == TASK
            finally:
                message.ack()
            queue.close()


@needs_db
@needs_redis
def test_publisher_recovers_from_unavailable_redis(storage):
    run_id = insert_run(storage)
    publications = Publications(storage)
    healthy = isolated_redis_app()
    # Reserve a loopback port without listening, so no other service can use it.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        port = unavailable.getsockname()[1]
        offline = create_app(BrokerSettings(f"redis://127.0.0.1:{port}/0"))
        assert not publications.publish_one(lambda *ids: send_run(offline, *ids))
    assert publications.lease() is None
    with storage.transaction(write=True) as (conn, _, _):
        row = conn.execute(
            "SELECT attempts FROM run_publications WHERE workspace_id=%s AND run_id=%s",
            (storage.workspace, run_id),
        ).fetchone()
        assert row["attempts"] == 1
        conn.execute(
            "UPDATE run_publications SET next_attempt=clock_timestamp() WHERE workspace_id=%s",
            (storage.workspace,),
        )
    assert publications.publish_one(lambda *ids: send_run(healthy, *ids))
    with healthy.connection_for_read() as conn:
        with conn.SimpleQueue(workspace_queue(storage.workspace)) as queue:
            message = queue.get(block=False)
            try:
                assert message.payload[0] == [storage.workspace, run_id]
                assert message.headers["task"] == TASK
            finally:
                message.ack()


def test_handler_results_and_errors_do_not_reach_celery():
    run_id = "run_" + new_id()
    app = create_app(
        BrokerSettings("redis://127.0.0.1:6379/0"),
        run_handler=lambda *_: {"secret": "private"},
    )
    assert app.tasks[TASK].run("workspace", run_id) is None

    def fail(*_):
        raise ValueError("private provider details")

    app = create_app(BrokerSettings("redis://127.0.0.1:6379/0"), run_handler=fail)
    with pytest.raises(RuntimeError, match="Run dispatch failed") as error:
        app.tasks[TASK].run("workspace", run_id)
    assert error.value.__suppress_context__
    assert "private" not in str(error.value)


def test_maintenance_and_broker_logs_are_safe():
    import logging

    from orcheo.celery_app import BrokerLogFormatter, MAINTENANCE_TASK

    settings = BrokerSettings("redis://private-user:private-password@localhost:6379/0")
    seen = []
    app = create_app(settings, maintenance_handler=lambda workspace: seen.append(workspace))
    assert app.tasks[MAINTENANCE_TASK].run("workspace") is None
    assert seen == ["workspace"]
    with pytest.raises(ValueError):
        app.tasks[MAINTENANCE_TASK].run("private@example.com")
    disabled = create_app(settings)
    with pytest.raises(RuntimeError, match="not enabled"):
        disabled.tasks[MAINTENANCE_TASK].run("workspace")
    try:
        raise ValueError("private-password")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "celery", logging.WARNING, "", 0,
            "failed redis://private-user:private-password@localhost:6379/0 private-password",
            (), sys.exc_info(),
        )
    output = BrokerLogFormatter(settings).format(record)
    assert "private-user" not in output and "private-password" not in output


@needs_db
def test_publications_wake_and_wait_for_lease_or_resume(storage):
    signal = ScheduleSignal(storage)
    signal.listen()
    publications = Publications(storage)
    try:
        assert publications.next_due() is None
        run_id = insert_run(storage)
        notices = list(signal.conn.notifies(timeout=2, stop_after=1))
        assert len(notices) == 1 and notices[0].payload == ""
        assert publications.next_due() <= datetime.now(timezone.utc)
        lease = publications.lease()
        assert lease[0] == run_id
        assert publications.next_due() > datetime.now(timezone.utc)
        publications.complete(lease, sent=True)
        storage.pause(lambda _: "operator", True)
        assert publications.next_due() is None
        storage.pause(lambda _: "operator", False)
        assert publications.next_due() > datetime.now(timezone.utc)
    finally:
        signal.close()


@needs_db
def test_idle_beat_does_not_repeat_backfill_or_maintenance_on_broker_failure(storage, monkeypatch):
    from orcheo import celery_app

    monkeypatch.setenv("ORCHEO_DSN", os.environ["ORCHEO_TEST_DSN"])
    monkeypatch.setenv("ORCHEO_WORKSPACE", storage.workspace)
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(storage.directory))
    app = create_app(
        BrokerSettings("redis://127.0.0.1:6379/0"), maintenance_interval=3600
    )
    beat = celery_app.OrcheoBeat(app=app, lazy=True)
    calls = []

    def unavailable(*_):
        calls.append("maintenance")
        raise OSError("private broker details")

    monkeypatch.setattr(celery_app, "send_maintenance", unavailable)
    original = beat.publications.reconcile

    def reconcile():
        calls.append("reconcile")
        return original()

    monkeypatch.setattr(beat.publications, "reconcile", reconcile)
    waits = []
    monkeypatch.setattr(beat.signal, "wait", lambda when: waits.append(when))
    try:
        beat.tick()
        beat.tick()
        assert calls == ["reconcile", "maintenance"]
        assert len(waits) == 2
        assert 25 < (waits[0] - datetime.now(timezone.utc)).total_seconds() <= 30
    finally:
        beat.close()


@needs_db
def test_beat_uses_due_callback_after_restart(storage, monkeypatch):
    from orcheo.celery_app import OrcheoBeat

    monkeypatch.setenv("ORCHEO_DSN", os.environ["ORCHEO_TEST_DSN"])
    monkeypatch.setenv("ORCHEO_WORKSPACE", storage.workspace)
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(storage.directory))
    now = datetime.now(timezone.utc)
    due = [now - timedelta(seconds=1)]
    fired = []

    def handle(store, moment):
        fired.append(store.workspace)
        due[0] = moment + timedelta(minutes=5)

    app = create_app(
        BrokerSettings("redis://127.0.0.1:6379/0"),
        schedule_handler=handle, next_due=lambda _: due[0],
    )
    beat = OrcheoBeat(app=app, lazy=True)
    waits = []
    monkeypatch.setattr(beat.signal, "wait", lambda when, **kw: waits.append((when, kw)))
    try:
        assert beat.tick() == 0
        assert fired == [storage.workspace]
        assert len(waits) == 1
        assert timedelta(seconds=25) < waits[0][0] - now <= timedelta(seconds=31)
        # A busy leader or a failed firing can leave a schedule overdue.
        # The next tick waits for a signal or bounded retry instead of spinning.
        due[0] = now - timedelta(seconds=1)
        app.orcheo_schedule_handler = lambda *_: None
        assert beat.tick() == 0
        assert timedelta(seconds=1) < waits[-1][0] - now <= timedelta(seconds=3)
    finally:
        beat.close()
