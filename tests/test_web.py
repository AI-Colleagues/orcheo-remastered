"""Checks for the production HTTP server: its limits and its public routes.

The limit checks run without PostgreSQL against a stand-in service. The
route enumeration needs a disposable database, as the API tests do.
"""

import http.client
import json
import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from orcheo.api import API, PUBLIC_SIGN_IN, SIGN_IN
from orcheo.auth import Auth
from orcheo.core import Diagnostic
from orcheo.web import PUBLIC_ROUTES, Limits, create_server, kernel_queue

TOKEN = "web-test-token"


class StubService:
    workspace = "default"

    def record_key_use(self, token):
        pass

    def workspace_status(self, token):
        if token != TOKEN:
            raise Diagnostic("ACCESS_DENIED", exit_code=3)
        return {"actor": "operator", "permissions": ["read"]}

    def list_runs(self, token, **query):
        if token != TOKEN:
            raise Diagnostic("ACCESS_DENIED", exit_code=3)
        return {"runs": [], "next": None}


def start(service, limits, auth=None):
    auth = auth or Auth(service, "http://127.0.0.1")
    instance = create_server(service, port=0, auth=auth, limits=limits)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            probe = socket.create_connection(("127.0.0.1", instance.server_port), 1)
        except OSError:
            time.sleep(0.02)
            continue
        # Finish one request and wait for the server to close, so the probe
        # no longer counts against the connection limit.
        probe.sendall(b"GET /ui/ HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        probe.settimeout(5)
        while probe.recv(65536):
            pass
        probe.close()
        time.sleep(0.05)
        break
    return instance, thread


@pytest.fixture
def limited():
    servers = []

    def make(service=None, /, **values):
        instance, thread = start(service or StubService(), Limits(**values))
        servers.append((instance, thread))
        return instance.server_port

    yield make
    for instance, thread in servers:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)


def raw(port):
    connection = socket.create_connection(("127.0.0.1", port), timeout=5)
    connection.settimeout(5)
    return connection


def read_reply(connection):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(65536)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value)
    while len(body) < length:
        chunk = connection.recv(65536)
        if not chunk:
            break
        body += chunk
    return head + b"\r\n\r\n" + body


def status_of(reply):
    return int(reply.split(b" ", 2)[1])


def closed(connection, within):
    connection.settimeout(within)
    try:
        while True:
            chunk = connection.recv(65536)
            if not chunk:
                return True
    except (TimeoutError, socket.timeout):
        return False
    except ConnectionResetError:
        return True


def request_bytes(path, token=None, body=None, keep_alive=True):
    lines = [f"{'POST' if body is not None else 'GET'} {path} HTTP/1.1", "Host: x"]
    if token:
        lines.append(f"Authorization: Bearer {token}")
    if body is not None:
        lines.append(f"Content-Length: {len(body)}")
    if not keep_alive:
        lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + (body or b"")


def test_limits_have_defaults_and_settings():
    limits = Limits.from_env({})
    assert limits == Limits()
    assert limits.report() == {
        "ORCHEO_MAX_BODY_BYTES": 2 * 1024 * 1024,
        "ORCHEO_READ_TIMEOUT": 30,
        "ORCHEO_KEEPALIVE_TIMEOUT": 5,
        "ORCHEO_MAX_CONNECTIONS": 200,
        "ORCHEO_MAX_STREAMS_PER_ACTOR": 5,
        "ORCHEO_MAX_STREAMS": 100,
        "ORCHEO_STREAM_LIFETIME": 3600,
        "ORCHEO_API_THREADS": 32,
    }
    assert Limits.from_env({"ORCHEO_MAX_CONNECTIONS": "50"}).connections == 50
    for bad in ("0", "-1", "ten", "1.5"):
        with pytest.raises(Diagnostic) as caught:
            Limits.from_env({"ORCHEO_READ_TIMEOUT": bad})
        assert caught.value.data["setting"] == "ORCHEO_READ_TIMEOUT"


def test_slow_headers_are_cut_off(limited):
    port = limited(read_seconds=1)
    silent = raw(port)
    partial = raw(port)
    partial.sendall(b"GET /workspace HTTP/1.1\r\nHost: x\r\n")
    assert closed(silent, 3)
    assert closed(partial, 3)


def test_slow_bodies_are_cut_off(limited):
    port = limited(read_seconds=1)
    connection = raw(port)
    connection.sendall(
        b"POST /runs HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
        + TOKEN.encode()
        + b"\r\nContent-Length: 100\r\n\r\n{"
    )
    reply = read_reply(connection)
    assert status_of(reply) == 408
    assert b"REQUEST_TIMEOUT" in reply
    assert closed(connection, 3)


def test_oversized_bodies_are_refused_unread(limited):
    port = limited(body=1000, keepalive_seconds=1)
    connection = raw(port)
    connection.sendall(request_bytes("/runs", TOKEN, b"x" * 2000)[: -2000 + 10])
    reply = read_reply(connection)
    assert status_of(reply) == 413 and b"PAYLOAD_LIMIT" in reply
    assert b"Connection: close" in reply
    assert closed(connection, 3)
    # The MCP endpoint allows twice the API's limit.
    connection = raw(port)
    connection.sendall(
        b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 1500\r\n\r\n"
        + b"x" * 1500
    )
    assert status_of(read_reply(connection)) == 401


@pytest.mark.parametrize(
    "path, body",
    [
        ("/runs", b"x" * 3_000_000),
        ("/mcp", b"x" * 6_000_000),
        ("/oauth/token", b"x" * 3_000_000),
        ("/hooks/x", b"x" * 3_000_000),
    ],
)
def test_a_client_still_sending_an_oversized_body_reads_the_413(limited, path, body):
    class Service(StubService):
        def identify(self, token):
            return {"actor": "operator", "permissions": ["read"]}

    port = limited(Service(), body=1000)
    # urllib and the CLI ask for the connection to close after one reply.
    for headers in ({}, {"Connection": "close"}):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request(
            "POST", path, body, {"Authorization": f"Bearer {TOKEN}", **headers}
        )
        response = connection.getresponse()
        assert response.status == 413
        response.read()
        connection.close()


@pytest.mark.parametrize(
    "line", ["PUT /", "GET /ui/", "PUT /hooks/x", "GET /events/stream", "POST /mcp"]
)
def test_a_body_nothing_reads_does_not_hold_the_connection(limited, line):
    # POST /mcp refuses the declared length at once, without reading it.
    port = limited(keepalive_seconds=1)
    connection = raw(port)
    length = 10_000_000
    connection.sendall(
        f"{line} HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n".encode()
    )
    read_reply(connection)
    # A byte of the body cancels Uvicorn's idle timer.
    connection.sendall(b"x")
    assert closed(connection, 4)


def test_a_body_that_arrives_after_its_reply_keeps_the_connection(limited):
    port = limited(keepalive_seconds=2)
    connection = raw(port)
    connection.sendall(b"PUT / HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\n")
    assert status_of(read_reply(connection)) == 405
    connection.sendall(b"body")
    time.sleep(0.5)
    connection.sendall(request_bytes("/workspace", TOKEN))
    assert status_of(read_reply(connection)) == 200


def test_idle_keep_alive_connections_close(limited):
    port = limited(keepalive_seconds=1)
    connection = raw(port)
    connection.sendall(request_bytes("/workspace", TOKEN))
    assert status_of(read_reply(connection)) == 200
    assert closed(connection, 3)


class LargeReplies(StubService):
    def __init__(self, size):
        self.size = size

    def workspace_status(self, token):
        return {**super().workspace_status(token), "blob": "x" * self.size}


@pytest.fixture
def buffered():
    """A server whose accepted sockets hold little, so that what a client
    hasn't read stays with the server."""
    servers = []

    def make(service, **values):
        instance, thread = start(service, Limits(**values))
        servers.append((instance, thread))
        instance.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        return instance

    yield make
    for instance, thread in servers:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)


def unread(port):
    """A client that has room for little of a reply until it reads."""
    connection = socket.socket()
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    connection.settimeout(5)
    connection.connect(("127.0.0.1", port))
    return connection


def released(instance, within):
    """Whether the server drops every connection within `within` seconds."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not instance.uvicorn.server_state.connections:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("size, requests", [(40_000, 50), (4_000_000, 1)])
def test_a_client_that_never_reads_its_replies_is_cut_off(buffered, size, requests):
    instance = buffered(LargeReplies(size), read_seconds=1, keepalive_seconds=1)
    connection = unread(instance.server_port)
    connection.sendall(request_bytes("/workspace", TOKEN) * requests)
    time.sleep(0.2)
    assert instance.uvicorn.server_state.connections
    assert released(instance, 4)
    connection.close()


def test_a_reply_too_small_to_pause_asyncio_by_default_is_timed_too(buffered):
    """What a socket can't take may be less than asyncio buffers before it
    pauses a writer, and closing an idle connection would wait for that. So
    the writer pauses as soon as anything is left."""
    instance = buffered(StubService())
    connection = raw(instance.server_port)
    connection.sendall(request_bytes("/workspace", TOKEN))
    assert status_of(read_reply(connection)) == 200
    [protocol] = instance.uvicorn.server_state.connections
    assert protocol.transport.get_write_buffer_limits() == (0, 0)
    connection.close()


def test_a_client_that_reads_slowly_is_not_cut_off(buffered):
    instance = buffered(LargeReplies(2_000_000), read_seconds=1)
    connection = unread(instance.server_port)
    connection.sendall(request_bytes("/workspace", TOKEN, keep_alive=False))
    started = time.monotonic()
    reply = b""
    while chunk := connection.recv(16384):
        reply += chunk
        time.sleep(0.02)
    connection.close()
    # Longer than a client may take none of it.
    assert time.monotonic() - started > 2
    assert len(reply) > 2_000_000 and reply.endswith(b"}")


def test_the_kernel_says_what_a_client_has_yet_to_take():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        client = unread(listener.getsockname()[1])
        server, _ = listener.accept()
    with client, server:
        transport = SimpleNamespace(get_extra_info=lambda name: server)
        assert kernel_queue(transport) == 0
        server.setblocking(False)
        sent = 0
        with pytest.raises(BlockingIOError):
            while True:
                sent += server.send(b"x" * 65536)
        assert kernel_queue(transport) > 0
        while sent:
            sent -= len(client.recv(65536))
        deadline = time.monotonic() + 5
        while kernel_queue(transport) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert kernel_queue(transport) == 0


def test_bytes_leaving_the_kernels_queue_count_as_the_client_reading(
    buffered, monkeypatch
):
    """Linux takes no more from the transport until a third of its send buffer
    has drained, so for a slow reader the transport's buffer can stand still
    for longer than the timeout."""
    held, taken = [10**9], [1]

    def draining(transport):
        held[0] -= taken[0]
        return held[0]

    monkeypatch.setattr("orcheo.web.kernel_queue", draining)
    instance = buffered(LargeReplies(4_000_000), read_seconds=0.2, keepalive_seconds=1)
    connection = unread(instance.server_port)
    connection.sendall(request_bytes("/workspace", TOKEN))
    time.sleep(0.2)
    assert instance.uvicorn.server_state.connections
    assert not released(instance, 1)
    taken[0] = 0
    assert released(instance, 2)
    connection.close()


def test_connections_beyond_the_limit_get_503(limited):
    port = limited(connections=3, read_seconds=30)
    admitted = [raw(port) for _ in range(3)]
    # Make sure the server has accepted them before the next one connects.
    for connection in admitted:
        connection.sendall(request_bytes("/ui/", None))
        assert status_of(read_reply(connection)) == 200
    extra = raw(port)
    extra.sendall(request_bytes("/workspace", TOKEN))
    reply = read_reply(extra)
    assert status_of(reply) == 503 and b"SERVICE_BUSY" in reply
    assert b"Retry-After: 5" in reply
    assert closed(extra, 3)
    # Signed-in requests on admitted connections are still answered.
    admitted[0].sendall(request_bytes("/workspace", TOKEN))
    assert status_of(read_reply(admitted[0])) == 200
    for connection in admitted:
        connection.close()
    time.sleep(0.2)
    fresh = raw(port)
    fresh.sendall(request_bytes("/workspace", TOKEN))
    assert status_of(read_reply(fresh)) == 200


def test_forwarded_addresses_count_only_from_loopback():
    auth = Auth(StubService(), "http://127.0.0.1", trust_forwarded=True)
    lines = ["203.0.113.9, 198.51.100.4"]
    assert auth.client_ip("127.0.0.1", lines) == "198.51.100.4"
    assert auth.client_ip("::1", lines) == "198.51.100.4"
    assert auth.client_ip("127.0.0.1", []) == "127.0.0.1"
    assert auth.client_ip("192.0.2.7", lines) == "192.0.2.7"
    untrusted = Auth(StubService(), "http://127.0.0.1")
    assert untrusted.client_ip("127.0.0.1", lines) == "127.0.0.1"


def test_the_last_forwarded_address_counts_across_header_lines():
    auth = Auth(StubService(), "http://127.0.0.1", trust_forwarded=True)
    auth.DENIALS = (1, 300)
    instance, thread = start(StubService(), Limits(), auth)
    try:

        def get(*forwarded):
            connection = http.client.HTTPConnection(
                "127.0.0.1", instance.server_port, timeout=5
            )
            connection.putrequest("GET", "/workspace")
            connection.putheader("Authorization", "Bearer wrong")
            for value in forwarded:
                connection.putheader("X-Forwarded-For", value)
            connection.endheaders()
            response = connection.getresponse()
            response.read()
            connection.close()
            return response.status

        # The client sent the first line, and the proxy added the second.
        assert get("203.0.113.9", "198.51.100.4") == 409
        assert get("198.51.100.4") == 429
        assert get("203.0.113.9") == 409
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)


def test_unsupported_methods_are_refused(limited):
    port = limited()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("PUT", "/workspace", headers={"Authorization": f"Bearer {TOKEN}"})
    response = connection.getresponse()
    assert response.status == 405 and response.getheader("Allow") == "GET, POST, PATCH, DELETE"
    response.read()
    connection.close()


def concrete(template):
    """A path for a template, with each parameter filled in."""
    return "/".join(
        "placeholder" if part.startswith("{") else part for part in template.split("/")
    )


@pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)
def test_no_route_outside_the_public_list_answers_without_a_token(tmp_path):
    from test_service import environment

    service, _, _ = environment(tmp_path)
    auth = Auth(service, "http://127.0.0.1")
    # This test fails many token checks from one address on purpose.
    auth.DENIALS = (10_000, 300)
    instance, thread = start(service, Limits(), auth)
    public = PUBLIC_ROUTES | PUBLIC_SIGN_IN
    routes = set(API.routes()) | set(SIGN_IN.routes()) | public
    # The documented public list, and nothing else, is reachable without
    # credentials. The table is the router, so it lists every route.
    assert {route for route in routes if route in public} == public
    try:
        for method, template in sorted(routes):
            if (method, template) in public:
                continue
            for token in (None, "not-a-valid-token"):
                connection = http.client.HTTPConnection(
                    "127.0.0.1", instance.server_port, timeout=10
                )
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                body = b"{}" if method == "POST" else None
                connection.request(method, concrete(template), body, headers)
                response = connection.getresponse()
                data = json.loads(response.read())
                connection.close()
                assert response.status == 409, (method, template, token)
                assert data["diagnostics"][0]["code"] == "ACCESS_DENIED"
        # Unknown paths and methods behave the same without a token.
        for method, path in [
            ("GET", "/nothing-here"),
            ("POST", "/ui/"),
            ("DELETE", "/runs/placeholder"),
        ]:
            connection = http.client.HTTPConnection(
                "127.0.0.1", instance.server_port, timeout=10
            )
            connection.request(method, path)
            response = connection.getresponse()
            assert response.status == 409, (method, path)
            response.read()
            connection.close()
        # MCP asks for authorization.
        connection = http.client.HTTPConnection(
            "127.0.0.1", instance.server_port, timeout=10
        )
        connection.request("POST", "/mcp", b"{}", {"Content-Type": "application/json"})
        response = connection.getresponse()
        assert response.status == 401
        assert "resource_metadata" in response.getheader("WWW-Authenticate")
        response.read()
        connection.close()
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)


def test_failed_token_checks_are_rate_limited(limited):
    auth = Auth(StubService(), "http://127.0.0.1")
    auth.DENIALS = (3, 300)
    instance, thread = start(StubService(), Limits(), auth)
    try:
        port = instance.server_port

        def get(path, token):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("GET", path, headers={"Authorization": f"Bearer {token}"})
            response = connection.getresponse()
            response.read()
            connection.close()
            return response.status, response.getheader("Retry-After")

        assert [get("/workspace", "wrong")[0] for _ in range(3)] == [409] * 3
        status, retry = get("/workspace", TOKEN)
        assert status == 429 and int(retry) >= 1
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("POST", "/mcp", b"{}", {"Authorization": "Bearer wrong"})
        response = connection.getresponse()
        assert response.status == 429
        response.read()
        connection.close()
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)
