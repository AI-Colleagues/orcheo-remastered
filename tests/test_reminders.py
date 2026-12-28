"""Private reminders and MCP delivery. Database tests require a disposable PG17."""

import json
import os
import threading
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet

from orcheo.core import Diagnostic
from orcheo.mcp_server import REMINDERS_URI, Server, listing
from orcheo.background import CHANNEL
from orcheo.reminders import next_reminder_due, schedule
from orcheo.service import Service
from test_events import MODERN, Pipe, listen, messages
from test_service import TOKEN, environment

UTC = timezone.utc
PG = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)


def test_reminder_tools_require_the_right_grants():
    names = lambda granted: {entry.name for entry in listing(granted)}
    assert "create_reminder" not in names({"execute"})
    assert "create_reminder" not in names({"read"})
    assert "create_reminder" in names({"read", "execute"})
    assert "list_due_reminders" in names({"read"})
    assert "list_due_reminders" not in names({"execute"})


def test_reminder_schedule_validation_and_timezone():
    now = datetime(2026, 12, 1, 8, tzinfo=UTC)
    config, due = schedule(
        {"dtstart": "2026-12-01T09:00:00", "timezone": "Europe/Amsterdam", "rrule": "FREQ=DAILY"}, now
    )
    assert config["rrule"] == "FREQ=DAILY"
    assert due == datetime(2026, 12, 2, 8, tzinfo=UTC)
    config, due = schedule(
        {"dtstart": "2026-12-01T10:00:00", "timezone": "Europe/Amsterdam"}, now
    )
    assert config["dtstart"] == "2026-12-01T10:00:00"
    assert due == datetime(2026, 12, 1, 9, tzinfo=UTC)
    for value in (
        {},
        {"dtstart": "2026-12-01T10:00:00Z", "timezone": "UTC"},
        {"dtstart": "2026-11-01T10:00:00", "timezone": "UTC"},
        {"dtstart": "9999-12-31T23:59:59", "timezone": "Not/AZone"},
        {"dtstart": "2026-12-01T10:00:00", "timezone": "UTC", "rrule": "bad"},
        {"at": "2026-12-01T10:00:00Z", "timezone": "UTC"},
    ):
        with pytest.raises(Diagnostic):
            schedule(value, now)


@PG
def test_shared_scheduler_fires_reminders_without_an_api_client(tmp_path, monkeypatch):
    from orcheo import workflow_tasks

    service, _, _ = environment(tmp_path)
    now = datetime(2030, 1, 1, 8, tzinfo=UTC)
    service.reminders.clock = lambda: now
    reminder = service.reminders.create(TOKEN, {
        "message": "synthetic",
        "schedule": {"dtstart": "2030-01-01T09:00:00", "timezone": "UTC"},
    })
    monkeypatch.setattr(workflow_tasks, "configured_service", lambda: service)
    assert workflow_tasks.workflow_next_due(service.storage) == now + timedelta(hours=1)
    assert workflow_tasks.workflow_schedule_handler(service.storage, now) == []
    assert service.reminders.due(TOKEN)["deliveries"] == []
    assert workflow_tasks.workflow_schedule_handler(service.storage, now + timedelta(hours=1)) == []
    assert workflow_tasks.workflow_next_due(service.storage) is None
    assert service.reminders.due(TOKEN)["deliveries"][0]["reminder_id"] == reminder["id"]
    workflow_tasks.workflow_schedule_handler(service.storage, now + timedelta(hours=1))
    assert len(service.reminders.due(TOKEN)["deliveries"]) == 1


@PG
def test_reminder_changes_wake_scheduler_after_commit(tmp_path):
    service, _, _ = environment(tmp_path)
    now = datetime(2030, 1, 1, 8, tzinfo=UTC)
    service.reminders.clock = lambda: now
    with service.storage.connect() as listener:
        listener.autocommit = True
        listener.execute(f"LISTEN {CHANNEL}")

        def notified():
            notifications = list(listener.notifies(timeout=2, stop_after=1))
            assert len(notifications) == 1
            assert notifications[0].payload == ""

        assert next_reminder_due(service.storage) is None
        record = service.reminders.create(TOKEN, {
            "message": "synthetic",
            "schedule": {"dtstart": "2030-01-01T09:00:00", "timezone": "UTC",
                         "rrule": "FREQ=DAILY;COUNT=2"},
        })
        notified()
        assert next_reminder_due(service.storage) == now + timedelta(hours=1)
        service.reminders.fire_due(now + timedelta(hours=1))
        notified()
        assert next_reminder_due(service.storage) == now + timedelta(days=1, hours=1)
        service.reminders.cancel(TOKEN, record["id"])
        notified()
        assert next_reminder_due(service.storage) is None


@PG
def test_private_reminders_restart_cancel_and_history(tmp_path):
    key = Fernet.generate_key()
    service, _, _ = environment(tmp_path, key=key)
    now = datetime(2030, 1, 1, 8, tzinfo=UTC)
    service.reminders.clock = lambda: now
    other = "another-synthetic-token-for-reminder-tests"
    service.change_grant(TOKEN, "other", ["read", "execute"], other)
    once = {
        "message": "private synthetic reminder",
        "schedule": {"dtstart": "2030-01-01T09:00:00", "timezone": "UTC"},
    }
    one = service.reminders.create(TOKEN, once)
    two = service.reminders.create(TOKEN, once)
    cancelled = service.reminders.create(TOKEN, once)
    recurring = service.reminders.create(
        TOKEN,
        {"message": "daily", "schedule": {"dtstart": "2030-01-01T09:00:00", "rrule": "FREQ=DAILY", "timezone": "UTC"}},
    )
    service.reminders.cancel(TOKEN, cancelled["id"])
    service.reminders.update(TOKEN, two["id"], {"message": "edited"})
    assert service.reminders.list(other) == {"reminders": []}
    execute_only = "execute-only-synthetic-token-for-reminder-tests"
    service.change_grant(TOKEN, "executeonly", ["execute"], execute_only)
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.reminders.cancel(execute_only, one["id"])
    for action in (
        lambda: service.reminders.get(other, one["id"]),
        lambda: service.reminders.update(other, one["id"], {"message": "no"}),
        lambda: service.reminders.cancel(other, one["id"]),
    ):
        with pytest.raises(Diagnostic, match="REMINDER_NOT_FOUND"):
            action()
    with service.storage.transaction() as (conn, _, _):
        stored = conn.execute(
            "SELECT message FROM reminders WHERE workspace_id=%s", (service.workspace,)
        ).fetchall()
        assert all("private synthetic reminder" not in row["message"] for row in stored)

    # A fresh service fires while no client is connected, after a long outage.
    restarted = Service(service.storage, key, runtime="test-runtime")
    moment = now + timedelta(days=2, hours=2)
    assert set(restarted.reminders.fire_due(moment)) == {
        one["id"],
        two["id"],
        recurring["id"],
    }
    assert restarted.reminders.fire_due(moment) == []
    history = restarted.reminders.due(TOKEN, limit=2)
    assert len(history["deliveries"]) == 2 and history["next_before"] is not None
    older = restarted.reminders.due(TOKEN, before=history["next_before"])
    assert len(older["deliveries"]) == 1
    assert restarted.reminders.due(other)["deliveries"] == []
    assert restarted.reminders.get(TOKEN, one["id"])["state"] == "completed"
    assert (
        restarted.reminders.get(TOKEN, recurring["id"])["next_due"]
        == "2030-01-04T09:00:00+00:00"
    )
    restarted.reminders.cancel(TOKEN, recurring["id"])
    assert restarted.reminders.fire_due(moment + timedelta(days=10)) == []
    with pytest.raises(Diagnostic, match="REMINDER_INACTIVE"):
        restarted.reminders.update(TOKEN, one["id"], {"message": "no"})
    assert len(restarted.reminders.due(TOKEN)["deliveries"]) == 3
    another_workspace, _, _ = environment(tmp_path / "other-workspace")
    with pytest.raises(Diagnostic, match="REMINDER_NOT_FOUND"):
        another_workspace.reminders.get(TOKEN, one["id"])
    assert another_workspace.reminders.due(TOKEN)["deliveries"] == []


@PG
def test_delivery_cursors_and_markers_are_private_to_owner_and_workspace(tmp_path):
    key = Fernet.generate_key()
    service, _, _ = environment(tmp_path / "first", key=key)
    other_workspace, _, _ = environment(tmp_path / "second", key=key)
    other = "another-synthetic-token-for-reminder-cursors"
    service.change_grant(TOKEN, "other", ["read", "execute"], other)
    now = datetime(2030, 1, 1, 8, tzinfo=UTC)
    service.reminders.clock = other_workspace.reminders.clock = lambda: now
    body = {
        "message": "synthetic private delivery",
        "schedule": {"dtstart": "2030-01-01T09:00:00", "timezone": "UTC"},
    }

    first = service.reminders.create(TOKEN, body)
    service.reminders.fire_due(now + timedelta(hours=1))
    assert service.reminders.marker(TOKEN) == 1
    foreign = service.reminders.create(other, body)
    service.reminders.fire_due(now + timedelta(hours=1))
    other_workspace.reminders.create(TOKEN, body)
    other_workspace.reminders.fire_due(now + timedelta(hours=1))
    assert service.reminders.marker(TOKEN) == 1
    second = service.reminders.create(TOKEN, body)
    service.reminders.fire_due(now + timedelta(hours=1))

    restarted = Service(service.storage, key, runtime="test-runtime")
    page = restarted.reminders.due(TOKEN, limit=1)
    assert page["deliveries"][0]["sequence"] == 2
    assert page["deliveries"][0]["reminder_id"] == second["id"]
    assert page["next_before"] == 2
    older = restarted.reminders.due(TOKEN, before=page["next_before"])
    assert [(d["sequence"], d["reminder_id"]) for d in older["deliveries"]] == [
        (1, first["id"])
    ]
    assert older["next_before"] is None
    assert restarted.reminders.marker(TOKEN) == 2
    assert restarted.reminders.marker(other) == 1
    assert other_workspace.reminders.marker(TOKEN) == 1
    assert restarted.reminders.due(other)["deliveries"][0]["reminder_id"] == foreign["id"]
    with pytest.raises(Diagnostic, match="REMINDER_NOT_FOUND"):
        restarted.reminders.get(TOKEN, foreign["id"])
    for read in (restarted.reminders.due, restarted.reminders.marker):
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            read("invalid-synthetic-token")
    execute_only = "execute-only-synthetic-cursor-token"
    service.change_grant(TOKEN, "executeonly", ["execute"], execute_only)
    for read in (restarted.reminders.due, restarted.reminders.marker):
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            read(execute_only)


@PG
def test_http_subscription_reconnects_to_private_history(tmp_path):
    from orcheo.api import create_server

    service, _, _ = environment(tmp_path)
    now = datetime.now(UTC)
    record = service.reminders.create(
        TOKEN,
        {
            "message": "synthetic delivery",
            "schedule": {
                "dtstart": (now + timedelta(hours=1)).replace(tzinfo=None).isoformat(timespec="seconds"),
                "timezone": "UTC",
            },
        },
    )
    server = create_server(service, port=0, synthetic=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert server.api.notifier.connected.wait(10)
        connection, response = listen(server, TOKEN, [REMINDERS_URI])
        [ack] = messages(response, 1, 5)
        assert ack["params"]["notifications"]["resourceSubscriptions"] == [
            REMINDERS_URI
        ]
        service.reminders.fire_due(now + timedelta(hours=2))
        [update] = messages(response, 1, 10)
        assert update["method"] == "notifications/resources/updated"
        assert update["params"] == {
            "_meta": {"io.modelcontextprotocol/subscriptionId": 7},
            "uri": REMINDERS_URI,
        }
        connection.close()
        # A delivery during disconnection is still available to the owner.
        service.reminders.clock = lambda: now
        second = service.reminders.create(
            TOKEN,
            {
                "message": "while disconnected",
                "schedule": {
                    "dtstart": (now + timedelta(hours=3)).replace(tzinfo=None).isoformat(timespec="seconds"),
                    "timezone": "UTC",
                },
            },
        )
        service.reminders.fire_due(now + timedelta(hours=4))
        connection, response = listen(server, TOKEN, [REMINDERS_URI])
        [ack] = messages(response, 1, 5)
        assert ack["method"] == "notifications/subscriptions/acknowledged"
        assert {
            d["reminder_id"] for d in service.reminders.due(TOKEN)["deliveries"]
        } == {record["id"], second["id"]}
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def test_stdio_client_receives_resource_update_and_reads_history():
    class SyntheticServer(Server):
        def __init__(self):
            super().__init__()
            self.marker = 0

        def visible(self):
            return listing({"read", "execute"})

        def api(self, method, path, body=None, *, timeout=120):
            if path == "/reminders/marker":
                return {"marker": self.marker}
            if path == "/reminders/due":
                return {
                    "deliveries": [{"message": "synthetic"}] if self.marker else [],
                    "next_before": None,
                }
            raise AssertionError(path)

    server = SyntheticServer()
    pipe = Pipe()
    thread = threading.Thread(
        target=server.serve, args=(pipe.reader, pipe.writer), daemon=True
    )
    thread.start()
    try:
        pipe.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "subscriptions/listen",
                "params": {
                    "_meta": MODERN,
                    "notifications": {"resourceSubscriptions": [REMINDERS_URI]},
                },
            }
        )
        ack = pipe.receive(
            lambda m: m.get("method") == "notifications/subscriptions/acknowledged", 5
        )
        assert ack["params"]["notifications"]["resourceSubscriptions"] == [
            REMINDERS_URI
        ]
        server.marker = 1
        update = pipe.receive(
            lambda m: m.get("method") == "notifications/resources/updated", 5
        )
        assert update["params"] == {
            "_meta": {"io.modelcontextprotocol/subscriptionId": 1},
            "uri": REMINDERS_URI,
        }
        pipe.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "resources/read",
                "params": {"_meta": MODERN, "uri": REMINDERS_URI},
            }
        )
        result = pipe.receive(lambda m: m.get("id") == 2, 5)["result"]
        assert json.loads(result["contents"][0]["text"])["deliveries"] == [
            {"message": "synthetic"}
        ]
    finally:
        pipe.input.close()
        thread.join(timeout=10)


def test_stdio_subscription_ack_and_registration_are_atomic():
    ack_sent = threading.Event()
    release_ack = threading.Event()
    poll_attempted = threading.Event()
    update_sent = threading.Event()
    messages = []

    class ObservedLock:
        def __init__(self):
            self.lock = threading.Lock()
            self.poll_blocked = None

        def __enter__(self):
            if threading.current_thread().name == "reminder-poll" and not poll_attempted.is_set():
                acquired = self.lock.acquire(blocking=False)
                self.poll_blocked = not acquired
                poll_attempted.set()
                if acquired:
                    return self
            self.lock.acquire()
            return self

        def __exit__(self, *args):
            self.lock.release()

    class SyntheticServer(Server):
        def visible(self):
            return listing({"read"})

        def api(self, method, path, body=None, *, timeout=120):
            assert (method, path) == ("GET", "/reminders/marker")
            return {"marker": int(threading.current_thread().name == "reminder-poll")}

        def follow_reminders(self):
            pass

        def send(self, message):
            messages.append(message)
            if (message["method"] == "notifications/subscriptions/acknowledged"
                    and message["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"] == 2):
                ack_sent.set()
                assert release_ack.wait(5)
            if message["method"] == "notifications/resources/updated":
                update_sent.set()
                self.stop_following.set()

    server = SyntheticServer()
    server.guard = ObservedLock()
    params = {"_meta": MODERN, "notifications": {"resourceSubscriptions": [REMINDERS_URI]}}
    server.listen(1, params, None)
    listener = threading.Thread(target=server.listen, args=(2, params, None))
    poller = threading.Thread(target=server.poll_reminders, name="reminder-poll")
    listener.start()
    try:
        assert ack_sent.wait(5)
        poller.start()
        assert poll_attempted.wait(5)
        if not server.guard.poll_blocked:
            # Without synchronization, let the poll consume the change before registration.
            assert update_sent.wait(5)
    finally:
        release_ack.set()
        listener.join(timeout=5)
        if poller.ident is not None:
            poller.join(timeout=5)
    assert not listener.is_alive() and not poller.is_alive()
    by_id = {}
    for message in messages:
        subscription = message["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"]
        by_id.setdefault(subscription, []).append(message["method"])
    assert by_id == {
        1: ["notifications/subscriptions/acknowledged", "notifications/resources/updated"],
        2: ["notifications/subscriptions/acknowledged", "notifications/resources/updated"],
    }


def test_stdio_new_subscription_keeps_its_own_marker():
    snapshot_taken = threading.Event()
    register = threading.Event()
    first_poll = threading.Event()
    next_poll = threading.Event()
    delivered = threading.Event()
    messages = []

    class PollStop(threading.Event):
        def wait(self, timeout=None):
            first_poll.set()
            assert next_poll.wait(5)
            return self.is_set()

    class SyntheticServer(Server):
        marker = 0

        def visible(self):
            return listing({"read"})

        def api(self, method, path, body=None, *, timeout=120):
            assert (method, path) == ("GET", "/reminders/marker")
            marker = self.marker
            if threading.current_thread().name == "second-listener":
                snapshot_taken.set()
                assert register.wait(5)
            return {"marker": marker}

        def follow_reminders(self):
            pass

        def send(self, message):
            messages.append(message)
            if (message["method"] == "notifications/resources/updated" and
                    message["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"] == 2):
                delivered.set()
                self.stop_following.set()

    server = SyntheticServer()
    server.stop_following = PollStop()
    params = {"_meta": MODERN, "notifications": {"resourceSubscriptions": [REMINDERS_URI]}}
    server.listen(1, params, None)
    listener = threading.Thread(target=server.listen, args=(2, params, None), name="second-listener")
    poller = threading.Thread(target=server.poll_reminders)
    listener.start()
    try:
        assert snapshot_taken.wait(5)
        server.marker = 1
        poller.start()
        assert first_poll.wait(5)
        register.set()
        listener.join(timeout=5)
        assert not listener.is_alive()
        next_poll.set()
        assert delivered.wait(5)
    finally:
        register.set()
        next_poll.set()
        server.stop_following.set()
        listener.join(timeout=5)
        if poller.ident is not None:
            poller.join(timeout=5)
    assert not poller.is_alive()
    updates = [m["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"]
               for m in messages if m["method"] == "notifications/resources/updated"]
    assert updates == [1, 2]
