"""MCP notifications are actionable hints; event history remains complete."""

import json
import os
import queue
import socket
import threading
import time

import pytest
from psycopg.types.json import Jsonb

from orcheo.events import NOTIFICATION_FILTER, needs_notification, record_event
from orcheo.mcp_server import Server
from test_events import MODERN, follow, listen, messages, served  # noqa: F401
from test_service import TOKEN, submit, work


@pytest.mark.parametrize(
    "state,expected",
    [
        ("succeeded", False),
        ("failed", True),
        ("unknown", True),
        ("cancelled", True),
    ],
)
def test_stdio_only_announces_actionable_runs(state, expected):
    server = Server()
    server.channel = True
    server.legacy = "2025-11-25"
    sent = []
    server.send = sent.append
    server.announce = lambda: sent.append("update")
    event = {
        "type": "run.finished",
        "state": state,
        "recipe": "example",
        "revision": "rev",
        "run": "run",
    }
    server.on_event(event)
    assert needs_notification(event) is expected
    assert len(sent) == (2 if expected else 0)
    if expected:
        assert sent[0]["method"] == "notifications/claude/channel"
    server.on_cursor("epoch-123")
    assert server.cursor == "epoch-123"


def test_paused_trigger_announces():
    assert needs_notification({"type": "trigger.paused"})
    assert not needs_notification({"type": "other"})


def receive_until(messages, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    found = []
    while time.monotonic() < deadline:
        try:
            message = messages.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            break
        found.append(message)
        if predicate(message):
            return found
    raise AssertionError(f"Expected message missing; received {found}")


def assert_quiet(messages, seconds=3):
    with pytest.raises(queue.Empty):
        messages.get(timeout=seconds)


def run_event(state, run):
    return {
        "type": "run.finished",
        "time": "synthetic",
        "recipe": "release-notes",
        "revision": "revision",
        "run": run,
        "trigger": None,
        "state": state,
    }


@pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)
def test_http_and_stdio_suppress_success_but_deliver_mixed_bursts(request, monkeypatch):
    service, published, http = request.getfixturevalue("served")
    # The predicate must match the partial index even for prepared queries.
    with service.storage.connect() as conn:
        conn.execute("SET LOCAL enable_seqscan=off")
        plan = conn.execute(
            f"EXPLAIN SELECT max(sequence) FROM events "
            f"WHERE workspace_id=%s AND epoch=%s AND {NOTIFICATION_FILTER}",
            (service.workspace, service.epoch(TOKEN)["epoch"]),
        ).fetchall()
        assert "events_notification" in "\n".join(row["QUERY PLAN"] for row in plan)
    cursor = service.list_events(TOKEN, after="latest")["cursor"]
    connection, response = listen(http, TOKEN, ["orcheo://events"])
    assert (
        messages(response, 1, 5)[0]["method"]
        == "notifications/subscriptions/acknowledged"
    )
    http_messages = queue.Queue()

    def read_http():
        try:
            for line in iter(response.readline, b""):
                if line.startswith(b"data:"):
                    http_messages.put(json.loads(line[5:]))
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=read_http, daemon=True)
    reader.start()
    stream_socket = response.fp.raw._sock
    monkeypatch.setenv("ORCHEO_URL", f"http://127.0.0.1:{http.server_port}")
    monkeypatch.setenv("ORCHEO_TOKEN", TOKEN)
    stdio = Server()
    stdio.channel = True
    stdio.legacy = "2025-11-25"
    stdio_messages = queue.Queue()
    stdio.send = stdio_messages.put
    stdio.listen(
        2,
        {
            "_meta": MODERN,
            "notifications": {"resourceSubscriptions": ["orcheo://events"]},
        },
        None,
    )
    assert (
        receive_until(stdio_messages, lambda m: True)[0]["method"]
        == "notifications/subscriptions/acknowledged"
    )
    try:
        # Wait for the stream's initial cursor before committing the success.
        deadline = time.monotonic() + 10
        while stdio.cursor == "latest":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        successful, _, _ = submit(service, published)
        work(service)
        assert service.get_run(TOKEN, successful["id"])["state"] == "succeeded"
        assert service.event_notification_marker(TOKEN) is None
        assert_quiet(http_messages)
        assert_quiet(stdio_messages, 0.1)
        history = service.list_events(TOKEN, after=cursor)
        assert [(e["run"], e["state"]) for e in history["events"]] == [
            (successful["id"], "succeeded")
        ]
        deadline = time.monotonic() + 10
        while stdio.cursor != history["cursor"]:
            assert time.monotonic() < deadline
            time.sleep(0.02)

        # One commit ends with a success, so observing only the last event
        # would miss the actionable events in this burst.
        with service.storage.transaction(write=True) as (conn, _, _):
            for state in ("failed", "unknown", "cancelled"):
                record_event(conn, service.workspace, run_event(state, state + "-run"))
            record_event(
                conn,
                service.workspace,
                {
                    "type": "trigger.paused",
                    "time": "synthetic",
                    "recipe": "release-notes",
                    "revision": "revision",
                    "trigger": "trigger",
                    "run": None,
                    "code": "FAILURE",
                },
            )
            record_event(conn, service.workspace, run_event("succeeded", "last-run"))
        updated = receive_until(
            http_messages,
            lambda m: m.get("method") == "notifications/resources/updated",
        )[-1]
        assert updated["params"]["uri"] == "orcheo://events"
        channels = []
        while len(channels) < 4:
            batch = receive_until(
                stdio_messages,
                lambda m: m.get("method") == "notifications/claude/channel",
            )
            channels.extend(
                m for m in batch if m.get("method") == "notifications/claude/channel"
            )
        assert [m["params"]["meta"]["event"] for m in channels] == [
            "run.finished"
        ] * 3 + ["trigger.paused"]
        assert [m["params"]["meta"].get("state") for m in channels[:3]] == [
            "failed",
            "unknown",
            "cancelled",
        ]

        # A reconnect from the success cursor sees the whole subsequent page.
        stop, replay, _ = follow(monkeypatch, http, history["cursor"])
        try:
            replayed = [replay.get(timeout=10) for _ in range(5)]
            assert [e["type"] for e in replayed] == ["run.finished"] * 3 + [
                "trigger.paused",
                "run.finished",
            ]
        finally:
            stop.set()

        # Let any coalesced update from the preceding burst settle first.
        time.sleep(1.1)
        while not stdio_messages.empty():
            assert (
                stdio_messages.get_nowait()["method"]
                == "notifications/resources/updated"
            )
        assert_quiet(http_messages, 0.1)

        # A private mail trigger must not wake either reader's subscription.
        with service.storage.transaction(write=True) as (conn, _, _):
            conn.execute(
                "INSERT INTO triggers(workspace_id,id,record) VALUES (%s,%s,%s)",
                (
                    service.workspace,
                    "private",
                    Jsonb({"mailConnection": "mail", "owner": "other"}),
                ),
            )
            record_event(
                conn,
                service.workspace,
                {
                    "type": "trigger.paused",
                    "time": "synthetic",
                    "recipe": "release-notes",
                    "revision": "revision",
                    "trigger": "private",
                    "run": None,
                    "code": "FAILURE",
                },
            )
        assert_quiet(http_messages)
        assert_quiet(stdio_messages, 0.1)
        later = service.list_events(TOKEN, after=history["cursor"])["events"]
        assert [e["type"] for e in later] == ["run.finished"] * 3 + [
            "trigger.paused",
            "run.finished",
        ]
        assert later[-1]["state"] == "succeeded"
    finally:
        stdio.stop_following.set()
        stream_socket.shutdown(socket.SHUT_RDWR)
        reader.join(timeout=5)
        connection.close()
