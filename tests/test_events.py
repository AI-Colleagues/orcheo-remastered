"""Workspace events and how agents receive them.

Set ORCHEO_TEST_DSN to a disposable database, as for the service tests.
"""

import http.client
import json
import os
import queue
import threading
import time

import pytest
from psycopg.types.json import Jsonb

from orcheo.api import create_server
from orcheo.core import Diagnostic, new_id
from orcheo.mcp_server import stream_events
from test_service import (
    RECIPE,
    TOKEN,
    compatibility,
    environment,
    publish,
    submit,
    work,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)

MODERN = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
EVENT_KEYS = {
    "cursor",
    "epoch",
    "sequence",
    "type",
    "time",
    "recipe",
    "revision",
    "run",
    "trigger",
    "state",
    "step",
    "code",
}


def admin(service):
    return lambda conn: service.authorize(conn, TOKEN, "administer")


def test_each_final_state_records_one_event(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    succeeded, _, _ = submit(service, published)
    work(service)
    failed, _, _ = submit(
        service, published, inputs={"owner": "acme", "repo": "empty"}
    )
    work(service)
    queued, _, _ = submit(service, published)
    service.cancel(TOKEN, queued["id"])
    # Cancelling again changes nothing and records nothing.
    service.cancel(TOKEN, queued["id"])

    page = service.list_events(TOKEN)
    events = page["events"]
    assert [(event["run"], event["state"]) for event in events] == [
        (succeeded["id"], "succeeded"),
        (failed["id"], "failed"),
        (queued["id"], "cancelled"),
    ]
    assert page["cursor"] == events[-1]["cursor"]
    assert all(event["type"] == "run.finished" for event in events)
    assert all(event["recipe"] == RECIPE for event in events)
    assert all(event["revision"] == published["revision"] for event in events)
    assert all(set(event) <= EVENT_KEYS for event in events)
    assert "step" not in events[0] and "code" not in events[0]
    # The read was sent; the write failed its argument check.
    assert events[1]["step"] == "save" and events[1]["code"]
    assert events[2]["code"] is None
    # Events hold no inputs, outputs or credentials.
    text = json.dumps(events)
    for secret in ("widget", "empty", "Improved search", TOKEN):
        assert secret not in text

    # Paging forward from a cursor, filtering and starting from now.
    later = service.list_events(TOKEN, after=events[0]["cursor"])
    assert [event["run"] for event in later["events"]] == [failed["id"], queued["id"]]
    assert service.list_events(TOKEN, after=page["cursor"]) == {
        "events": [],
        "cursor": page["cursor"],
    }
    assert service.list_events(TOKEN, recipe="another-recipe")["events"] == []
    assert service.list_events(TOKEN, after="latest")["cursor"] == page["cursor"]
    assert [
        event["run"] for event in service.list_events(TOKEN, limit=1)["events"]
    ] == [queued["id"]]
    for bad in ({"after": "nope"}, {"limit": 0}, {"wait": 61}, {"recipe": "Bad"}):
        with pytest.raises(Diagnostic):
            service.list_events(TOKEN, **bad)


def test_a_wait_returns_the_next_event(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    cursor = service.list_events(TOKEN)["cursor"]
    queued, _, _ = submit(service, published)
    result = {}

    def wait():
        result["page"] = service.list_events(TOKEN, after=cursor, wait=10)

    waiter = threading.Thread(target=wait)
    started = time.monotonic()
    waiter.start()
    time.sleep(0.5)
    service.cancel(TOKEN, queued["id"])
    waiter.join(15)
    assert [event["run"] for event in result["page"]["events"]] == [queued["id"]]
    assert time.monotonic() - started < 5


def restore_past_a_cancel(service, published):
    """Cancel a run, restore a snapshot from before that and accept the loss.
    Returns the run's ID and the cursor issued before the restore."""
    queued, _, _ = submit(service, published)
    with service.storage.transaction() as (conn, _, _):
        old_head = service.storage.db_head(conn)
        original = service.run_record(conn, queued["id"])
    service.cancel(TOKEN, queued["id"])
    old_cursor = service.list_events(TOKEN)["cursor"]
    # Simulate restoring a backup taken before the cancellation.
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE runs SET record=%s WHERE workspace_id=%s AND id=%s",
            (Jsonb(original), service.workspace, queued["id"]),
        )
        conn.execute(
            "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
            (Jsonb(old_head), service.workspace),
        )
    service.storage.acknowledge_loss(admin(service), "restored for the event test")
    service.storage.pause(admin(service), False)
    return queued["id"], old_cursor


def test_a_restore_makes_old_cursors_stale(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    run, old_cursor = restore_past_a_cancel(service, published)
    epoch = service.epoch(TOKEN)["epoch"]
    with pytest.raises(Diagnostic) as caught:
        service.list_events(TOKEN, after=old_cursor)
    assert caught.value.data == {
        "code": "EVENT_CURSOR_STALE",
        "cursor": f"{epoch}-0",
    }
    # Rereading the new epoch finds the run the restore left unresolved.
    fresh = service.list_events(TOKEN, after=f"{epoch}-0")["events"]
    assert [(event["run"], event["state"]) for event in fresh] == [(run, "unknown")]
    assert fresh[0]["epoch"] == epoch and fresh[0]["code"] == "HISTORY_LOSS"


def test_callers_without_read_access_receive_nothing(tmp_path):
    service, _, _ = environment(tmp_path)
    runner = "runner-token-" + new_id()
    service.change_grant(TOKEN, "runner", ["execute"], runner)
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.list_events(runner)
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.list_events("not-a-token")


def test_events_are_kept_thirty_days(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    for _ in range(2):
        queued, _, _ = submit(service, published)
        service.cancel(TOKEN, queued["id"])
    events = service.list_events(TOKEN)["events"]
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE events SET created = created - interval '31 days' WHERE workspace_id=%s AND sequence=%s",
            (service.workspace, events[0]["sequence"]),
        )
    service.expire_payloads()
    assert [event["run"] for event in service.list_events(TOKEN)["events"]] == [
        events[1]["run"]
    ]


@pytest.fixture
def served(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    server = create_server(service, port=0, synthetic=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    assert server.api.notifier.connected.wait(10)
    try:
        yield service, published, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def lines(response, until, timeout):
    """Read stream lines until `until` returns true for one, or time out."""
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        line = response.readline().decode().rstrip("\r\n")
        seen.append(line)
        if until(line):
            return seen
    raise AssertionError(f"Stream ended without a match: {seen}")


def later(seconds, action):
    timer = threading.Timer(seconds, action)
    timer.start()
    return timer


def test_the_event_stream_delivers_within_five_seconds(served):
    service, published, server = served
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    connection.request(
        "GET",
        "/events/stream?after=latest",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    response = connection.getresponse()
    assert response.status == 200
    assert response.getheader("Content-Type") == "text/event-stream"
    assert response.getheader("X-Accel-Buffering") == "no"
    queued, _, _ = submit(service, published)
    started = time.monotonic()
    timer = later(0.3, lambda: service.cancel(TOKEN, queued["id"]))
    seen = lines(response, lambda line: line.startswith("data:"), 10)
    timer.join()
    assert time.monotonic() - started < 5
    assert "event: run.finished" in seen
    event = json.loads(seen[-1][5:])
    assert event["run"] == queued["id"] and event["state"] == "cancelled"
    assert any(line == f"id: {event['cursor']}" for line in seen)
    connection.close()

    # A reconnecting client resumes from Last-Event-ID without repeats.
    second, _, _ = submit(service, published)
    service.cancel(TOKEN, second["id"])
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    connection.request(
        "GET",
        "/events/stream",
        headers={"Authorization": f"Bearer {TOKEN}", "Last-Event-ID": event["cursor"]},
    )
    response = connection.getresponse()
    seen = lines(response, lambda line: line.startswith("data:"), 10)
    assert json.loads(seen[-1][5:])["run"] == second["id"]
    connection.close()

    # Streams need a valid token and a current cursor.
    for headers, path, code in [
        ({}, "/events/stream", "ACCESS_DENIED"),
        ({"Authorization": "Bearer wrong"}, "/events/stream", "ACCESS_DENIED"),
        (
            {"Authorization": f"Bearer {TOKEN}"},
            f"/events/stream?after={'0' * 32}-1",
            "EVENT_CURSOR_STALE",
        ),
    ]:
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=20
        )
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        assert response.status == 409
        assert json.loads(response.read())["diagnostics"][0]["code"] == code
        connection.close()


def test_streams_are_limited_per_actor(served):
    service, _, server = served
    limit = server.api.limits.streams_per_actor
    open_streams = []
    for _ in range(limit):
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=20
        )
        connection.request(
            "GET", "/events/stream", headers={"Authorization": f"Bearer {TOKEN}"}
        )
        assert connection.getresponse().status == 200
        open_streams.append(connection)
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    connection.request(
        "GET", "/events/stream", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    response = connection.getresponse()
    assert response.status == 429
    assert json.loads(response.read())["diagnostics"][0]["code"] == "STREAM_LIMIT"
    for stream in open_streams:
        stream.close()


def listen(server, token, uris, id=7):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": id,
            "method": "subscriptions/listen",
            "params": {
                "_meta": MODERN,
                "notifications": {"resourceSubscriptions": uris},
            },
        }
    )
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
    return connection, connection.getresponse()


def messages(response, count, timeout):
    found = []
    deadline = time.monotonic() + timeout
    while len(found) < count and time.monotonic() < deadline:
        line = response.readline().decode().rstrip("\r\n")
        if line.startswith("data:"):
            found.append(json.loads(line[5:]))
        elif line == "" and response.isclosed():
            break
    return found


def test_a_stream_hears_an_event_committed_while_it_reads(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    runs = [submit(service, published)[0]["id"] for _ in range(2)]
    server = create_server(service, port=0, synthetic=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        notifier = server.api.notifier
        assert notifier.connected.wait(10)
        read, pending = service.list_events, list(runs)

        def list_events(*args, **kwargs):
            page = read(*args, **kwargs)
            if pending:
                # An event commits, and is announced, just after this read:
                # first after the opening one, then after a later one.
                generation = notifier.generation
                service.cancel(TOKEN, pending.pop(0))
                notifier.wait(generation, 10)
            return page

        service.list_events = list_events
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=10
        )
        connection.request(
            "GET",
            "/events/stream?after=latest",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        events = messages(connection.getresponse(), 2, 10)
        assert [event["run"] for event in events] == runs
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def test_mcp_subscribers_are_told_of_new_events(served):
    service, published, server = served
    connection, response = listen(server, TOKEN, ["orcheo://events", "file:///x"])
    assert response.status == 200
    assert response.getheader("Content-Type") == "text/event-stream"
    [acknowledged] = messages(response, 1, 5)
    assert acknowledged == {
        "jsonrpc": "2.0",
        "method": "notifications/subscriptions/acknowledged",
        "params": {
            "_meta": {"io.modelcontextprotocol/subscriptionId": 7},
            "notifications": {"resourceSubscriptions": ["orcheo://events"]},
        },
    }
    queued, _, _ = submit(service, published)
    started = time.monotonic()
    timer = later(0.3, lambda: service.cancel(TOKEN, queued["id"]))
    [updated] = messages(response, 1, 10)
    timer.join()
    assert time.monotonic() - started < 5
    assert updated == {
        "jsonrpc": "2.0",
        "method": "notifications/resources/updated",
        "params": {
            "_meta": {"io.modelcontextprotocol/subscriptionId": 7},
            "uri": "orcheo://events",
        },
    }
    connection.close()


def test_mcp_subscribers_without_read_access_get_nothing(served):
    service, _, server = served
    runner = "runner-token-" + new_id()
    service.change_grant(TOKEN, "runner", ["execute"], runner)
    connection, response = listen(server, runner, ["orcheo://events"], id="s")
    acknowledged, completed = messages(response, 2, 5)
    assert acknowledged["params"]["notifications"] == {}
    assert completed == {
        "jsonrpc": "2.0",
        "id": "s",
        "result": {
            "resultType": "complete",
            "_meta": {"io.modelcontextprotocol/subscriptionId": "s"},
        },
    }
    connection.close()


class Pipe:
    """A stdio pair for an in-process MCP server."""

    def __init__(self):
        read_in, self.write_in = os.pipe()
        self.read_out, write_out = os.pipe()
        self.reader = os.fdopen(read_in, "rb")
        self.writer = os.fdopen(write_out, "wb")
        self.output = os.fdopen(self.read_out, "rb")
        self.input = os.fdopen(self.write_in, "wb")

    def send(self, message):
        self.input.write(json.dumps(message).encode() + b"\n")
        self.input.flush()

    def receive(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        result = {}

        def read():
            while True:
                line = self.output.readline()
                if not line:
                    return
                message = json.loads(line)
                if predicate(message):
                    result["message"] = message
                    return

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(max(0, deadline - time.monotonic()))
        return result.get("message")


def test_stdio_server_forwards_events(served, monkeypatch):
    from orcheo.mcp_server import CHANNEL_INSTRUCTIONS, INSTRUCTIONS, Server

    service, published, server = served
    monkeypatch.setenv("ORCHEO_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ORCHEO_TOKEN", TOKEN)
    stdio = Server()
    stdio.channel = True
    stdio.instructions = INSTRUCTIONS + CHANNEL_INSTRUCTIONS
    pipe = Pipe()
    thread = threading.Thread(
        target=stdio.serve, args=(pipe.reader, pipe.writer), daemon=True
    )
    thread.start()
    try:
        pipe.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
            }
        )
        initialized = pipe.receive(lambda m: m.get("id") == 1, 5)["result"]
        assert initialized["capabilities"]["experimental"] == {"claude/channel": {}}
        assert "<channel source" in initialized["instructions"]
        pipe.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "subscriptions/listen",
                "params": {
                    "_meta": MODERN,
                    "notifications": {"resourceSubscriptions": ["orcheo://events"]},
                },
            }
        )
        acknowledged = pipe.receive(
            lambda m: m.get("method") == "notifications/subscriptions/acknowledged", 5
        )
        assert acknowledged["params"]["notifications"] == {
            "resourceSubscriptions": ["orcheo://events"]
        }
        # Give the follower time to open its stream.
        time.sleep(1)
        queued, _, _ = submit(service, published)
        service.cancel(TOKEN, queued["id"])
        started = time.monotonic()
        channel = pipe.receive(
            lambda m: m.get("method") == "notifications/claude/channel", 10
        )
        assert channel is not None and time.monotonic() - started < 5
        assert channel["params"]["meta"]["run_id"] == queued["id"]
        assert channel["params"]["meta"]["state"] == "cancelled"
        assert all(
            key.replace("_", "").isalnum() for key in channel["params"]["meta"]
        )
        assert queued["id"] in channel["params"]["content"]
        updated = pipe.receive(
            lambda m: m.get("method") == "notifications/resources/updated", 5
        )
        assert updated["params"] == {
            "_meta": {"io.modelcontextprotocol/subscriptionId": 2},
            "uri": "orcheo://events",
        }
    finally:
        pipe.input.close()
        thread.join(10)


def follow(monkeypatch, server, after):
    """Run the stdio server's event follower against a served API."""
    monkeypatch.setenv("ORCHEO_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ORCHEO_TOKEN", TOKEN)
    stop = threading.Event()
    events, cursors = queue.Queue(), queue.Queue()
    threading.Thread(
        target=stream_events,
        args=(after, stop, events.put, cursors.put),
        daemon=True,
    ).start()
    return stop, events, cursors


def test_the_follower_moves_to_the_new_epoch_after_a_restore(served, monkeypatch):
    service, published, server = served
    run, old_cursor = restore_past_a_cancel(service, published)
    stop, events, _ = follow(monkeypatch, server, old_cursor)
    try:
        event = events.get(timeout=10)
        assert (event["run"], event["state"], event["code"]) == (
            run,
            "unknown",
            "HISTORY_LOSS",
        )
    finally:
        stop.set()


def test_the_follower_misses_nothing_when_it_reconnects_before_any_event(
    served, monkeypatch
):
    service, published, server = served
    port = server.server_port
    stop, events, cursors = follow(monkeypatch, server, "latest")
    try:
        # The idle stream says where it started.
        assert cursors.get(timeout=10).endswith("-0")
        server.shutdown()
        server.server_close()
        missed, _, _ = submit(service, published)
        service.cancel(TOKEN, missed["id"])
        again = create_server(service, port=port, synthetic=True)
        thread = threading.Thread(target=again.serve_forever, daemon=True)
        thread.start()
        try:
            assert events.get(timeout=20)["run"] == missed["id"]
        finally:
            stop.set()
            again.shutdown()
            again.server_close()
            thread.join(timeout=10)
    finally:
        stop.set()


def test_waiting_requests_leave_threads_for_others(monkeypatch, request):
    # Four threads leave two for requests that wait, here one for each actor.
    monkeypatch.setenv("ORCHEO_API_THREADS", "4")
    monkeypatch.setenv("ORCHEO_MAX_STREAMS_PER_ACTOR", "1")
    service, published, server = request.getfixturevalue("served")
    tokens = {name: f"{name}-token-" + new_id() for name in ("one", "two", "three")}
    for name, token in tokens.items():
        service.change_grant(TOKEN, name, ["read"], token)
    queued, _, _ = submit(service, published)

    def send(method, path, token, body=None):
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=30
        )
        connection.request(
            method,
            path,
            None if body is None else json.dumps(body),
            {"Authorization": f"Bearer {token}"},
        )
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, response.getheader("Retry-After"), data

    def tool(name, arguments, token):
        call = {"name": name, "arguments": arguments}
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        status, _, reply = send("POST", "/mcp", token, message)
        assert status == 200
        return reply["result"]

    def held(count):
        deadline = time.monotonic() + 10
        while sum(service.waits.held.values()) != count:
            assert time.monotonic() < deadline, service.waits.held
            time.sleep(0.02)

    results = {}

    def hold(name, function, *args):
        thread = threading.Thread(
            target=lambda: results.update({name: function(*args)}), daemon=True
        )
        thread.start()
        return thread

    long_poll = "/events?after=latest&wait=25"
    get_run = {"run_id": queued["id"], "wait_seconds": 25}
    refused = lambda reply: (reply[0], reply[1], reply[2]["diagnostics"][0]["code"])  # noqa: E731
    first = hold("poll", send, "GET", long_poll, tokens["one"])
    held(1)
    # One actor's second wait is refused while there is still room.
    assert refused(send("GET", long_poll, tokens["one"])) == (429, "5", "STREAM_LIMIT")
    second = hold("run", tool, "get_run", get_run, tokens["two"])
    held(2)
    # Then every actor's is, over HTTP and at /mcp.
    assert refused(send("GET", long_poll, tokens["three"]))[2] == "STREAM_LIMIT"
    for name, arguments in [
        ("get_run", get_run),
        ("list_events", {"after": "latest", "wait_seconds": 25}),
    ]:
        result = tool(name, arguments, tokens["three"])
        assert result["isError"]
        [detail] = result["structuredContent"]["diagnostics"]
        assert detail["code"] == "STREAM_LIMIT" and detail["hint"]
    # Requests that don't wait are served.
    assert send("GET", "/workspace", tokens["three"])[0] == 200
    assert send("GET", "/events?after=latest", tokens["three"])[0] == 200
    assert not tool("get_run", {"run_id": queued["id"]}, tokens["three"])["isError"]

    service.cancel(TOKEN, queued["id"])
    first.join(10)
    second.join(10)
    assert [event["run"] for event in results["poll"][2]["data"]["events"]] == [
        queued["id"]
    ]
    assert results["run"]["structuredContent"]["state"] == "cancelled"
    # An ended wait frees its place.
    held(0)
    assert send("GET", "/events?after=latest&wait=1", tokens["one"])[0] == 200
