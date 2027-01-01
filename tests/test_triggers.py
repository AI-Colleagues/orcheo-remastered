"""Schedules and webhooks.

Set ORCHEO_TEST_DSN to a disposable database, as for the service tests.
"""

import hashlib
import hmac
import http.client
import json
import os
import threading
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from psycopg.types.json import Jsonb

from orcheo.api import create_server
from orcheo.compiler import approval
from orcheo.core import Diagnostic, new_id
from orcheo.service import MCPToken
from orcheo.worker import Worker
from orcheo.triggers import Cron, evaluate, resolve_pointer
from console_page import needs_node, run_page
from test_service import (
    INPUTS,
    RECIPE,
    SOURCE,
    TOKEN,
    compatibility,
    environment,
    fixtures,
    publish,
    submit,
    work,
)

needs_database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)
UTC = timezone.utc
AMSTERDAM = ZoneInfo("Europe/Amsterdam")


def at(text):
    return datetime.fromisoformat(text).astimezone(UTC)


def test_cron_fields_and_day_matching():
    cron = Cron("*/15 9-17 * * mon-fri")
    assert cron.minutes == [0, 15, 30, 45] and cron.hours == list(range(9, 18))
    # Friday 17:45 is followed by Monday 09:00.
    assert cron.next_after(at("2026-12-18T17:45:00+00:00"), UTC) == at(
        "2026-12-21T09:00:00+00:00"
    )
    # Both day fields restricted: either matches.
    either = Cron("0 0 1 * sun")
    assert either.next_after(at("2026-12-01T00:00:00+00:00"), UTC) == at(
        "2026-12-06T00:00:00+00:00"
    )
    assert Cron("0 0 * * 7").weekdays == {0}

    def days(expression):
        cron = Cron(expression)
        return [n for n in range(1, 15) if cron.matches(date(2027, 1, n))]

    assert days("0 0 1 * sun") == [1, 3, 10]
    # A day field that starts with `*` isn't restricted, even with a step, so
    # both fields must match. 1 January 2027 is a Friday.
    assert days("0 9 */2 * mon-fri") == [1, 5, 7, 11, 13]
    assert days("0 0 */2 * *") == [1, 3, 5, 7, 9, 11, 13]
    assert days("0 0 * * */2") == [2, 3, 5, 7, 9, 10, 12, 14]
    assert days("0 0 */2 * */2") == [3, 5, 7, 9]
    assert Cron("0 12 1 jan,jul *").next_after(at("2026-02-01T00:00:00+00:00"), UTC) == at(
        "2026-07-01T12:00:00+00:00"
    )
    for bad in ("* * * *", "60 * * * *", "* * 0 * *", "5-1 * * * *", "*/0 * * * *", 5):
        with pytest.raises(Diagnostic, match="INVALID_SCHEDULE"):
            Cron(bad)
    with pytest.raises(Diagnostic, match="INVALID_SCHEDULE"):
        Cron("0 0 30 feb *").next_after(at("2026-01-01T00:00:00+00:00"), UTC)


def test_skipped_local_times_are_not_fired_and_repeated_ones_fire_once():
    daily = Cron("30 2 * * *")
    # Clocks go forward at 02:00 on 29 March 2026: 02:30 doesn't exist.
    before_spring = at("2026-03-28T03:00:00+01:00")
    assert daily.next_after(before_spring, AMSTERDAM) == at("2026-03-30T02:30:00+02:00")
    # Clocks go back at 03:00 on 25 October 2026: 02:30 happens twice.
    first = daily.next_after(at("2026-10-25T00:00:00+02:00"), AMSTERDAM)
    assert first == at("2026-10-25T02:30:00+02:00")
    assert daily.next_after(first, AMSTERDAM) == at("2026-10-26T02:30:00+01:00")
    hourly = Cron("0 * * * *")
    # Hourly firings skip the repeated hour rather than firing 02:00 twice.
    assert hourly.next_after(at("2026-10-25T02:00:00+02:00"), AMSTERDAM) == at(
        "2026-10-25T03:00:00+01:00"
    )


def test_pointers_and_conditions():
    delivery = {"action": "published", "repository": {"name": "widget", "a/b": [1]}}
    assert resolve_pointer(delivery, "/repository/name") == "widget"
    assert resolve_pointer(delivery, "/repository/a~1b/0") == 1
    with pytest.raises(KeyError):
        resolve_pointer(delivery, "/missing")
    webhook = {
        "inputs": {"repo": "/repository/name"},
        "conditions": {"/action": "published", "/draft": False},
    }
    matched, conditions, inputs, problem = evaluate(webhook, {"owner": "acme"}, delivery)
    assert not matched and inputs == {"owner": "acme", "repo": "widget"}
    assert [item["matched"] for item in conditions] == [True, False]
    assert problem is None


class Clock:
    def __init__(self, text):
        self.moment = at(text)

    def __call__(self):
        return self.moment


def setup(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    reviewed = approval(
        service.workspace, RECIPE, published["revision"], published["planDigest"]
    )
    return service, published, reviewed


def schedule(service, published, reviewed, cron="0 9 * * *", zone="UTC", **extra):
    return service.triggers.create(
        TOKEN,
        {
            "recipe": RECIPE,
            "revision": published["revision"],
            "approval": reviewed,
            "inputs": INPUTS,
            "schedule": {"cron": cron, "timezone": zone},
            **extra,
        },
    )


def events(service):
    return [
        event for event in service.list_events(TOKEN)["events"] if event["type"] == "trigger.paused"
    ]


@needs_database
def test_a_schedule_fires_its_revision_once_per_due_time(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    with pytest.raises(Diagnostic, match="WRITE_APPROVAL_REQUIRED"):
        schedule(service, published, None)
    other = dict(reviewed, planDigest="0" * 64)
    with pytest.raises(Diagnostic, match="WRITE_APPROVAL_REQUIRED"):
        schedule(service, published, other)
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        schedule(service, published, reviewed, inputs={"owner": "acme"})
    trigger = schedule(service, published, reviewed)
    assert trigger["schedule"]["next"] == "2026-12-21T09:00:00+00:00"
    assert trigger["owner"] == "operator" and trigger["writes"] == ["save"]
    assert "secret" not in json.dumps(trigger)

    assert service.triggers.fire_due(at("2026-12-21T08:59:00+00:00")) == []
    clock.moment = at("2026-12-21T09:00:02+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    assert firing["outcome"] == "started" and firing["due"] == "2026-12-21T09:00:00+00:00"
    run = service.get_run(TOKEN, firing["run"])
    assert run["trigger"] == trigger["id"] and run["state"] == "queued"
    # A second scheduler, or a restarted one, finds nothing more to fire.
    assert service.triggers.fire_due(clock.moment) == []
    assert service.triggers.get(TOKEN, trigger["id"])["schedule"]["next"] == (
        "2026-12-22T09:00:00+00:00"
    )

    # The next due time is skipped while that run is unfinished.
    clock.moment = at("2026-12-22T09:00:10+00:00")
    [skipped] = service.triggers.fire_due(clock.moment)
    assert (skipped["outcome"], skipped["code"]) == ("skipped", "PREVIOUS_RUN_UNFINISHED")
    work(service)
    assert service.get_run(TOKEN, firing["run"])["state"] == "succeeded"

    # A firing found long after its due time, as after downtime, is missed.
    clock.moment = at("2026-12-24T12:00:00+00:00")
    [missed] = service.triggers.fire_due(clock.moment)
    assert (missed["outcome"], missed["code"], missed["due"]) == (
        "skipped",
        "MISSED",
        "2026-12-23T09:00:00+00:00",
    )
    assert service.triggers.get(TOKEN, trigger["id"])["schedule"]["next"] == (
        "2026-12-25T09:00:00+00:00"
    )

    # While execution is paused, a due firing is skipped.
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)
    clock.moment = at("2026-12-25T09:00:01+00:00")
    [paused] = service.triggers.fire_due(clock.moment)
    assert (paused["outcome"], paused["code"]) == ("skipped", "WORKSPACE_PAUSED")
    service.storage.pause(admin, False)

    listed = service.triggers.firings(TOKEN, trigger["id"])["firings"]
    assert [item["outcome"] for item in listed] == [
        "skipped",
        "skipped",
        "skipped",
        "started",
    ]
    page = service.triggers.firings(TOKEN, trigger["id"], limit=2)
    assert len(page["firings"]) == 2 and page["next"]
    rest = service.triggers.firings(TOKEN, trigger["id"], before=page["next"])
    assert len(rest["firings"]) == 2


@needs_database
def test_failures_pause_a_trigger_and_cancellations_do_not(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = schedule(service, published, reviewed, cron="* * * * *")
    clock.moment = at("2026-12-21T08:01:00+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    service.cancel(TOKEN, firing["run"])
    assert service.triggers.get(TOKEN, trigger["id"])["state"] == "active"
    assert events(service) == []

    service.triggers.update(
        TOKEN, trigger["id"], {"inputs": {"owner": "acme", "repo": "empty"}}
    )
    clock.moment = at("2026-12-21T08:02:00+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    work(service)
    assert service.get_run(TOKEN, firing["run"])["state"] == "failed"
    paused = service.triggers.get(TOKEN, trigger["id"])
    assert paused["state"] == "paused" and paused["pausedReason"]
    [event] = events(service)
    assert event["trigger"] == trigger["id"] and event["run"] == firing["run"]
    assert event["code"] == paused["pausedReason"]
    # A paused schedule doesn't fire.
    clock.moment = at("2026-12-21T08:03:00+00:00")
    assert service.triggers.fire_due(clock.moment) == []

    # Resuming needs execute access, and missed firings aren't made up.
    reader = "reader-token-" + new_id()
    service.change_grant(TOKEN, "reader", ["read"], reader)
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.triggers.update(reader, trigger["id"], {"paused": False})
    clock.moment = at("2026-12-21T09:30:20+00:00")
    resumed = service.triggers.update(
        TOKEN, trigger["id"], {"paused": False, "inputs": INPUTS}
    )
    assert resumed["state"] == "active" and "pausedReason" not in resumed
    assert resumed["schedule"]["next"] == "2026-12-21T09:31:00+00:00"

    # Pausing by hand records no event.
    service.triggers.update(TOKEN, trigger["id"], {"paused": True})
    assert service.triggers.get(TOKEN, trigger["id"])["pausedReason"] == (
        "PAUSED_BY_CALLER"
    )
    assert len(events(service)) == 1


@needs_database
def test_an_owner_without_execute_access_pauses_the_trigger(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    runner = "runner-token-" + new_id()
    service.change_grant(TOKEN, "runner", ["read", "execute"], runner)
    trigger = service.triggers.create(
        runner,
        {
            "recipe": RECIPE,
            "revision": published["revision"],
            "approval": reviewed,
            "inputs": INPUTS,
            "schedule": {"cron": "* * * * *", "timezone": "Europe/Amsterdam"},
        },
    )
    assert trigger["owner"] == "runner"
    service.change_grant(TOKEN, "runner", ["read"])
    clock.moment = at("2026-12-21T08:01:00+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    assert (firing["outcome"], firing["code"]) == ("refused", "ACCESS_REVOKED")
    assert service.triggers.get(TOKEN, trigger["id"])["pausedReason"] == "ACCESS_REVOKED"
    [event] = events(service)
    assert event["code"] == "ACCESS_REVOKED" and event["run"] is None


@needs_database
def test_repointing_needs_the_new_revisions_approval(tmp_path):
    service, published, reviewed = setup(tmp_path)
    service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = schedule(service, published, reviewed)
    data = fixtures(published["lock"])
    data["success.json"]["steps"]["save"]["expectArgs"]["path"] = "/exports/release.md"
    revised = publish(
        service,
        SOURCE.replace("/exports/latest.md", "/exports/release.md"),
        published["revision"],
        published["lock"],
        data,
        accepted=False,
    )
    # Publishing a new revision never moves the trigger.
    assert service.triggers.get(TOKEN, trigger["id"])["revision"] == published["revision"]
    with pytest.raises(Diagnostic, match="WRITE_APPROVAL_REQUIRED"):
        service.triggers.update(
            TOKEN, trigger["id"], {"revision": revised["revision"], "approval": reviewed}
        )
    with pytest.raises(Diagnostic, match="INVALID_REQUEST"):
        service.triggers.update(TOKEN, trigger["id"], {"approval": reviewed})
    service.triggers.update(TOKEN, trigger["id"], {"paused": True})
    runner = "runner-token-" + new_id()
    service.change_grant(TOKEN, "runner", ["read", "execute"], runner)
    moved = service.triggers.update(
        runner,
        trigger["id"],
        {
            "revision": revised["revision"],
            "approval": approval(
                service.workspace, RECIPE, revised["revision"], revised["planDigest"]
            ),
        },
    )
    assert moved["revision"] == revised["revision"]
    assert moved["owner"] == "runner" and moved["state"] == "active"
    assert service.triggers.delete(TOKEN, trigger["id"]) == {"deleted": trigger["id"]}
    with pytest.raises(Diagnostic, match="TRIGGER_NOT_FOUND"):
        service.triggers.get(TOKEN, trigger["id"])


@needs_database
def test_changing_what_a_trigger_runs_makes_the_caller_its_owner(tmp_path):
    service, published, reviewed = setup(tmp_path)
    service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = schedule(service, published, reviewed)
    owner = trigger["owner"]
    runner = "runner-token-" + new_id()
    service.change_grant(TOKEN, "runner", ["read", "execute"], runner)
    # Pausing and resuming leave the owner as it was.
    service.triggers.update(runner, trigger["id"], {"paused": True})
    resumed = service.triggers.update(runner, trigger["id"], {"paused": False})
    assert resumed["owner"] == owner
    # Firings act as the owner, so changing their inputs or schedule makes
    # the caller the owner instead of running the change as someone else.
    changed = service.triggers.update(runner, trigger["id"], {"inputs": INPUTS})
    assert changed["owner"] == "runner"
    rescheduled = service.triggers.update(
        TOKEN, trigger["id"], {"schedule": {"cron": "0 10 * * *", "timezone": "UTC"}}
    )
    assert rescheduled["owner"] == owner


@needs_database
def test_acknowledging_a_loss_pauses_every_trigger(tmp_path):
    service, published, reviewed = setup(tmp_path)
    service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    first = schedule(service, published, reviewed)
    second = schedule(service, published, reviewed, cron="0 10 * * *")
    service.triggers.update(TOKEN, second["id"], {"paused": True})
    with service.storage.transaction() as (conn, _, _):
        old_head = service.storage.db_head(conn)
    third = schedule(service, published, reviewed, cron="0 11 * * *")
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
            (Jsonb(old_head), service.workspace),
        )
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.acknowledge_loss(admin, "restored for the trigger test")
    service.storage.pause(admin, False)
    states = {
        item["id"]: (item["state"], item.get("pausedReason"))
        for item in service.triggers.list(TOKEN)["triggers"]
    }
    assert states == {
        first["id"]: ("paused", "HISTORY_LOSS"),
        second["id"]: ("paused", "PAUSED_BY_CALLER"),
        third["id"]: ("paused", "HISTORY_LOSS"),
    }
    assert sorted(event["trigger"] for event in events(service)) == sorted(
        [first["id"], third["id"]]
    )


@needs_database
def test_firings_are_kept_thirty_days(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = schedule(service, published, reviewed, cron="* * * * *")
    for minute in (1, 2):
        clock.moment = at(f"2026-12-21T08:0{minute}:00+00:00")
        service.triggers.fire_due(clock.moment)
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE firings SET created = created - interval '31 days' WHERE workspace_id=%s AND key=%s",
            (service.workspace, "at:2026-12-21T08:01:00+00:00"),
        )
    service.expire_payloads()
    assert [
        item["key"] for item in service.triggers.firings(TOKEN, trigger["id"])["firings"]
    ] == ["at:2026-12-21T08:02:00+00:00"]


GITHUB = {
    "scheme": "hmac",
    "signatureHeader": "X-Hub-Signature-256",
    "signaturePrefix": "sha256=",
    "deliveryHeader": "X-GitHub-Delivery",
    "inputs": {"repo": "/repository/name"},
    "conditions": {"/action": "published"},
}


def webhook(service, published, reviewed, config=GITHUB, token=TOKEN, **extra):
    return service.triggers.create(
        token,
        {
            "recipe": RECIPE,
            "revision": published["revision"],
            "approval": reviewed,
            "inputs": {"owner": "acme"},
            "webhook": config,
            **extra,
        },
    )


@pytest.fixture
def hooks(tmp_path):
    service, published, reviewed = setup(tmp_path)
    server = create_server(service, port=0, synthetic=True)
    server.api.scheduling = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield service, published, reviewed, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def deliver(server, trigger_id, payload, secret=None, delivery=None, headers=None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    sent = {"Content-Type": "application/json", **(headers or {})}
    if secret is not None:
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        sent["X-Hub-Signature-256"] = "sha256=" + signature
    if delivery is not None:
        sent["X-GitHub-Delivery"] = delivery
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    connection.request("POST", f"/hooks/{trigger_id}", body, sent)
    response = connection.getresponse()
    data = json.loads(response.read() or b"{}")
    connection.close()
    return response.status, data


RELEASE = {"action": "published", "repository": {"name": "widget"}}


@needs_database
def test_webhook_deliveries_start_at_most_one_run_each(hooks):
    service, published, reviewed, server = hooks
    with pytest.raises(Diagnostic, match="WEBHOOK_REQUIRES_CONSOLE"):
        webhook(service, published, reviewed, token=MCPToken(TOKEN))
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        webhook(service, published, reviewed, inputs={"owner": "acme", "repo": "x"})
    trigger = webhook(service, published, reviewed)
    secret = trigger.pop("secret")
    assert trigger["webhook"]["path"] == f"/hooks/{trigger['id']}"
    assert "secret" not in service.triggers.get(TOKEN, trigger["id"])["webhook"]

    status, data = deliver(server, trigger["id"], RELEASE, secret, "d-1")
    assert status == 202 and data["outcome"] == "started"
    run = service.get_run(TOKEN, data["run"])
    assert run["trigger"] == trigger["id"]
    # A repeated delivery finds the same run.
    assert deliver(server, trigger["id"], RELEASE, secret, "d-1") == (200, data)
    # Without a delivery header, the body's digest identifies the delivery.
    unnamed = deliver(server, trigger["id"], RELEASE, secret)
    assert unnamed[0] == 202 and unnamed[1]["run"] != data["run"]
    assert deliver(server, trigger["id"], RELEASE, secret) == (200, unnamed[1])

    status, data = deliver(
        server, trigger["id"], {**RELEASE, "action": "created"}, secret, "d-2"
    )
    assert (status, data["outcome"]) == (202, "not-matching") and "run" not in data
    status, data = deliver(server, trigger["id"], {"action": "published"}, secret, "d-3")
    assert (status, data["code"]) == (422, "DELIVERY_FIELD_MISSING")
    status, data = deliver(
        server,
        trigger["id"],
        {"action": "published", "repository": {"name": 7}},
        secret,
        "d-4",
    )
    assert (status, data["code"]) == (422, "INVALID_INPUT")
    assert deliver(server, trigger["id"], b"not json", secret, "d-5")[0] == 400

    # Unverified deliveries are refused and counted against the address.
    assert deliver(server, trigger["id"], RELEASE, "wrong-secret", "d-6") == (
        401,
        {"error": "invalid_signature"},
    )
    assert deliver(server, trigger["id"], RELEASE, None, "d-6")[0] == 401
    assert deliver(server, "trg_" + "0" * 32, RELEASE, secret)[0] == 404
    assert deliver(server, "nope", RELEASE, secret)[0] == 404

    outcomes = [
        item["outcome"] for item in service.triggers.firings(TOKEN, trigger["id"])["firings"]
    ]
    assert sorted(outcomes) == sorted(
        ["started", "started", "not-matching", "rejected", "rejected", "rejected"]
    )


@needs_database
def test_rotating_a_webhook_secret_makes_the_caller_its_owner(hooks):
    service, published, reviewed, server = hooks
    trigger = webhook(service, published, reviewed)
    original = trigger.pop("secret")
    runner = "runner-token-" + new_id()
    service.change_grant(TOKEN, "runner", ["execute"], runner)

    def actor_of(secret, delivery):
        status, data = deliver(server, trigger["id"], RELEASE, secret, delivery)
        assert status == 202, data
        with service.storage.transaction() as (conn, _, _):
            return service.run_record(conn, data["run"])["actor"]

    # Whoever knows the secret can start runs, so choosing one or being given
    # one makes the caller the owner: the runs never act as someone else.
    chosen = "chosen-by-the-runner"
    service.triggers.rotate_secret(runner, trigger["id"], chosen)
    assert service.triggers.get(TOKEN, trigger["id"])["owner"] == "runner"
    assert actor_of(chosen, "d-1") == "runner"
    assert deliver(server, trigger["id"], RELEASE, original, "d-2")[0] == 401
    generated = service.triggers.rotate_secret(TOKEN, trigger["id"])["secret"]
    assert service.triggers.get(TOKEN, trigger["id"])["owner"] == "operator"
    assert actor_of(generated, "d-3") == "operator"


@needs_database
def test_webhook_queue_limit_pause_and_failed_checks(hooks, monkeypatch):
    service, published, reviewed, server = hooks
    trigger = webhook(service, published, reviewed, config={**GITHUB, "queueLimit": 2})
    secret = trigger["secret"]
    for number in (1, 2):
        assert deliver(server, trigger["id"], RELEASE, secret, f"q-{number}")[0] == 202
    status, data = deliver(server, trigger["id"], RELEASE, secret, "q-3")
    assert (status, data["code"]) == (429, "QUEUE_FULL")

    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)
    assert deliver(server, trigger["id"], RELEASE, secret, "q-4")[0] == 503
    service.storage.pause(admin, False)

    service.triggers.update(TOKEN, trigger["id"], {"paused": True})
    status, data = deliver(server, trigger["id"], RELEASE, secret, "q-5")
    assert (status, data["outcome"]) == (503, "paused")
    service.triggers.update(TOKEN, trigger["id"], {"paused": False})

    # A rotated secret replaces the old one, which then fails.
    rotated = service.triggers.rotate_secret(TOKEN, trigger["id"])["secret"]
    with pytest.raises(Diagnostic, match="WEBHOOK_REQUIRES_CONSOLE"):
        service.triggers.rotate_secret(MCPToken(TOKEN), trigger["id"])
    assert deliver(server, trigger["id"], RELEASE, secret, "q-6")[0] == 401
    for run in service.list_runs(TOKEN)["runs"]:
        service.cancel(TOKEN, run["id"])
    assert deliver(server, trigger["id"], RELEASE, rotated, "q-6")[0] == 202

    monkeypatch.setattr(server.api.auth, "DENIALS", (3, 300))
    for _ in range(3):
        deliver(server, trigger["id"], RELEASE, "wrong", "q-7")
    assert deliver(server, trigger["id"], RELEASE, rotated, "q-7")[0] == 429


def queued_deliveries(service, published, reviewed, count):
    """A webhook trigger with `count` deliveries waiting for the worker."""
    trigger = webhook(
        service,
        published,
        reviewed,
        config={"scheme": "bearer", "inputs": {"repo": "/repo"}},
    )
    runs = []
    for number in range(count):
        status, firing = service.triggers.deliver(
            trigger["id"],
            {"Authorization": f"Bearer {trigger['secret']}"},
            json.dumps({"repo": "widget", "delivery": number}).encode(),
        )
        assert status == 202
        runs.append(firing["run"])
    return trigger, runs


def claimed(service):
    """One turn of the worker: whether it found a run to claim."""
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        return worker.run_once()


@needs_database
def test_queued_runs_of_a_paused_trigger_wait_for_it(tmp_path):
    service, _, exports = environment(tmp_path, mode="lost-once")
    published = publish(service)
    compatibility(service)
    reviewed = approval(
        service.workspace, RECIPE, published["revision"], published["planDigest"]
    )
    trigger, [first, second, third] = queued_deliveries(
        service, published, reviewed, 3
    )
    by_hand, _, _ = submit(service, published)

    def state(run):
        return service.get_run(TOKEN, run)["state"]

    def writes():
        return len((exports / "attempts").read_text().splitlines())

    assert claimed(service)
    assert state(first) == "unknown"
    paused = service.triggers.get(TOKEN, trigger["id"])
    assert paused["pausedReason"] == "WRITE_OUTCOME_UNKNOWN"
    # The queued deliveries would write again before anyone has looked, so
    # they wait, without holding back the runs queued after them.
    assert claimed(service)
    assert state(by_hand["id"]) == "succeeded"
    assert not claimed(service)
    assert [state(second), state(third)] == ["queued", "queued"] and writes() == 2

    service.triggers.update(TOKEN, trigger["id"], {"paused": False})
    assert claimed(service)
    assert state(second) == "succeeded" and writes() == 3

    # A pause by hand holds them too, and re-pointing the trigger resumes it:
    # what waited runs the revision it was accepted for.
    service.triggers.update(TOKEN, trigger["id"], {"paused": True})
    assert not claimed(service)
    assert state(third) == "queued" and writes() == 3
    service.triggers.update(
        TOKEN,
        trigger["id"],
        {"revision": published["revision"], "approval": reviewed},
    )
    assert claimed(service)
    assert state(third) == "succeeded" and writes() == 4


@needs_database
def test_a_former_owners_queued_runs_do_not_pause_a_taken_over_trigger(tmp_path):
    service, published, reviewed = setup(tmp_path)
    leaver = "leaver-token-for-tests-000000-test-secret"
    service.change_grant(TOKEN, "leaver", ["read", "execute"], leaver)
    trigger = webhook(
        service,
        published,
        reviewed,
        config={"scheme": "bearer", "inputs": {"repo": "/repo"}},
        token=leaver,
    )

    def delivered(number):
        status, firing = service.triggers.deliver(
            trigger["id"],
            {"Authorization": f"Bearer {trigger['secret']}"},
            json.dumps({"repo": "widget", "delivery": number}).encode(),
        )
        assert status == 202
        return firing["run"]

    def outcome(run):
        run = service.get_run(TOKEN, run)
        codes = [d["code"] for d in run["diagnostics"]]
        return run["state"], codes[-1] if codes else None

    first, *held = [delivered(number) for number in range(3)]
    service.change_grant(TOKEN, "leaver", ["read"])
    assert claimed(service)
    # While the trigger is still the leaver's, their failed run pauses it.
    assert outcome(first) == ("failed", "ACCESS_REVOKED")
    paused = service.triggers.get(TOKEN, trigger["id"])
    assert paused["pausedReason"] == "ACCESS_REVOKED"

    service.triggers.update(
        TOKEN,
        trigger["id"],
        {"revision": published["revision"], "approval": reviewed},
    )
    after = delivered(3)
    while claimed(service):
        pass
    # What the leaver queued still fails, but no longer says anything about
    # the trigger, whose runs now act as its new owner.
    assert [outcome(run) for run in held] == [("failed", "ACCESS_REVOKED")] * 2
    assert outcome(after) == ("succeeded", None)
    taken = service.triggers.get(TOKEN, trigger["id"])
    assert (taken["owner"], taken["state"]) == ("operator", "active")


@needs_database
def test_deleting_a_trigger_cancels_its_queued_runs(tmp_path):
    service, published, reviewed = setup(tmp_path)
    trigger, [first, second] = queued_deliveries(service, published, reviewed, 2)
    by_hand, _, _ = submit(service, published)
    work(service)
    service.triggers.delete(TOKEN, trigger["id"])
    cancelled = service.get_run(TOKEN, second)
    assert cancelled["state"] == "cancelled"
    assert [d["code"] for d in cancelled["diagnostics"]] == ["TRIGGER_DELETED"]
    assert service.get_run(TOKEN, first)["state"] == "succeeded"
    assert service.get_run(TOKEN, by_hand["id"])["state"] == "queued"
    [event] = [
        e for e in service.list_events(TOKEN)["events"] if e.get("run") == second
    ]
    assert (event["state"], event["code"]) == ("cancelled", "TRIGGER_DELETED")


@needs_database
def test_bearer_webhooks_and_delivery_previews(hooks):
    service, published, reviewed, server = hooks
    chosen = "a-secret-from-the-environment"
    trigger = webhook(
        service,
        published,
        reviewed,
        config={"scheme": "bearer", "inputs": {"repo": "/repo"}},
        secret=chosen,
    )
    assert "secret" not in trigger
    assert deliver(server, trigger["id"], {"repo": "widget"})[0] == 401
    status, data = deliver(
        server,
        trigger["id"],
        {"repo": "widget"},
        headers={"Authorization": f"Bearer {chosen}"},
    )
    assert (status, data["outcome"]) == (202, "started")

    sample = service.triggers.map(
        TOKEN, trigger["id"], {"delivery": {"repo": "widget"}}
    )
    assert sample["matched"] and sample["inputs"] == {"owner": "acme", "repo": "widget"}
    assert sample["outcome"] == "started" and sample["diagnostics"] == []
    rejected = service.triggers.map(TOKEN, trigger["id"], {"delivery": {"repo": 1}})
    assert rejected["outcome"] == "rejected" and rejected["inputs"] is None
    # A preview starts nothing.
    assert len(service.list_runs(TOKEN)["runs"]) == 1


def tool(server, name, arguments, id=1, token=TOKEN):
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": id,
            "method": "tools/call",
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
                "name": name,
                "arguments": arguments,
            },
        }
    )
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    connection.request(
        "POST",
        "/mcp",
        body,
        {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
        },
    )
    response = connection.getresponse()
    result = json.loads(response.read())["result"]
    connection.close()
    return result["isError"], result["structuredContent"]


@needs_database
def test_agents_manage_schedules_but_never_see_secrets(hooks):
    service, published, reviewed, server = hooks
    failed, created = tool(
        server,
        "create_schedule",
        {
            "recipe": RECIPE,
            "revision": published["revision"],
            "approval": reviewed,
            "inputs": INPUTS,
            "cron": "0 9 * * mon-fri",
            "timezone": "Europe/Amsterdam",
        },
    )
    assert not failed and created["kind"] == "schedule"
    trigger_id = created["id"]
    failed, data = tool(server, "create_schedule", {
        "recipe": RECIPE,
        "revision": published["revision"],
        "inputs": INPUTS,
        "cron": "0 9 * * *",
    })
    assert failed and data["diagnostics"][0]["code"] == "WRITE_APPROVAL_REQUIRED"
    assert data["diagnostics"][0]["hint"]

    hook = webhook(service, published, reviewed)
    failed, listed = tool(server, "list_triggers", {})
    assert [item["id"] for item in listed["triggers"]] == [trigger_id, hook["id"]]
    assert hook["secret"] not in json.dumps(listed)

    failed, updated = tool(
        server, "update_trigger", {"trigger_id": trigger_id, "paused": True, "cron": "0 8 * * *"}
    )
    assert not failed
    assert updated["state"] == "paused"
    assert updated["schedule"]["cron"] == "0 8 * * *"
    assert updated["schedule"]["timezone"] == "Europe/Amsterdam"
    failed, data = tool(server, "update_trigger", {"trigger_id": hook["id"], "cron": "0 8 * * *"})
    assert failed and data["diagnostics"][0]["code"] == "INVALID_TRIGGER"
    failed, _ = tool(server, "update_trigger", {"trigger_id": hook["id"], "paused": True})
    assert not failed
    assert service.triggers.get(TOKEN, hook["id"])["state"] == "paused"

    failed, data = tool(server, "delete_trigger", {"trigger_id": trigger_id})
    assert not failed and data == {"deleted": trigger_id}
    failed, data = tool(server, "delete_trigger", {"trigger_id": trigger_id})
    assert failed and data["diagnostics"][0]["code"] == "TRIGGER_NOT_FOUND"


@needs_database
def test_triggers_are_managed_over_http(hooks, monkeypatch):
    from orcheo.cli import api

    service, published, reviewed, server = hooks
    monkeypatch.setenv("ORCHEO_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ORCHEO_TOKEN", TOKEN)
    secret = "a-secret-the-caller-chose"
    target = {
        "recipe": RECIPE,
        "revision": published["revision"],
        "approval": reviewed,
    }
    created = api(
        "POST",
        "/triggers",
        {**target, "inputs": {"owner": "acme"}, "webhook": GITHUB, "secret": secret},
    )
    assert "secret" not in created
    hook = created["id"]
    status, data = deliver(server, hook, RELEASE, secret, "http-1")
    assert (status, data["outcome"]) == (202, "started")

    sample = {"delivery": RELEASE, "headers": {"X-GitHub-Delivery": "x"}}
    mapped = api("POST", f"/triggers/{hook}/map", sample)
    assert (mapped["outcome"], mapped["deliveryId"]) == ("started", "x")
    firings = api("GET", f"/triggers/{hook}/firings")["firings"]
    assert [item["run"] for item in firings] == [data["run"]]

    schedule_id = api(
        "POST",
        "/triggers",
        {
            **target,
            "inputs": INPUTS,
            "schedule": {"cron": "0 6 * * *", "timezone": "Europe/Amsterdam"},
        },
    )["id"]
    path = f"/triggers/{schedule_id}"
    later = {"cron": "30 6 * * *", "timezone": "Europe/Amsterdam"}
    changed = api("PATCH", path, {"paused": True, "schedule": later})
    assert changed["state"] == "paused"
    assert {key: changed["schedule"][key] for key in later} == later
    assert api("PATCH", path, {"paused": False})["state"] == "active"
    listed = api("GET", "/triggers")["triggers"]
    assert [item["id"] for item in listed] == [hook, schedule_id]
    assert api("POST", f"/triggers/{hook}/secret", {"secret": secret}) == {
        "trigger": hook
    }
    api("DELETE", path)
    with pytest.raises(Diagnostic) as missing:
        api("GET", path)
    assert missing.value.data["code"] == "TRIGGER_NOT_FOUND"


@needs_database
def test_two_schedulers_start_one_run_per_due_time(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from orcheo.triggers import ScheduleOwner

    service, published, reviewed = setup(tmp_path)
    service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = schedule(service, published, reviewed, cron="* * * * *")
    moment = at("2026-12-21T08:01:00+00:00")
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: service.triggers.fire_due(moment), range(4)))
    started = [firing for result in results for firing in result if firing["outcome"] == "started"]
    assert len(started) == 1
    assert len(service.list_runs(TOKEN)["runs"]) == 1

    # Only one API process holds the scheduler lock; another takes over when
    # its connection ends.
    first, second = ScheduleOwner(service), ScheduleOwner(service)
    try:
        assert first.leader() and not second.leader()
        first.close()
        assert second.leader()
    finally:
        first.close()
        second.close()
    assert service.triggers.get(TOKEN, trigger["id"])["lastRun"] == started[0]["run"]


@needs_database
def test_an_owner_revoked_before_the_claim_pauses_the_trigger(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    runner = "runner-token-" + new_id()
    service.change_grant(TOKEN, "runner", ["read", "execute"], runner)
    trigger = service.triggers.create(
        runner,
        {
            "recipe": RECIPE,
            "revision": published["revision"],
            "approval": reviewed,
            "inputs": INPUTS,
            "schedule": {"cron": "* * * * *", "timezone": "UTC"},
        },
    )
    clock.moment = at("2026-12-21T08:01:00+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    service.change_grant(TOKEN, "runner", ["read"])
    work(service)
    run = service.get_run(TOKEN, firing["run"])
    assert run["state"] == "failed"
    assert run["diagnostics"][-1]["code"] == "ACCESS_REVOKED"
    paused = service.triggers.get(TOKEN, trigger["id"])
    assert paused["pausedReason"] == "ACCESS_REVOKED"
    [event] = events(service)
    assert event["run"] == firing["run"]


@needs_database
def test_redeliveries_after_repointing_and_secrets_stay_hidden(hooks, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    service, published, reviewed, server = hooks
    trigger = webhook(service, published, reviewed)
    secret = trigger["secret"]
    sample = service.triggers.map(
        TOKEN,
        trigger["id"],
        {"delivery": RELEASE, "headers": {"x-github-delivery": "g-1"}},
    )
    status, first = deliver(server, trigger["id"], RELEASE, secret, "g-1")
    assert status == 202 and sample["outcome"] == first["outcome"] == "started"
    assert sample["deliveryId"] == first["delivery"] == "g-1"
    # The run received exactly the inputs the preview showed.
    with service.storage.connect() as conn:
        record = service.run_record(conn, first["run"])
    assert service.decrypt(record["inputs"]) == sample["inputs"] == INPUTS

    data = fixtures(published["lock"])
    data["success.json"]["steps"]["save"]["expectArgs"]["path"] = "/exports/release.md"
    revised = publish(
        service,
        SOURCE.replace("/exports/latest.md", "/exports/release.md"),
        published["revision"],
        published["lock"],
        data,
        accepted=False,
    )
    service.triggers.update(
        TOKEN,
        trigger["id"],
        {
            "revision": revised["revision"],
            "approval": approval(
                service.workspace, RECIPE, revised["revision"], revised["planDigest"]
            ),
        },
    )
    # The sender retries the same delivery: it finds the first run.
    assert deliver(server, trigger["id"], RELEASE, secret, "g-1") == (200, first)
    assert len(service.list_runs(TOKEN)["runs"]) == 1

    rotated = service.triggers.rotate_secret(TOKEN, trigger["id"])["secret"]
    seen = json.dumps(
        [
            service.triggers.list(TOKEN),
            service.triggers.get(TOKEN, trigger["id"]),
            service.triggers.firings(TOKEN, trigger["id"]),
            service.list_events(TOKEN),
            service.list_audit(TOKEN),
            service.list_runs(TOKEN),
            service.get_run(TOKEN, first["run"]),
            tool(server, "list_triggers", {}),
        ]
    ) + caplog.text
    for value in (secret, rotated):
        assert value not in seen
    with service.storage.connect() as conn:
        stored = json.dumps(
            [
                row["record"]
                for row in conn.execute(
                    "SELECT record FROM audit WHERE workspace_id=%s UNION ALL "
                    "SELECT record FROM events WHERE workspace_id=%s UNION ALL "
                    "SELECT record FROM firings WHERE workspace_id=%s UNION ALL "
                    "SELECT record FROM triggers WHERE workspace_id=%s",
                    (service.workspace,) * 4,
                ).fetchall()
            ]
        )
    for value in (secret, rotated):
        assert value not in stored


def test_due_times_years_apart_are_found():
    # 1 February is a Monday in 2027 and next in 2038.
    cron = Cron("0 9 */31 2 mon")
    assert cron.next_after(at("2027-02-01T09:00:00+00:00"), UTC) == at(
        "2038-02-01T09:00:00+00:00"
    )


@needs_database
def test_one_schedule_never_stops_the_others(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2027-01-31T10:00:00+00:00")
    sparse = schedule(service, published, reviewed, cron="0 9 */31 2 mon")
    daily = schedule(service, published, reviewed, cron="30 9 * * *")
    clock.moment = at("2027-02-01T09:00:05+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    assert firing["outcome"] == "started"
    assert service.triggers.get(TOKEN, sparse["id"])["schedule"]["next"] == (
        "2038-02-01T09:00:00+00:00"
    )
    clock.moment = at("2027-02-01T09:30:05+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    assert firing["outcome"] == "started"

    # A time zone the host no longer has pauses its own trigger only.
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE triggers SET record=jsonb_set(record, '{schedule,timezone}', "
            "'\"Mars/Olympus\"') WHERE workspace_id=%s AND id=%s",
            (service.workspace, daily["id"]),
        )
    clock.moment = at("2027-02-02T09:00:00+00:00")
    later = schedule(service, published, reviewed, cron="45 9 * * *")
    clock.moment = at("2027-02-02T09:45:05+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    assert firing["outcome"] == "started"
    assert service.triggers.get(TOKEN, later["id"])["lastRun"] == firing["run"]
    broken = service.triggers.get(TOKEN, daily["id"])
    assert broken["state"] == "paused" and broken["pausedReason"] == "INVALID_SCHEDULE"
    [event] = events(service)
    assert event["trigger"] == daily["id"]


@needs_database
@pytest.mark.parametrize("change", ["repair", "resume", "pause", "recover"])
def test_invalid_schedule_pause_rechecks_after_rollback(tmp_path, monkeypatch, change):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    broken = schedule(service, published, reviewed, cron="* * * * *")
    other = schedule(service, published, reviewed, cron="2 8 * * *")
    triggers = service.triggers
    original_pause = triggers.pause_unschedulable
    original_next = triggers.next_due
    if change != "recover":
        # Simulate a timezone removed from the host after schedule creation.
        with service.storage.connect() as conn:
            conn.execute(
                "UPDATE triggers SET record=jsonb_set(record, '{schedule,timezone}', "
                "'\"Mars/Olympus\"') WHERE workspace_id=%s AND id=%s",
                (service.workspace, broken["id"]),
            )
    else:
        def transient_failure(schedule, after):
            if not getattr(transient_failure, "failed", False):
                transient_failure.failed = True
                raise Diagnostic("INVALID_SCHEDULE")
            return original_next(schedule, after)

        monkeypatch.setattr(triggers, "next_due", transient_failure)

    def intervene(trigger_id, code, failure, moment):
        assert trigger_id == broken["id"]
        if change in ("resume", "pause"):
            triggers.update(TOKEN, trigger_id, {"paused": True})
        if change in ("repair", "resume"):
            triggers.update(TOKEN, trigger_id, {
                "schedule": {"cron": "* * * * *", "timezone": "UTC"},
                **({"paused": False} if change == "resume" else {}),
            })
        return original_pause(trigger_id, code, failure, moment)

    monkeypatch.setattr(triggers, "pause_unschedulable", intervene)
    clock.moment = at("2026-12-21T08:02:00+00:00")
    [firing] = triggers.fire_due()
    assert firing["outcome"] == "started"
    assert triggers.get(TOKEN, other["id"])["lastRun"] == firing["run"]
    current = triggers.get(TOKEN, broken["id"])
    assert current["state"] == ("paused" if change == "pause" else "active")
    assert events(service) == []
    if change == "pause":
        assert current["pausedReason"] == "PAUSED_BY_CALLER"
    elif change == "recover":
        assert len(triggers.fire_due()) == 1
    else:
        assert current["schedule"]["timezone"] == "UTC"


@needs_database
def test_a_trigger_pauses_when_its_connection_is_removed(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = schedule(service, published, reviewed, cron="* * * * *")
    source = service.connections(TOKEN)[-1]
    preview = service.remotes.remove(TOKEN, source["id"], dry_run=True, host_local=True)
    assert preview["triggers"] == [
        {
            "id": trigger["id"],
            "recipe": RECIPE,
            "revision": published["revision"],
            "kind": "schedule",
            "state": "active",
        }
    ]
    service.remotes.remove(TOKEN, source["id"], accept=preview["impactDigest"], host_local=True)
    clock.moment = at("2026-12-21T08:01:00+00:00")
    [firing] = service.triggers.fire_due(clock.moment)
    assert (firing["outcome"], firing["code"]) == ("refused", "CONNECTION_REMOVED")
    paused = service.triggers.get(TOKEN, trigger["id"])
    assert (paused["state"], paused["pausedReason"]) == ("paused", "CONNECTION_REMOVED")


# The Triggers page, with its requests going to the server under test.
TRIGGERS_PAGE = """
const real = globalThis.fetch;
const root = new URL("./", import.meta.url).pathname;
globalThis.fetch = (url, init) => real(server + "/" + url.pathname.slice(root.length) + url.search, init);
setToken(token);
dom.mount(await import("./console/page-triggers.js"));
const wait = () => dom.settle(500);
const press = async (label) => {
  await dom.press(label);
  await wait();
};
const enter = (label, value) => dom.type(dom.labelled(label), value);
const authorize = () => {
  const box = dom.one((node) => node.type === "checkbox", "authorization");
  box.checked = true;
  box.dispatch("change");
};
await dom.waitFor(() => dom.buttons("Edit")[0], "the initial trigger table");
"""


def triggers_page(tmp_path, server, scenario, **values):
    return run_page(
        tmp_path,
        TRIGGERS_PAGE + scenario,
        server=f"http://127.0.0.1:{server.server_port}",
        token=TOKEN,
        **values,
    )


@needs_node
@needs_database
def test_the_console_keeps_the_numbers_of_a_webhook(hooks, tmp_path):
    service, published, reviewed, server = hooks
    conditions = {"/version": 1.0, "/draft": False}
    trigger = webhook(
        service, published, reviewed, {**GITHUB, "conditions": conditions}
    )
    delivery = {**RELEASE, "version": 1.0, "draft": False}
    status, data = deliver(server, trigger["id"], delivery, trigger["secret"], "n-1")
    assert (status, data["outcome"]) == (202, "started")

    result = triggers_page(
        tmp_path,
        server,
        """
        await dom.press("Edit");
        await dom.waitFor(() => dom.buttons("Save")[0], "the edit form");
        const shown = dom.labelled("Conditions").value;
        const oldEdit = dom.buttons("Edit")[0];
        // Hold the list refresh after saving. The old table can still open a
        // preview until the refreshed table replaces its panel.
        const fetchConsole = globalThis.fetch;
        let releaseReload, reloadStarted = false;
        const reloadGate = new Promise((resolve) => { releaseReload = resolve; });
        globalThis.fetch = async (url, init) => {
          if (init?.method === "GET" && url.pathname.endsWith("/triggers")) {
            reloadStarted = true;
            await reloadGate;
          }
          return fetchConsole(url, init);
        };
        enter("Queue limit", "3");
        await dom.press("Save");
        await dom.waitFor(() => reloadStarted, "the save's list refresh");

        await dom.press("Preview delivery");
        const oldSample = dom.labelled("Sample delivery");
        releaseReload();
        await dom.waitFor(() => dom.buttons("Edit")[0]?.isConnected && dom.buttons("Edit")[0] !== oldEdit, "the refreshed trigger table");
        const replaced = !oldSample.isConnected;
        globalThis.fetch = fetchConsole;

        // Use the refreshed table's panel for the delivery assertion.
        await dom.press("Preview delivery");
        enter("Sample delivery", sample);
        await dom.press("Preview");
        await dom.waitFor(() => dom.text().includes("This delivery would start a run"), "the delivery result");
        const matches = dom.text().includes("This delivery would start a run");

        await dom.press("New trigger");
        await dom.waitFor(() => dom.all((node) => node.tagName === "OPTION" && node.value === recipe)[0], "the workflow list");
        enter("Workflow", recipe);
        await dom.waitFor(() => !dom.labelled("Revision").disabled && dom.labelled("Revision").value, "the revision list");
        enter("Kind", "webhook");
        enter("Fixed inputs", '{"owner": "acme"}');
        enter("Inputs from the delivery", '{"repo": "/repository/name"}');
        // A new webhook is authenticated by a workspace API key, which takes
        // no conditions.
        let offered = true;
        try { dom.labelled("Conditions"); } catch { offered = false; }
        await dom.press("Review approval");
        await dom.waitFor(() => dom.buttons("Create webhook")[0], "the approval review");
        authorize();
        await dom.press("Create webhook");
        await dom.waitFor(() => !dom.buttons("Create webhook")[0] && dom.buttons("Edit").length === 2, "the created webhook");
        report({ shown, matches, replaced, offered });
        """,
        sample=json.dumps(delivery),
        recipe=RECIPE,
    )
    assert '"/version": 1.0' in result["shown"] and result["matches"] and result["replaced"]
    assert not result["offered"]
    changed = service.triggers.get(TOKEN, trigger["id"])["webhook"]
    assert changed["queueLimit"] == 3
    # 1.0 sent back as 1 would no longer match a delivery that carries 1.0.
    assert type(changed["conditions"]["/version"]) is float
    status, data = deliver(server, trigger["id"], delivery, trigger["secret"], "n-2")
    assert (status, data["outcome"]) == (202, "started")
    [created] = [
        item for item in service.triggers.list(TOKEN)["triggers"]
        if item["id"] != trigger["id"]
    ]
    assert created["webhook"]["scheme"] == "workspace" and not created["webhook"]["conditions"]


@needs_node
@needs_database
def test_the_console_does_not_save_over_a_newer_trigger_setting(hooks, tmp_path):
    service, published, reviewed, server = hooks
    trigger = webhook(service, published, reviewed)

    result = triggers_page(
        tmp_path,
        server,
        """
        await press("Edit");
        enter("Conditions", '{"/action": "edited"}');
        // Someone else changes the mapping while the form is open.
        await api.updateTrigger(id, { webhook: { ...config, queueLimit: 7 } });
        await press("Save");
        const refused = dom.text().includes("changed since you opened it");
        await press("Load current settings");
        const reloaded = dom.labelled("Queue limit").value;

        await press("Re-point");
        await press("Review approval");
        authorize();
        // A pause made meanwhile isn't undone either.
        await api.updateTrigger(id, { paused: true });
        await press("Re-point trigger");
        const kept = dom.text().includes("changed since you opened it");
        report({ refused, reloaded, kept });
        """,
        id=trigger["id"],
        config=GITHUB,
    )
    assert result == {"refused": True, "reloaded": "7", "kept": True}
    current = service.triggers.get(TOKEN, trigger["id"])
    assert current["webhook"]["conditions"] == GITHUB["conditions"]
    assert current["webhook"]["queueLimit"] == 7
    assert current["state"] == "paused"


@needs_database
def test_calendar_firings_exhaustion_and_restart(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = service.triggers.create(TOKEN, {
        "recipe": RECIPE, "revision": published["revision"], "approval": reviewed,
        "inputs": INPUTS,
        "schedule": {"dtstart": "2026-12-21T09:00", "timezone": "UTC", "rrule": "FREQ=DAILY;COUNT=2"},
    })
    clock.moment = at("2026-12-21T09:00:02+00:00")
    [first] = service.triggers.fire_due()
    assert first["outcome"] == "started"
    assert service.triggers.fire_due() == []
    clock.moment = at("2026-12-22T09:00:02+00:00")
    [second] = service.triggers.fire_due()
    assert second["code"] == "PREVIOUS_RUN_UNFINISHED"
    assert service.triggers.get(TOKEN, trigger["id"])["schedule"]["next"] is None
    assert service.triggers.fire_due() == []


@needs_database
def test_calendar_limit_preserves_current_firing_and_pauses(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = service.triggers.create(TOKEN, {
        "recipe": RECIPE, "revision": published["revision"], "approval": reviewed,
        "inputs": INPUTS,
        "schedule": {"dtstart": "2026-12-21T09:00", "timezone": "UTC",
                     "rrule": "FREQ=YEARLY;INTERVAL=101;COUNT=2"},
    })
    clock.moment = at("2026-12-21T09:00:01+00:00")
    [firing] = service.triggers.fire_due()
    assert firing["outcome"] == "started" and firing["due"] == "2026-12-21T09:00:00+00:00"
    assert service.get_run(TOKEN, firing["run"])["state"] == "queued"
    current = service.triggers.get(TOKEN, trigger["id"])
    assert current["lastRun"] == firing["run"]
    assert current["state"] == "paused" and current["pausedReason"] == "INVALID_SCHEDULE"
    assert current["drainRun"] == firing["run"]
    assert current["schedule"]["next"] is None
    assert service.triggers.fire_due() == []
    [event] = events(service)
    assert event["trigger"] == trigger["id"] and event["code"] == "INVALID_SCHEDULE"


@needs_database
def test_cancel_queued_calendar_drain_clears_permission(tmp_path):
    from orcheo.background import Publications

    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = service.triggers.create(TOKEN, {
        "recipe": RECIPE, "revision": published["revision"], "approval": reviewed,
        "inputs": INPUTS,
        "schedule": {"dtstart": "2026-12-21T09:00", "timezone": "UTC",
                     "rrule": "FREQ=YEARLY;INTERVAL=101;COUNT=2"},
    })
    clock.moment = at("2026-12-21T09:00:01+00:00")
    [firing] = service.triggers.fire_due()
    current = service.triggers.get(TOKEN, trigger["id"])
    assert current["drainRun"] == firing["run"]
    reader = "reader-token-" + new_id()
    service.change_grant(TOKEN, "reader", ["read"], reader)
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.cancel(reader, firing["run"])
    assert service.triggers.get(TOKEN, trigger["id"])["drainRun"] == firing["run"]

    assert service.cancel(TOKEN, firing["run"])["state"] == "cancelled"
    paused = service.triggers.get(TOKEN, trigger["id"])
    assert paused["state"] == "paused" and paused["pausedReason"] == "INVALID_SCHEDULE"
    assert "drainRun" not in paused
    assert Publications(service.storage).lease() is None
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert not worker.run_once(firing["run"])


@needs_database
def test_manual_pause_revokes_calendar_drain(tmp_path):
    from orcheo.background import Publications

    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = service.triggers.create(TOKEN, {
        "recipe": RECIPE, "revision": published["revision"], "approval": reviewed,
        "inputs": INPUTS,
        "schedule": {"dtstart": "2026-12-21T09:00", "timezone": "UTC",
                     "rrule": "FREQ=YEARLY;INTERVAL=101;COUNT=2"},
    })
    clock.moment = at("2026-12-21T09:00:01+00:00")
    [firing] = service.triggers.fire_due()
    publications = Publications(service.storage)
    assert publications.lease()[0] == firing["run"]
    paused = service.triggers.update(TOKEN, trigger["id"], {"paused": True})
    assert paused["pausedReason"] == "PAUSED_BY_CALLER" and "drainRun" not in paused
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert not worker.run_once(firing["run"])
    assert service.get_run(TOKEN, firing["run"])["state"] == "queued"


@needs_database
@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_REDIS_URL"), reason="requires disposable Redis")
@pytest.mark.parametrize("revoke", [False, True])
def test_calendar_limit_firing_beat_publishes_only_unrevoked_drain(tmp_path, monkeypatch, revoke):
    from queue import Empty

    from orcheo.celery_app import BrokerSettings, OrcheoBeat, TASK, create_app, workspace_queue

    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = service.triggers.create(TOKEN, {
        "recipe": RECIPE, "revision": published["revision"], "approval": reviewed,
        "inputs": INPUTS,
        "schedule": {"dtstart": "2026-12-21T09:00", "timezone": "UTC",
                     "rrule": "FREQ=YEARLY;INTERVAL=101;COUNT=2"},
    })
    clock.moment = at("2026-12-21T09:00:01+00:00")
    [firing] = service.triggers.fire_due()
    assert firing["outcome"] == "started"
    assert service.triggers.get(TOKEN, trigger["id"])["drainRun"] == firing["run"]
    if revoke:
        paused = service.triggers.update(TOKEN, trigger["id"], {"paused": True})
        assert paused["pausedReason"] == "PAUSED_BY_CALLER" and "drainRun" not in paused
    monkeypatch.setenv("ORCHEO_DSN", os.environ["ORCHEO_TEST_DSN"])
    monkeypatch.setenv("ORCHEO_WORKSPACE", service.workspace)
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(service.storage.directory))
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        app = create_app(BrokerSettings(os.environ["ORCHEO_TEST_REDIS_URL"]),
                         run_handler=lambda workspace, run_id: worker.run_once(run_id))
        app.conf.broker_transport_options = {
            **app.conf.broker_transport_options, "global_keyprefix": "test_" + new_id() + ":"
        }
        beat = OrcheoBeat(app=app, lazy=True)
        monkeypatch.setattr(beat.signal, "wait", lambda *_: None)
        try:
            assert (beat.publications.next_due() is None) == revoke
            beat.tick()
            with app.connection_for_read() as conn:
                with conn.SimpleQueue(workspace_queue(service.workspace)) as queue:
                    if revoke:
                        with pytest.raises(Empty):
                            queue.get(block=False)
                    else:
                        message = queue.get(block=False)
                        try:
                            assert message.headers["task"] == TASK
                            assert message.payload[0] == [service.workspace, firing["run"]]
                            app.tasks[TASK].run(*message.payload[0])
                        finally:
                            message.ack()
        finally:
            beat.close()
        assert not worker.run_once(firing["run"])
    assert service.get_run(TOKEN, firing["run"])["state"] == ("queued" if revoke else "succeeded")
    assert service.triggers.get(TOKEN, trigger["id"])["state"] == "paused"


@needs_database
def test_calendar_one_off_and_explicit_cron_conversion(tmp_path):
    service, published, reviewed = setup(tmp_path)
    clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    trigger = schedule(service, published, reviewed)
    converted = service.triggers.update(TOKEN, trigger["id"], {"schedule": {"migrateCron": True}})
    assert converted["schedule"]["next"] == trigger["schedule"]["next"]
    assert converted["schedule"]["rrule"] == "FREQ=DAILY"
    once = service.triggers.create(TOKEN, {
        "recipe": RECIPE, "revision": published["revision"], "approval": reviewed, "inputs": INPUTS,
        "schedule": {"dtstart": "2026-12-21T08:30", "timezone": "UTC"},
    })
    clock.moment = at("2026-12-21T08:30:01+00:00")
    [firing] = service.triggers.fire_due()
    assert firing["outcome"] == "started"
    assert service.triggers.get(TOKEN, once["id"])["schedule"]["next"] is None
    service.triggers.update(TOKEN, once["id"], {"paused": True})
    resumed = service.triggers.update(TOKEN, once["id"], {"paused": False})
    assert resumed["schedule"]["next"] is None


@needs_database
def test_mcp_calendar_schedule_and_updates(hooks):
    service, published, reviewed, server = hooks
    service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
    failed, created = tool(server, "create_schedule", {
        "recipe": RECIPE, "revision": published["revision"], "approval": reviewed,
        "inputs": INPUTS, "dtstart": "2026-12-21T09:00", "timezone": "UTC",
        "rrule": "FREQ=MONTHLY;BYDAY=3MO",
    })
    assert not failed and created["schedule"]["rrule"] == "FREQ=MONTHLY;BYDAY=3MO"
    failed, changed = tool(server, "update_trigger", {
        "trigger_id": created["id"], "rrule": None,
    })
    assert not failed and "rrule" not in changed["schedule"]
    failed, _ = tool(server, "update_trigger", {"trigger_id": created["id"], "migrate_cron": True})
    assert failed
