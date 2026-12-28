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
    from orcheo.triggers import ScheduleOwner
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
    legacy = ScheduleOwner(service, clock=clock)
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
