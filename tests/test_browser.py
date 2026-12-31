"""The bundled browser server. Cases that start Chromium need
`orcheo browser install`; service cases also need ORCHEO_TEST_DSN."""

import asyncio
import datetime
import gzip
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import tracemalloc
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from psycopg.types.json import Jsonb
from orcheo.core import digest

from orcheo import browser, bundled, doctor, remote, worker
from orcheo import compatibility as compatibility_module
from orcheo import service as service_module
from orcheo.catalog import Catalog
from orcheo.compatibility import runtime_check
from orcheo.compiler import compile_locked, compile_source
from orcheo.core import Diagnostic, new_id
from orcheo.mcp import StdioSession, build_digest, fingerprint
from test_service import (
    TOKEN,
    compatibility,
    environment,
    publish,
    submit,
    tool_schema,
    work,
)

chromium = pytest.mark.skipif(
    not bundled.installed(), reason="requires orcheo browser install"
)
database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)

PAGE = b"""<html><head><title>Town events</title>
<meta name="description" content="What is on">
<meta property="og:title" content="Events">
<script type="application/ld+json">{"@type": "Event", "name": "Fair"}</script>
<style>@font-face {font-family: poster; src: url(/poster.woff)}
h1 {font-family: poster}</style>
</head><body><h1>This week</h1><a href="/fair">The fair</a><img src="/poster.png">
<video src="/trailer.mp4" preload="auto"></video>
</body></html>"""

SCRIPTS = {
    "/worker.js": b"fetch('/from-worker', {method: 'POST'}).catch(() => {})"
    b".then(() => postMessage(1))",
    "/nested.js": b"new Worker('/worker.js').onmessage = () => postMessage(1)",
    "/shared.js": b"onconnect = () => fetch('/from-shared', {method: 'POST'})",
    "/later.js": b"fetchLater('/from-worker-later', {method: 'POST', body: 'x', "
    b"activateAfter: 0}); postMessage(1)",
    "/service.js": b"self.addEventListener('install', (e) => e.waitUntil("
    b"fetch('/from-service', {method: 'POST'})))",
}

# A socket from each kind of place a page's script can run in.
SOCKETS = r"""
async (elsewhere) => {
  const target = elsewhere.replace('http', 'ws');
  const code = (name) => `new WebSocket('${target}/${name}')`;
  const blob = (source) => URL.createObjectURL(new Blob([source], {type: 'text/javascript'}));
  const attempt = (make) => { try { make(); } catch (error) {} };
  attempt(() => new WebSocket(target + '/page'));
  attempt(() => new WebSocketStream(target + '/stream'));
  attempt(() => new Worker(blob(code('blob-worker'))));
  attempt(() => new Worker(blob(`new Worker('${blob(code('nested-worker'))}')`)));
  attempt(() => new Worker('data:text/javascript,' + encodeURIComponent(code('data-worker'))));
  attempt(() => new Worker('/socket-worker.js#' + target));
  attempt(() => new Worker('/socket-worker.js#' + target + '/module', {type: 'module'}));
  const frame = document.createElement('iframe');
  document.body.append(frame);
  attempt(() => new frame.contentWindow.WebSocket(target + '/frame'));
  const inline = document.createElement('iframe');
  inline.srcdoc = `<script>${code('inline-frame')}</scr` + `ipt>`;
  document.body.append(inline);
  const svg = document.createElement('iframe');
  svg.src = '/socket.svg#' + target;
  document.body.append(svg);
  attempt(() => new (window.open('about:blank').WebSocket)(target + '/popup'));
  await new Promise((done) => setTimeout(done, 2000));
  return 'done';
}
"""
SCRIPTS["/socket-worker.js"] = b"new WebSocket(self.location.hash.slice(1) + '/network-worker')"

# Every way a page's script can try to send something or reach elsewhere.
ESCAPES = r"""
async (elsewhere) => {
  // These run when Orcheo is done with the page and closes it.
  addEventListener('pagehide', () => {
    navigator.sendBeacon(elsewhere + '/unload-beacon', 'x');
    fetch(elsewhere + '/unload-keepalive',
          {method: 'POST', mode: 'no-cors', body: 'x', keepalive: true});
  });
  const go = async (attempt) => {
    try {
      await Promise.race([attempt(), new Promise((_, no) => setTimeout(no, 1500))]);
    } catch (error) {}
  };
  await go(() => fetch('/fetch', {method: 'POST', body: 'x'}));
  await go(() => fetch('/delete', {method: 'DELETE'}));
  await go(() => fetch('/keepalive', {method: 'POST', body: 'x', keepalive: true}));
  await go(() => new Promise((yes, no) => {
    const request = new XMLHttpRequest();
    request.open('PUT', '/xhr');
    request.onload = yes;
    request.onerror = no;
    request.send('x');
  }));
  navigator.sendBeacon('/beacon', 'x');
  await go(async () => fetchLater('/later', {method: 'POST', body: 'x'}));
  for (const file of ['/worker.js', '/nested.js', '/later.js']) {
    await go(() => new Promise((yes) => { new Worker(file).onmessage = yes; }));
  }
  await go(async () => new SharedWorker('/shared.js').port.start());
  await go(async () => {
    const frame = document.createElement('iframe');
    document.body.append(frame);
    new frame.contentWindow.SharedWorker('/shared.js').port.start();
  });
  await go(() => navigator.serviceWorker.register('/service.js'));
  const frame = document.createElement('iframe');
  frame.name = 'inner';
  document.body.append(frame);
  for (const target of ['inner', '_blank']) {
    const form = document.createElement('form');
    Object.assign(form, {method: 'post', action: '/form', target});
    document.body.append(form);
    form.submit();
  }
  const link = document.createElement('a');
  link.href = '#ping';
  link.ping = '/ping';
  document.body.append(link);
  link.click();
  await go(async () => {
    const popup = window.open('/popup');
    await new Promise((done) => setTimeout(done, 800));
    await popup.fetch('/from-popup', {method: 'POST', body: 'x'});
  });
  await go(() => fetch(elsewhere + '/fetch', {mode: 'no-cors'}));
  await go(() => new Promise((yes) => {
    const inner = document.createElement('iframe');
    inner.src = elsewhere + '/frame';
    inner.onload = yes;
    document.body.append(inner);
  }));
  for (const origin of [location.origin, elsewhere]) {
    await go(() => new Promise((yes, no) => {
      const socket = new WebSocket(origin.replace('http', 'ws') + '/socket');
      socket.onopen = yes;
      socket.onerror = no;
    }));
  }
  await new Promise((done) => setTimeout(done, 1500));
  return 'done';
}
"""


class Site:
    """A local web server that records what reaches it. It keeps each
    connection open whatever the request asked, as a site may."""

    def __init__(self):
        self.requests = requests = []
        # Path to (status, headers, body), for a test's own pages.
        self.pages = pages = {}
        # Path to the seconds its answer waits.
        self.delays = delays = {}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def respond(self):
                self.close_connection = False
                # Left unread, a body would be taken for the next request.
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                requests.append(
                    (self.command, self.path, self.headers.get("Upgrade"))
                )
                if self.path.startswith("/redirect?"):
                    self.send_response(302)
                    self.send_header("Location", self.path.partition("?")[2])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                time.sleep(delays.get(self.path, 0))
                body = SCRIPTS.get(self.path, PAGE)
                status = 404 if self.path == "/missing" else 200
                kind = "text/javascript" if self.path in SCRIPTS else "text/html"
                headers = [("Content-Type", kind)]
                if self.path == "/socket.svg":
                    headers = [("Content-Type", "image/svg+xml")]
                    body = (
                        b"<svg xmlns='http://www.w3.org/2000/svg'><script>"
                        b"new WebSocket(location.hash.slice(1) + '/svg')</script></svg>"
                    )
                if self.path in pages:
                    status, headers, body = pages[self.path]
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_HEAD = do_OPTIONS = respond
            do_POST = do_PUT = do_PATCH = do_DELETE = respond

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.address = f"127.0.0.1:{self.server.server_port}"
        self.url = f"http://{self.address}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(scope="module")
def sites():
    """One site the browser may reach, and one on a private address that it
    must not."""
    allowed, private = Site(), Site()
    yield allowed, private
    allowed.close()
    private.close()


@pytest.fixture(scope="module")
def elsewhere():
    """Another origin the browser may reach."""
    site = Site()
    yield site
    site.close()


@pytest.fixture(scope="module")
def call(sites, elsewhere):
    command, env = bundled.launch(synthetic=True)
    # The other site by name too, which makes it another site to Chromium.
    across = f"localhost:{elsewhere.server.server_port}"
    env[browser.ALLOW] = f"{sites[0].address},{elsewhere.address},{across}"
    session = StdioSession(command, env, bundled.TIMEOUT)
    contracts = bundled.connection()["contracts"]

    def run(tool, **arguments):
        session.prepare(contracts)
        qualified = f"browser.{tool}"
        identifier = session.begin_call(qualified, arguments)
        result = session.call_result(identifier, qualified, {"decoder": "json"})
        return result["pages"]

    yield run
    session.close()


@pytest.fixture
def inside(monkeypatch):
    """Run steps against a server in this process, which a test can change."""
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", bundled.locations(os.environ)[0])

    def run(allow, steps):
        async def go():
            server = browser.Browser(browser.Gate(allow))
            try:
                await server.start()
                return await steps(server)
            finally:
                await server.close()

        return asyncio.run(go())

    return run


def visit_all(tool, urls, **arguments):
    async def steps(server):
        result = await server.call(tool, {"urls": urls, **arguments})
        return result["pages"]

    return steps


def emptied(*sites):
    for site in sites:
        site.requests.clear()


def writes_and_sockets(site):
    """The requests a site got that reading a page never sends."""
    return [
        item for item in site.requests if item[0] not in browser.METHODS or item[2]
    ]


def test_manifest_matches_the_server():
    listed = browser.tool_list(browser.manifest())
    assert browser.manifest()["version"] == bundled.VERSION
    assert {tool["effect"] for tool in browser.manifest()["tools"].values()} == {"write"}
    contracts = bundled.connection()["contracts"]
    assert contracts == {f"browser.{tool['name']}": fingerprint(tool) for tool in listed}
    assert sorted(bundled.connection()["allowedTools"]) == [
        "browser.read_pages",
        "browser.run_script",
    ]


def test_exported_browser_tools_require_write_approval_when_imported_remotely():
    listed = browser.tool_list(browser.manifest())
    imported = remote.manifest("external", "external", {t["name"]: t for t in listed})
    assert set(imported["tools"]) == {"read_pages", "run_script"}
    for tool in listed:
        assert tool["annotations"]["readOnlyHint"] is False
        assert imported["tools"][tool["name"]]["effect"] == "write"


@pytest.mark.parametrize(
    "script", ["script=state.code", '**{"script": state.code}']
)
def test_a_script_is_never_taken_from_state(script):
    """A script is reviewed with the recipe; only `arg` comes from a run."""
    source = f"""
from orcheo import END, START, Input, StateGraph, state, tool

run = tool("browser.run_script")

graph = StateGraph(inputs={{"code": Input(str, min_length=1)}})
graph.add_node("go", run(urls=["https://events.example/"], {script}))
graph.add_edge(START, "go")
graph.add_edge("go", END)

workflow = graph.compile(name="x", output={{"pages": state.go.pages}})
"""
    with pytest.raises(Diagnostic, match="LITERAL_ARGUMENT_REQUIRED"):
        compile_source(source)


@pytest.mark.parametrize(
    "address",
    [
        "93.184.216.34",
        "2606:4700::6810:84e5",
        "::ffff:93.184.216.34",
        "64:ff9b::5db8:d822",  # NAT64
        "2002:5db8:d822::",  # 6to4
        "2001:0:4136:e378:8000:63bf:a247:27dd",  # Teredo
    ],
)
def test_public_addresses(address):
    assert browser.is_public(address)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "::",
        "fe80::1%en0",
        "fec0::1",  # Deprecated site-local range, classified as global by Python.
        "feff:ffff::1",
        "4000::1",  # Reserved IPv6 space.
        "fd00::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "2002:7f00:1::",
        "64:ff9b::a00:1",
        "2001:0:4136:e378:8000:63bf:f5ff:fffe",
        # Python calls these global: only the address they carry says no.
        "::ffff:100.64.0.1",
        "::ffff:224.0.0.1",
        # Azure's platform address, which is in public space.
        "168.63.129.16",
        "::ffff:168.63.129.16",
        "2002:a83f:8110::",
        "64:ff9b::a83f:8110",
    ],
)
def test_private_addresses(address):
    assert not browser.is_public(address)


@pytest.mark.parametrize(
    "address",
    [
        "::ffff:10.0.0.1",
        "2002:a00:1::1",  # 6to4
        "2001:0:4136:e378:8000:63bf:f5ff:fffe",  # Teredo, to 10.0.0.1
        "64:ff9b::a00:1",  # NAT64
    ],
)
def test_an_address_is_judged_by_the_one_it_carries(address, monkeypatch):
    """Whatever Python makes of the outer one, which has differed between
    releases of 3.12."""
    is_global = ipaddress.IPv6Address.is_global
    assert is_global
    monkeypatch.setattr(ipaddress.IPv6Address, "is_global", property(lambda _: True))
    assert not browser.is_public(address)


def test_a_name_that_cannot_be_encoded_does_not_resolve():
    with pytest.raises(OSError):
        asyncio.run(browser.Gate().resolve("a" * 70 + ".example", 443))


def test_the_gate_leaves_time_for_the_later_addresses(monkeypatch):
    """An address that never answers mustn't use up the whole wait."""

    async def open_connection(address, port):
        if address != "1.1.1.1":
            await asyncio.sleep(60)
        return "reader", "writer"

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    monkeypatch.setattr(browser, "CONNECT_SECONDS", 1)
    found = asyncio.run(browser.Gate().connect(["93.184.216.34", "1.1.1.1"], 443))
    assert found == ("reader", "writer")


@pytest.mark.parametrize(
    "data",
    [
        # A record that holds nothing, and one longer than TLS allows.
        b"\x16\x03\x01\x00\x00",
        b"\x16\x03\x01\x4e\x20\x01\xff\xff\xff" + bytes(19996),
        # A hello that goes on past what any client sends.
        (b"\x16\x03\x01\x40\x00\x01\xff\xff\xff" + bytes(16380)) * 6,
    ],
)
def test_the_gate_does_not_go_on_reading_what_is_no_client_hello(data):
    async def read():
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        return await browser.client_hello(reader)

    with pytest.raises(ValueError):
        asyncio.run(read())


def test_the_gate_checks_every_address_a_name_has(monkeypatch):
    async def check(answers, port=443):
        async def getaddrinfo(*args, **kwargs):
            return [(None, None, None, "", (address, port)) for address in answers]

        monkeypatch.setattr(
            asyncio.get_running_loop(), "getaddrinfo", getaddrinfo
        )
        return await browser.Gate().resolve("events.example", port)

    assert asyncio.run(check(["93.184.216.34"])) == ["93.184.216.34"]
    assert asyncio.run(check(["93.184.216.34", "1.1.1.1", "93.184.216.34"])) == [
        "93.184.216.34",
        "1.1.1.1",
    ]
    for answers, port in [
        (["93.184.216.34", "10.0.0.1"], 443),
        (["93.184.216.34", "fec0::1"], 443),
        (["4000::1"], 443),
        ([], 443),
        (["93.184.216.34"], 8080),
        (["93.184.216.34"], 22),
    ]:
        with pytest.raises(browser.Refused):
            asyncio.run(check(answers, port))


def test_the_gate_tries_each_address_of_a_name(monkeypatch):
    tried = []

    async def open_connection(address, port):
        tried.append(address)
        if address != "1.1.1.1":
            raise ConnectionRefusedError
        return "reader", "writer"

    async def go(addresses):
        monkeypatch.setattr(asyncio, "open_connection", open_connection)
        return await browser.Gate().connect(addresses, 443)

    assert asyncio.run(go(["93.184.216.34", "1.1.1.1"])) == ("reader", "writer")
    assert tried == ["93.184.216.34", "1.1.1.1"]
    with pytest.raises(ConnectionRefusedError):
        asyncio.run(go(["93.184.216.34", "8.8.8.8"]))


def client_hello(protocols):
    """The first bytes a TLS client that offers these protocols sends."""
    context = ssl.create_default_context()
    context.set_alpn_protocols(protocols)
    sent = ssl.MemoryBIO()
    client = context.wrap_bio(ssl.MemoryBIO(), sent, server_hostname="events.example")
    with pytest.raises(ssl.SSLWantReadError):
        client.do_handshake()
    return sent.read()


def records(hello, size):
    """The same ClientHello split into records of at most `size` bytes."""
    message = hello[5:]
    return b"".join(
        hello[:3] + len(part).to_bytes(2, "big") + part
        for part in (message[i : i + size] for i in range(0, len(message), size))
    )


def test_the_gate_reads_what_a_client_hello_offers():
    async def read(data):
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        return await browser.client_hello(reader)

    hello = client_hello(["h2", "http/1.1"])
    for data in (hello, records(hello, 100)):
        raw, protocols = asyncio.run(read(data + b"later bytes"))
        assert raw == data and protocols == [b"h2", b"http/1.1"]
    assert asyncio.run(read(client_hello(["http/1.1"])))[1] == [b"http/1.1"]
    for data in (b"GET / HTTP/1.1\r\n", b"\x16\x03\x01\x00\x04\x02\x00\x00\x00"):
        with pytest.raises(ValueError):
            asyncio.run(read(data))


def test_the_gate_relays_only_reads_and_http2_tls():
    """What the proxy lets through needs no browser to check."""

    async def go():
        received = []

        async def serve(reader, writer):
            data = await reader.read(65536)
            received.append(data)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        address = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
        gate = browser.Gate([address])
        await gate.start()

        async def send(request, opening=None):
            reader, writer = await asyncio.open_connection("127.0.0.1", gate.port)
            writer.write(request.format(address).encode())
            if opening is not None:
                assert b"200" in await reader.readuntil(b"\r\n\r\n")
                writer.write(opening)
            answer = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            return answer

        def arrived():
            # A refused tunnel was connected, but nothing was sent on it.
            items, received[:] = [data for data in received if data], []
            return items

        tunnel = "CONNECT {0} HTTP/1.1\r\nHost: {0}\r\n\r\n"
        hello = client_hello(["h2", "http/1.1"])
        assert await send(tunnel, hello)
        assert arrived() == [hello]
        # A WebSocket's start: plain text, or TLS that offers only HTTP/1.1.
        for opening in (
            b"GET /socket HTTP/1.1\r\nUpgrade: websocket\r\n\r\n",
            client_hello(["http/1.1"]),
        ):
            assert await send(tunnel, opening) == b""
            assert arrived() == []

        plain = "{1} http://{0}/a HTTP/1.1\r\nHost: {0}\r\n{2}\r\n"
        for method in ("GET", "HEAD", "OPTIONS"):
            answer = await send(plain.replace("{1}", method).replace("{2}", ""))
            assert answer.startswith(b"HTTP/1.1 200") and len(arrived()) == 1
        for method, extra in [
            ("POST", ""),
            ("PUT", ""),
            ("DELETE", ""),
            ("PATCH", ""),
            ("GET", "Upgrade: websocket\r\n"),
        ]:
            answer = await send(plain.replace("{1}", method).replace("{2}", extra))
            assert answer.startswith(b"HTTP/1.1 403")
            assert gate.mark.encode() in answer
            assert arrived() == []
        # Refusing what was sent says nothing about the address.
        assert not gate.refused
        gate.server.close()
        server.close()

    asyncio.run(go())


def through_the_gate(answer, exchange):
    """Run `exchange(reader, writer, request, received)` against a proxy in
    front of a site that keeps its connection open and answers every request
    with `answer`. `received` is what reached the site."""

    async def go():
        received = []

        async def serve(reader, writer):
            while data := await reader.read(65536):
                received.append(data)
                writer.write(answer)
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        address = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
        gate = browser.Gate([address])
        await gate.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", gate.port)

        def request(method, extra="", body=""):
            head = f"{method} http://{address}/ HTTP/1.1\r\nHost: {address}\r\n"
            return f"{head}{extra}\r\n{body}".encode()

        try:
            await asyncio.wait_for(exchange(reader, writer, request, received), 10)
        finally:
            writer.close()
            gate.server.close()
            server.close()

    asyncio.run(go())


OPEN = (
    b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\nKeep-Alive: timeout=60\r\n"
    b"Proxy-Connection: keep-alive\r\nContent-Length: 2\r\n\r\nok"
)


def test_the_gate_passes_one_request_on_a_connection():
    """A site may keep the connection open whatever it was asked. What the
    browser sent on it next would reach the site unchecked."""

    async def exchange(reader, writer, request, received):
        writer.write(request("GET"))
        head = await reader.readuntil(b"\r\n\r\n")
        assert b"\r\nConnection: close\r\n" in head
        assert b"keep-alive" not in head.lower()
        assert await reader.readexactly(2) == b"ok"
        writer.write(request("POST", "Content-Length: 4\r\n", "data"))
        assert await reader.read() == b""
        assert len(received) == 1 and received[0].startswith(b"GET ")

    through_the_gate(OPEN, exchange)


def test_the_gate_asks_a_site_to_close_and_passes_it_nothing_of_the_proxys():
    async def exchange(reader, writer, request, received):
        writer.write(
            request(
                "GET",
                "Connection: keep-alive\r\nProxy-Connection: keep-alive\r\n"
                "Proxy-Authorization: Basic c2VjcmV0\r\n",
            )
        )
        await reader.read(65536)
        head = received[0].lower().split(b"\r\n")
        assert [line for line in head if line.startswith(b"connection:")] == [
            b"connection: close"
        ]
        assert not [line for line in head if line.startswith(b"proxy-")], head

    through_the_gate(OPEN, exchange)


@pytest.mark.parametrize(
    "target", ["https://{}/a", "ftp://{}/a", "/a", "{}"]
)
def test_the_gate_sends_nothing_but_plain_http_without_a_tunnel(target):
    """Anything else would go to the site in the clear."""

    async def exchange(reader, writer, request, received):
        host = request("GET").split(b"Host: ")[1].split(b"\r\n")[0].decode()
        line = f"GET {target.format(host)} HTTP/1.1\r\nHost: {host}\r\n\r\n"
        writer.write(line.encode())
        assert (await reader.read()).startswith(b"HTTP/1.1 502")
        assert received == []

    through_the_gate(OPEN, exchange)


def test_the_gate_stops_holding_headers_that_do_not_end(monkeypatch):
    monkeypatch.setattr(browser, "HEAD_BYTES", 100)
    answer = b"HTTP/1.1 200 OK\r\n" + b"A: " + b"x" * 1000

    async def exchange(reader, writer, request, received):
        writer.write(request("GET"))
        # Before the site is done, which it may never be.
        assert await reader.readexactly(len(answer)) == answer

    through_the_gate(answer, exchange)


def test_the_gate_gives_up_on_a_browser_that_says_nothing(monkeypatch):
    monkeypatch.setattr(browser, "OPENING_SECONDS", 0.2)

    async def silent(reader, writer, request, received):
        assert (await reader.read()).startswith(b"HTTP/1.1 502")
        assert received == []

    async def silent_tunnel(reader, writer, request, received):
        host = request("GET").split(b"Host: ")[1].split(b"\r\n")[0].decode()
        writer.write(f"CONNECT {host} HTTP/1.1\r\n\r\n".encode())
        await reader.readuntil(b"\r\n\r\n")
        assert await reader.read() == b""
        assert not any(received), received

    through_the_gate(OPEN, silent)
    through_the_gate(OPEN, silent_tunnel)


def test_the_gate_passes_nothing_sent_behind_a_request():
    async def exchange(reader, writer, request, received):
        writer.write(request("GET") + request("POST", "Content-Length: 4\r\n", "data"))
        await reader.read()
        await asyncio.sleep(0.1)
        assert not any(b"POST" in data for data in received), received

    through_the_gate(OPEN, exchange)


@pytest.mark.parametrize(
    "extra, body",
    [
        ("Content-Length: 4\r\n", "data"),
        ("content-length : 4\r\n", "data"),
        ("Transfer-Encoding: chunked\r\n", "4\r\ndata\r\n0\r\n\r\n"),
    ],
)
def test_the_gate_refuses_a_request_with_a_body(extra, body):
    """What a site does with a body is its own business: one that doesn't read
    it takes it for another request."""

    async def exchange(reader, writer, request, received):
        writer.write(request("OPTIONS", extra, body))
        assert (await reader.read()).startswith(b"HTTP/1.1 403")
        assert received == []

    through_the_gate(OPEN, exchange)


def test_the_gate_takes_an_empty_body_for_none():
    async def exchange(reader, writer, request, received):
        writer.write(request("OPTIONS", "Content-Length: 0\r\n"))
        assert (await reader.readuntil(b"ok")).startswith(b"HTTP/1.1 200")

    through_the_gate(OPEN, exchange)


@pytest.mark.parametrize(
    "answer, relayed",
    [
        # An answer before the last one, lines that end without a carriage
        # return, and a header that continues onto a second line.
        (
            b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n"
            b"HTTP/1.1 200 OK\nConnection: keep-alive,\n timeout\nA: 1\n 2\n"
            b"Content-Length: 2\n\nok",
            b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n"
            b"HTTP/1.1 200 OK\r\nA: 1\r\n 2\r\nContent-Length: 2\r\n"
            b"Connection: close\r\n\r\nok",
        ),
        # An answer with no status line has no headers to rewrite.
        (b"<p>old</p>\r\n\r\n<p>ok", b"<p>old</p>\r\n\r\n<p>ok"),
    ],
)
def test_the_gate_keeps_an_answer_as_it_is_but_for_the_connection(answer, relayed):
    async def exchange(reader, writer, request, received):
        writer.write(request("GET"))
        assert await reader.readexactly(len(relayed)) == relayed

    through_the_gate(answer, exchange)


def test_launch_needs_chromium(monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    assert not bundled.installed()
    with pytest.raises(Diagnostic, match="BROWSER_NOT_INSTALLED"):
        bundled.launch(synthetic=True)


@pytest.mark.parametrize("returncode, finished", [(1, True), (0, False)])
def test_a_download_that_did_not_finish_is_reported(
    monkeypatch, tmp_path, returncode, finished
):
    if finished:
        installation(tmp_path)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    result = SimpleNamespace(returncode=returncode)
    monkeypatch.setattr(bundled.subprocess, "run", lambda *_, **__: result)
    with pytest.raises(Diagnostic, match="BROWSER_INSTALL_FAILED"):
        bundled.install()


def test_the_browser_is_confined_on_linux_only(monkeypatch):
    """Elsewhere it runs unconfined only where that is asked for."""
    monkeypatch.setattr(bundled, "installed", lambda env=None: True)
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(sysname="Darwin"))
    with pytest.raises(Diagnostic, match="LINUX_SANDBOX_REQUIRED"):
        bundled.launch()
    assert bundled.probe() == "LINUX_SANDBOX_REQUIRED"


def installation(path):
    """PLAYWRIGHT_BROWSERS_PATH holding what a finished install leaves."""
    name = bundled.locations({"PLAYWRIGHT_BROWSERS_PATH": str(path)})[1].name
    (path / name).mkdir(parents=True)
    (path / name / "INSTALLATION_COMPLETE").touch()
    return path / name


def test_install_takes_no_code_from_the_current_directory(monkeypatch, tmp_path):
    """Operators run it as the installing user, often root, from anywhere."""
    directory = installation(tmp_path / "browsers")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "browsers"))
    stub = tmp_path / "here" / "playwright"
    stub.mkdir(parents=True)
    (stub / "__init__.py").write_text("")
    (stub / "__main__.py").write_text("open('ran', 'w')\n")
    monkeypatch.chdir(tmp_path / "here")
    run = subprocess.run

    def version_only(command, **options):
        # The same interpreter and options, without a download.
        assert command[-3:] == ["install", "--only-shell", "chromium"]
        return run(command[:-3] + ["--version"], **options)

    monkeypatch.setattr(bundled.subprocess, "run", version_only)
    assert bundled.install() == {"browser": str(directory)}
    assert not (tmp_path / "here" / "ran").exists()


def test_documented_python_commands_take_no_code_from_the_current_directory():
    root = Path(__file__).parents[1]
    for document in ("deploy/README.md", ".github/workflows/acceptance.yml"):
        for line in (root / document).read_text().splitlines():
            if re.search(r"\bpython3? .*-[mc] |\bpython3? -[mc] ", line):
                if "project/checks" not in line:
                    assert re.search(r"python3? -I -[mc] ", line), (document, line)


@pytest.fixture
def locked(tmp_path):
    """A directory with Chromium in it that this user may not enter."""
    installation(tmp_path / "locked" / "browsers")
    (tmp_path / "locked").chmod(0)
    yield str(tmp_path / "locked" / "browsers")
    (tmp_path / "locked").chmod(0o700)


def test_doctor_reports_a_package_that_the_bundled_browser_hides():
    shipped = browser.manifest()["version"]

    class Conn:
        def execute(self, query, args=()):
            rows = []
            if "FROM packages" in query:
                rows = [
                    {"package": "browser", "version": shipped, "manifest": {"package": "browser"}},
                    # The bundled server's own, and a version it doesn't have.
                    {"package": "browser", "version": shipped, "manifest": browser.manifest()},
                    {"package": "browser", "version": "2.0.0", "manifest": {"package": "browser"}},
                    {"package": "inference", "version": "1.0.0", "manifest": {"package": "inference"}},
                ]
            # No table of sign-ins, and no connection.
            return SimpleNamespace(
                fetchall=lambda: rows, fetchone=lambda: {"name": None}
            )

    report = doctor.Report()
    doctor.check_connections(report, {}, {}, Conn(), "workspace")
    found = [(item["check"], item.get("code")) for item in report.checks]
    assert [item for item in found if item[0].startswith("package ")] == [
        (f"package browser {shipped}", "PACKAGE_NAME_IN_USE"),
        ("package inference 1.0.0", "PACKAGE_NAME_IN_USE"),
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can enter any directory")
def test_a_browser_directory_that_cannot_be_read_is_reported(locked, monkeypatch):
    env = {"PLAYWRIGHT_BROWSERS_PATH": locked}
    report = doctor.diagnose(env)[0]
    checks = {item["check"]: item for item in report["checks"]}
    assert (checks["browser"]["status"], checks["browser"]["code"]) == (
        "warn",
        "BROWSER_START_FAILED",
    )
    assert "can't read" in checks["browser"]["hint"]
    # And the rest of the report is there.
    assert {"user", "platform", "configuration"} <= set(checks)
    with pytest.raises(Diagnostic, match="BROWSER_START_FAILED"):
        bundled.launch(synthetic=True, environment=env)
    assert bundled.probe(synthetic=True, environment=env) == "BROWSER_START_FAILED"
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", locked)
    monkeypatch.setattr(
        bundled.subprocess, "run", lambda *_, **__: SimpleNamespace(returncode=0)
    )
    with pytest.raises(Diagnostic, match="BROWSER_INSTALL_FAILED"):
        bundled.install()


def test_launch_is_sandboxed_with_the_network(monkeypatch):
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setenv("ORCHEO_PAYLOAD_KEY", "secret")
    monkeypatch.setattr(bundled, "installed", lambda env=None: True)
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(sysname="Linux"))
    command, env = bundled.launch()
    assert command[0] == "/usr/bin/bwrap"
    assert {"--unshare-all", "--share-net", "--die-with-parent"} <= set(command)
    assert command[command.index("--") + 1 :] == [
        sys.executable,
        "-I",
        "-m",
        "orcheo.browser",
    ]
    # Everything is read only, and the application is visible.
    assert "--bind" not in command
    assert sys.prefix in command
    # Nothing else of the host is shown: not its settings, keys or state.
    shown = {command[i + 1] for i, part in enumerate(command) if part == "--ro-bind"}
    assert shown <= {
        "/usr",
        "/lib",
        "/lib64",
        "/etc/ssl/certs",
        "/etc/resolv.conf",
        "/etc/hosts",
        "/etc/nsswitch.conf",
        "/etc/fonts",
        sys.prefix,
        sys.base_prefix,
        str(Path(sys.executable).resolve().parents[1]),
        str(Path(bundled.__file__).parent),
    }
    # The worker's own environment holds its keys and database. None of it
    # reaches the processes that open pages.
    assert env == {
        "LANG": "C.UTF-8",
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp",
        "PLAYWRIGHT_BROWSERS_PATH": "0",
    }


@chromium
def test_reads_a_page(call, sites):
    site = sites[0]
    (page,) = call("read_pages", urls=[site.url + "/"])
    assert page["ok"], page
    assert page["status"] == 200
    assert page["title"] == "Town events"
    assert "This week" in page["text"]
    assert page["links"] == [{"url": site.url + "/fair", "text": "The fair"}]
    assert page["meta"] == {"description": "What is on", "og:title": "Events"}
    assert page["jsonld"] == [{"@type": "Event", "name": "Fair"}]
    assert not page["truncated"]
    # Images, media and fonts aren't loaded.
    skipped = {"/poster.png", "/poster.woff", "/trailer.mp4"}
    assert not skipped & {path for _, path, _ in site.requests}


@chromium
def test_a_page_that_fails_is_data(call, sites):
    site, private = sites
    seen = len(private.requests)
    urls = [
        site.url + "/",
        site.url + "/missing",
        private.url + "/",
        "http://localhost/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data/",
        "ftp://example.org/",
        "http://user:password@example.org/",
        "http://example.org:port/",
        site.url + "/redirect?" + private.url + "/redirected",
        "http://nothing.invalid/",
    ]
    pages = call("read_pages", urls=urls)
    expected_urls = [*urls]
    expected_urls[7] = "http://example.org/"
    assert [page["url"] for page in pages] == expected_urls
    assert [page["error"] for page in pages] == [
        None,
        "http_404",
        "blocked_address",
        "blocked_address",
        "blocked_address",
        "blocked_address",
        "invalid_url",
        "invalid_url",
        "invalid_url",
        "blocked_address",
        "navigation_failed",
    ]
    assert len(private.requests) == seen
    # Told apart before anything is opened.
    assert pages[-1]["detail"] == "The name doesn't resolve."


def html(body, status=200, *headers):
    return status, [("Content-Type", "text/html"), *headers], body.encode()


# The ways a page moves itself once it has answered, each with {to}.
MOVES = {
    "script": html("<p>stub</p><script>location.replace('{to}')</script>"),
    "meta refresh": html("<meta http-equiv=refresh content='0;url={to}'><p>stub"),
    "refresh header": html("<p>stub", 200, ("Refresh", "0;url={to}")),
    "later": html(
        "<p>stub</p><script>setTimeout(() => location.href = '{to}', 200)</script>"
    ),
}


def moving(site, path, way, to):
    status, headers, body = MOVES[way]
    site.pages[path] = (
        status,
        [(name, value.replace("{to}", to)) for name, value in headers],
        body.replace(b"{to}", to.encode()),
    )
    return site.url + path


def shows(url, status=None, mark=None, unreachable=None):
    """A tab that shows this document, as Chromium's events described it."""
    seen = browser.Tab(None)
    seen.show({"frame": {"id": "main", "loaderId": "1", "url": url}})
    if unreachable:
        seen.shown["unreachableUrl"] = unreachable
    if status:
        answer = {"status": status, "headers": {"X-Orcheo-Proxy": mark} if mark else {}}
        seen.hear({"type": "Document", "loaderId": "1", "response": answer})
    return seen


@pytest.mark.parametrize(
    "shown, error",
    [
        ({"url": "http://events.example/", "status": 200}, None),
        ({"url": "https://events.example/", "status": 302}, None),
        ({"url": "http://events.example/", "status": 500}, "http_500"),
        ({"url": "http://events.example/", "status": 502, "mark": True}, "navigation_failed"),
        # A site can't speak as the proxy does: it doesn't know the mark.
        ({"url": "http://events.example/", "status": 404, "mark": "guess"}, "http_404"),
        ({"url": "chrome-error://chromewebdata/", "unreachable": "https://events.example/"},
         "navigation_failed"),
        ({"url": "about:blank"}, "navigation_failed"),
        ({"url": "blob:http://events.example/1", "status": 200}, "navigation_failed"),
        (
            {"url": "chrome-error://chromewebdata/", "status": 200,
             "unreachable": "https://events.example/"},
            "navigation_failed",
        ),
        # A document nobody saw answered isn't taken for a good one.
        ({"url": "http://events.example/"}, "navigation_failed"),
    ],
)
def test_only_a_sites_own_answer_is_read(shown, error):
    server = browser.Browser(browser.Gate())
    server.filter = browser.Filter(None)
    if shown.get("mark") is True:
        shown = {**shown, "mark": server.gate.mark}
    wrong = server.judge(shows(**shown))
    assert (wrong and wrong[0]) == error


@chromium
@pytest.mark.parametrize(
    "tool, way",
    [("run_script", "script"), *(("read_pages", way) for way in MOVES)],
)
def test_where_a_page_moves_itself_is_judged(inside, sites, monkeypatch, way, tool):
    """The document that is read is judged, not only the first answer."""
    monkeypatch.setattr(browser, "DOCUMENT_BYTES", 1000)
    site, private = sites
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        silent = f"127.0.0.1:{closed.getsockname()[1]}"
        site.pages["/gone"] = html("<p>Not here</p>", 404)
        site.pages["/gone-empty"] = html("", 410)
        site.pages["/long"] = html("<p>" + "x" * 2000)
        destinations = {
            private.url + "/moved": ("blocked_address", None),
            private.url.replace("http", "https") + "/moved": ("blocked_address", None),
            f"http://{silent}/": ("navigation_failed", None),
            f"https://{silent}/": ("navigation_failed", None),
            "http://nothing.invalid/": ("navigation_failed", None),
            "about:blank": ("navigation_failed", None),
            site.url + "/gone": ("http_404", 404),
            site.url + "/gone-empty": ("http_410", 410),
            site.url + "/long": ("page_too_large", None),
        }
        urls = [
            moving(site, f"/move-{number}", way, to)
            for number, to in enumerate(destinations)
        ]
        arguments = (
            {"script": "() => document.querySelectorAll('li').length"}
            if tool == "run_script"
            else {}
        )
        seen = len(private.requests)
        pages = inside(
            [site.address, silent], visit_all(tool, urls, **arguments)
        )
    assert len(private.requests) == seen
    for to, page in zip(destinations, pages):
        error, status = destinations[to]
        assert (page["ok"], page["error"], page["status"]) == (False, error, status), (
            to,
            page,
        )


@chromium
@pytest.mark.parametrize(
    "script",
    [
        "location.replace(URL.createObjectURL("
        "new Blob(['<p>made here'], {type: 'text/html'})))",
        # Back to the empty page that the tab started with.
        "history.back()",
    ],
)
def test_a_page_that_leaves_for_one_no_site_sent(inside, sites, script):
    site = sites[0]
    site.pages["/away"] = html(f"<p>stub</p><script>setTimeout(() => {script}, 100)</script>")
    (page,) = inside([site.address], visit_all("read_pages", [site.url + "/away"]))
    assert (page["error"], page["status"], page["final_url"]) == (
        "navigation_failed",
        None,
        None,
    ), page
    assert page["detail"] == "The page left for one that no site sent."


@chromium
def test_a_page_that_moves_on_by_posting_fails(call, sites):
    """No POST leaves the browser, so there is nothing where it went."""
    site = sites[0]
    site.pages["/posts"] = html(
        "<form method=post action=/posted></form><script>"
        "setTimeout(() => document.forms[0].submit(), 100)</script>"
    )
    emptied(site)
    (page,) = call("read_pages", urls=[site.url + "/posts"])
    assert (page["error"], page["status"]) == ("navigation_failed", None), page
    assert writes_and_sockets(site) == []


@chromium
def test_a_page_that_moves_itself_to_a_good_one_is_read_there(call, sites, elsewhere):
    """With the destination's status and address, not the first answer's."""
    site = sites[0]
    site.pages["/arrived"] = (299, [("Content-Type", "text/html")], b"<p>arrived")
    # Slower than the longest wait for the network to go quiet.
    site.pages["/slow"] = html("<p>arrived late")
    site.delays["/slow"] = 6
    # A document still waiting for a script when the network is given up on.
    site.pages["/blocked"] = html("<script src=/heavy.js></script><p>after it")
    site.pages["/heavy.js"] = (200, [("Content-Type", "text/javascript")], b"")
    site.delays["/heavy.js"] = 12
    # To another site, which Chromium shows in another process.
    across = elsewhere.url.replace("127.0.0.1", "localhost")
    elsewhere.pages["/across"] = html("<p>arrived across")
    urls = [
        moving(site, "/quick-move", "script", site.url + "/arrived"),
        # After it has loaded, so that the first load doesn't wait for it.
        moving(site, "/slow-move", "later", site.url + "/slow"),
        moving(site, "/blocked-move", "later", site.url + "/blocked"),
        moving(site, "/far-move", "later", across + "/across"),
    ]
    quick, slow, blocked, far = call("read_pages", urls=urls)
    assert (blocked["ok"], blocked["text"]) == (True, "after it"), blocked
    assert (far["text"], far["final_url"]) == ("arrived across", across + "/across")
    assert (quick["text"], quick["status"]) == ("arrived", 299), quick
    assert quick["final_url"] == site.url + "/arrived"
    assert (slow["ok"], slow["text"]) == (True, "arrived late"), slow
    (ran,) = call("run_script", urls=[urls[0]], script="() => document.body.innerText")
    assert (ran["value"], ran["status"]) == ("arrived", 299), ran


@chromium
def test_an_address_that_answers_with_an_error_has_failed(inside, sites):
    """Wherever it then goes, as a site's own "not found" page may."""
    site = sites[0]
    site.pages["/lost"] = html(
        "<script>setTimeout(() => location.replace('/'), 100)</script>", 404
    )
    (page,) = inside([site.address], visit_all("read_pages", [site.url + "/lost"]))
    assert (page["error"], page["status"], page["text"]) == ("http_404", 404, None)
    assert page["final_url"] == site.url + "/lost"


@chromium
def test_a_page_that_never_arrives_is_not_read(inside, sites, monkeypatch):
    monkeypatch.setattr(browser, "ARRIVAL_SECONDS", 0.5)
    site = sites[0]
    site.pages["/never"] = html("<p>never")
    site.delays["/never"] = 9
    url = moving(site, "/stuck", "later", site.url + "/never")
    (page,) = inside([site.address], visit_all("read_pages", [url]))
    assert (page["error"], page["text"], page["status"]) == ("timeout", None, None), page
    assert page["detail"] == "The page left for an address that didn't answer."


@chromium
def test_a_page_that_keeps_moving_is_not_read(inside, sites, monkeypatch):
    monkeypatch.setattr(browser, "MOVES", 2)
    site = sites[0]
    # Each page sets off for the next as soon as it has settled.
    settled = "<p>step</p><script>addEventListener('load', () => "
    site.pages["/loop"] = html(
        settled + "setTimeout(() => location.href = '/loop?again', 0))</script>"
    )
    site.pages["/loop?again"] = html(
        settled + "setTimeout(() => location.href = '/loop', 0))</script>"
    )
    (page,) = inside([site.address], visit_all("read_pages", [site.url + "/loop"]))
    assert not page["ok"] and page["error"] == "navigation_failed", page
    assert page["detail"] == "The page kept moving elsewhere."


@chromium
@pytest.mark.parametrize("to", ["/nothing", "/attached"])
def test_a_move_that_shows_nothing_new_leaves_the_page(inside, sites, to):
    """No content, and a download that is refused, keep the document."""
    site = sites[0]
    site.pages["/nothing"] = (204, [], b"")
    site.pages["/attached"] = (200, [("Content-Disposition", "attachment")], b"x")
    url = moving(site, "/stays", "later", site.url + to)
    emptied(site)
    (page,) = inside([site.address], visit_all("read_pages", [url]))
    assert (page["ok"], page["text"], page["status"]) == (True, "stub", 200), page
    assert page["final_url"] == url
    assert to in [path for _, path, _ in site.requests]


@chromium
def test_what_a_page_does_to_its_own_document_is_its_content(inside, sites):
    """Only another document has an answer of its own to judge."""
    site = sites[0]
    site.pages["/rewrites"] = html(
        "<p>before</p><script>setTimeout(() => { history.pushState(null, '', '/renamed');"
        " document.body.innerHTML = '<p>after' }, 100)</script>"
    )
    (page,) = inside([site.address], visit_all("read_pages", [site.url + "/rewrites"]))
    assert (page["ok"], page["text"], page["status"]) == (True, "after", 200), page
    assert page["final_url"] == site.url + "/renamed"


@chromium
@pytest.mark.parametrize("to", ["/gone", "/arrived"])
@pytest.mark.parametrize("tool", ["read_pages", "run_script"])
def test_a_page_that_moves_as_it_is_read_is_judged_again(
    inside, sites, monkeypatch, tool, to
):
    """Between judging a document and reading it, it can be replaced."""
    site = sites[0]
    site.pages["/gone"] = html("<p>Not here", 404)
    site.pages["/arrived"] = html("<p>arrived")
    site.pages["/first"] = html("<p>first")
    evaluate, moved = browser.evaluate, []

    async def late(session, target, script, arg=None):
        if not moved:
            moved.append(True)
            go = {"expression": f"location.replace('{to}')"}
            await session.send("Runtime.evaluate", go)
            await asyncio.sleep(0.5)
        return await evaluate(session, target, script, arg)

    monkeypatch.setattr(browser, "evaluate", late)
    arguments = (
        {"script": "() => document.body.innerText"} if tool == "run_script" else {}
    )
    (page,) = inside(
        [site.address], visit_all(tool, [site.url + "/first"], **arguments)
    )
    read = page.get("value", page.get("text"))
    if to == "/gone":
        assert (page["error"], page["status"], read) == ("http_404", 404, None), page
    elif tool == "read_pages":
        assert (page["ok"], read, page["final_url"]) == (True, "arrived", site.url + to)
    else:
        # A script isn't run a second time.
        assert (page["error"], read) == ("script_failed", None), page


@chromium
def test_a_read_that_a_move_cuts_short_is_made_again(inside, sites, monkeypatch):
    """The failure can be known of before the move is."""
    site = sites[0]
    site.pages["/arrived"] = html("<p>arrived")
    site.pages["/first"] = html("<p>first")
    evaluate, moved = browser.evaluate, []

    async def cut_short(session, target, script, arg=None):
        if not moved:
            moved.append(True)
            script = (
                "async () => { setTimeout(() => location.replace('/arrived'), 100);"
                " await new Promise(done => setTimeout(done, 30000)) }"
            )
        return await evaluate(session, target, script, arg)

    monkeypatch.setattr(browser, "evaluate", cut_short)
    (page,) = inside([site.address], visit_all("read_pages", [site.url + "/first"]))
    assert (page["ok"], page["text"]) == (True, "arrived"), page


@chromium
@pytest.mark.parametrize("to", ["/gone", "/arrived"])
def test_a_script_waits_for_a_page_that_moves_as_it_is_set_up(
    inside, sites, monkeypatch, to
):
    """It hasn't run yet, so it runs on where the page went."""
    site = sites[0]
    site.pages["/gone"] = html("<p>Not here", 404)
    site.pages["/arrived"] = html("<p>arrived")
    site.pages["/first"] = html("<p>first")
    page_world, moved = browser.page_world, []

    async def late(session):
        world = await page_world(session)
        if not moved:
            moved.append(True)
            go = {"expression": f"location.replace('{to}')"}
            await session.send("Runtime.evaluate", go)
            await asyncio.sleep(0.5)
        return world

    monkeypatch.setattr(browser, "page_world", late)
    script = "() => document.body.innerText"
    (page,) = inside(
        [site.address],
        visit_all("run_script", [site.url + "/first"], script=script),
    )
    if to == "/gone":
        assert (page["error"], page["status"], page["value"]) == ("http_404", 404, None)
    else:
        assert (page["ok"], page["value"]) == (True, "arrived"), page


def test_the_isolated_world_is_named_by_an_object_of_it():
    """A world's number could name another in the process a move goes to."""
    replies = {
        "Page.getFrameTree": {"frameTree": {"frame": {"id": "main"}}},
        "Page.createIsolatedWorld": {"executionContextId": 5},
        "Runtime.evaluate": {"result": {"objectId": "1.5.1"}},
    }

    class Session:
        async def send(self, method, params=None):
            return replies[method]

    assert asyncio.run(browser.isolated_world(Session())) == {"objectId": "1.5.1"}


def test_the_tab_knows_when_its_frame_is_on_its_way():
    seen = browser.Tab(None)

    def ask(frame="main", kind="Document", request="2"):
        seen.ask({"requestId": request, "frameId": frame, "type": kind})

    ask()
    assert not seen.moving()  # Nothing is shown yet: goto is waiting for it.
    seen.show({"frame": {"id": "main", "loaderId": "1", "url": "http://a.example/"}})
    assert seen.moving()
    # It gives the move up: the request fails, or the frame stops loading.
    seen.fail({"requestId": "2"})
    assert not seen.moving()
    ask()
    seen.stop({"frameId": "child"})
    assert seen.moving()
    seen.stop({"frameId": "main"})
    assert not seen.moving()
    # Or it gets there.
    ask()
    seen.show({"frame": {"id": "main", "loaderId": "2", "url": "http://b.example/"}})
    assert not seen.moving() and seen.shown["loaderId"] == "2"
    # Other frames and other requests aren't it.
    ask(frame="child", request="3")
    ask(kind="XHR", request="4")
    assert not seen.moving()
    seen.show(
        {"frame": {"id": "child", "parentId": "main", "loaderId": "3", "url": "x:"}}
    )
    assert seen.shown["loaderId"] == "2"


@chromium
def test_a_failed_move_is_reported_before_what_it_stopped(inside, sites):
    site = sites[0]
    site.pages["/gone"] = html("<p>Not here", 404)
    url = moving(site, "/elsewhere", "script", site.url + "/gone")
    (page,) = inside(
        [site.address], visit_all("read_pages", [url], wait_for="#listing")
    )
    assert (page["error"], page["status"]) == ("http_404", 404), page


@chromium
def test_nothing_but_reads_leaves_the_browser(call, sites, elsewhere):
    site, private = sites
    for target in (elsewhere, private):
        emptied(site, elsewhere, private)
        (page,) = call(
            "run_script", urls=[site.url + "/"], script=ESCAPES, arg=target.url
        )
        assert page["ok"] and page["value"] == "done", page
        time.sleep(1)
        assert ("GET", "/worker.js", None) in site.requests  # The attempts did run.
        assert writes_and_sockets(site) == writes_and_sockets(elsewhere) == []
        assert private.requests == []


# Each of the two places that refuses writes must do it without the other: the
# proxy sees nothing inside TLS, and the filter is all that stands there.
@chromium
@pytest.mark.parametrize("without", [None, "proxy check", "request filter"])
def test_a_page_that_sends_as_it_leaves(inside, sites, elsewhere, monkeypatch, without):
    """A request sent while a page unloads never reaches Playwright's routing."""
    site = sites[0]
    if without == "request filter":
        monkeypatch.setattr(browser, "allowed", lambda event: True)
    site.pages["/leaving"] = (
        200,
        [("Content-Type", "text/html")],
        f"""<script>
addEventListener('pagehide', () => {{
  navigator.sendBeacon('{elsewhere.url}/beacon', 'data');
  fetch('{elsewhere.url}/post',
        {{method: 'POST', mode: 'no-cors', body: 'data', keepalive: true}});
  fetch('{elsewhere.url}/read', {{mode: 'no-cors', keepalive: true}});
}});
addEventListener('load', () => setTimeout(() => location.href = '/left', 200));
// And back to its own site, over the connection that brought the page.
fetch('/sent', {{method: 'POST', body: 'data'}}).catch(() => {{}});
</script>""".encode(),
    )
    wait = "() => new Promise((done) => setTimeout(done, 1500))"

    async def steps(server):
        if without == "proxy check":
            server.gate.permits = lambda method, fields: True
        url = site.url + "/leaving"
        for tool, arguments in [("read_pages", {}), ("run_script", {"script": wait})]:
            emptied(site, elsewhere)
            (page,) = await visit_all(tool, [url], **arguments)(server)
            assert page["ok"], page
            await asyncio.sleep(1)
            # A read sent the same way arrives, so the handler did run.
            assert ("GET", "/read", None) in elsewhere.requests
            assert writes_and_sockets(site) == writes_and_sockets(elsewhere) == []

    inside([site.address, elsewhere.address], steps)


# Each of the two places that refuses sockets must do it without the other.
@chromium
@pytest.mark.parametrize("without", [None, "proxy check", "page policy"])
def test_no_socket_opens_from_any_realm(inside, sites, elsewhere, monkeypatch, without):
    site = sites[0]
    if without == "page policy":
        monkeypatch.setattr(browser, "POLICY", "img-src *")

    async def steps(server):
        if without == "proxy check":

            async def admit(reader):
                return b""

            server.gate.admit = admit
        pages = await visit_all(
            "run_script", [site.url + "/"], script=SOCKETS, arg=elsewhere.url
        )(server)
        await asyncio.sleep(1)
        return pages

    emptied(site, elsewhere)
    (page,) = inside([site.address, elsewhere.address], steps)
    assert page["ok"] and page["value"] == "done", page
    assert ("GET", "/socket-worker.js", None) in site.requests
    assert elsewhere.requests == []


# Documents that would reach the page without the policy. With the proxy's own
# check off, the policy is all that keeps their sockets shut.
def sockets_with_the_policy_alone(inside, allow, visit):
    async def steps(server):
        async def admit(reader):
            return b""

        server.gate.admit = admit
        pages = await visit(server)
        await asyncio.sleep(1)
        return pages

    return inside(allow, steps)


@chromium
@pytest.mark.parametrize("speculation", ["prefetch", "prerender"])
def test_no_socket_opens_from_a_prefetched_page(inside, sites, elsewhere, speculation):
    site = sites[0]
    html = [("Content-Type", "text/html")]
    target = elsewhere.url.replace("http", "ws")
    rules = json.dumps({speculation: [{"urls": ["/next"], "eagerness": "immediate"}]})
    site.pages["/before"] = (
        200,
        html,
        f"""<script type="speculationrules">{rules}</script><script>
setTimeout(() => location.href = '/next', 1500)</script>""".encode(),
    )
    site.pages["/next"] = (
        200,
        html,
        f"<script>new WebSocket('{target}/next')</script><p id=next>".encode(),
    )
    emptied(site, elsewhere)
    (page,) = sockets_with_the_policy_alone(
        inside,
        [site.address, elsewhere.address],
        visit_all("read_pages", [site.url + "/before"], wait_for="#next"),
    )
    assert page["ok"] and page["final_url"] == site.url + "/next", page
    # Prefetched, and then asked for again when the page was about to show.
    assert [path for _, path, _ in site.requests].count("/next") == 2
    assert elsewhere.requests == []


@chromium
@pytest.mark.parametrize("status", [300, 302])
def test_no_socket_opens_from_a_3xx_page(inside, sites, elsewhere, status):
    """Only a redirect with somewhere to go isn't shown."""
    site = sites[0]
    target = elsewhere.url.replace("http", "ws")
    site.pages["/choices"] = (
        status,
        [("Content-Type", "text/html")],
        f"<title>Choices</title><script>new WebSocket('{target}/x')</script>".encode(),
    )
    emptied(elsewhere)
    (page,) = sockets_with_the_policy_alone(
        inside,
        [site.address, elsewhere.address],
        visit_all("read_pages", [site.url + "/choices"]),
    )
    assert page["title"] == "Choices" and page["status"] == status, page
    assert elsewhere.requests == []


@chromium
def test_no_web_bundle_is_loaded(inside, sites):
    site = sites[0]
    name = "uuid-in-package:429fcc4e-0696-4bad-b099-ee9175f023ae"
    rules = json.dumps({"source": "/events.wbn", "resources": [name]})
    site.pages["/packaged"] = (
        200,
        [("Content-Type", "text/html")],
        f'<script type="webbundle">{rules}</script><iframe src="{name}"></iframe>'.encode(),
    )
    emptied(site)
    (page,) = inside([site.address], visit_all("read_pages", [site.url + "/packaged"]))
    assert page["ok"], page
    assert "/events.wbn" not in [path for _, path, _ in site.requests]


@pytest.mark.parametrize(
    "types",
    [
        ["application/signed-exchange;v=b3"],
        # Every way Chromium still takes it for one: in any case, and as one
        # of several types a response lists.
        ["Application/Signed-Exchange;v=b3"],
        ["text/html, application/signed-exchange;v=b3"],
        ["application/signed-exchange;v=b3", "*/*"],
        ["application/signed-exchange;v=b3", "garbage"],
        ["application/signed-exchange;v=b3", ""],
    ],
)
def test_the_filter_refuses_a_signed_exchange(types):
    """Loading a real one takes a certificate that can sign it."""
    sent = []

    class Session:
        async def send(self, method, params):
            sent.append(method)

    event = {
        "requestId": "1",
        "request": {"url": "https://events.example/", "method": "GET", "headers": {}},
        "resourceType": "Document",
        "responseStatusCode": 200,
        "responseHeaders": [{"name": "Content-Type", "value": kind} for kind in types],
    }
    asyncio.run(browser.Filter(Session()).decide(event))
    assert sent == ["Fetch.failRequest"]


def decided(event, failing=None, error=RuntimeError):
    """Have the filter decide `event` over a session that fails at `failing`.
    Returns what it asked Chromium for, in order."""
    sent = []

    class Session:
        async def send(self, method, params):
            sent.append(method)
            if method == failing:
                raise error("gone")
            return {"stream": "1", "data": "", "eof": True}

    asyncio.run(browser.Filter(Session()).decide(event))
    return sent


def paused(kind="Document", method="GET", **response):
    request = {"url": "https://events.example/", "method": method, "headers": {}}
    return {"requestId": "1", "request": request, "resourceType": kind, **response}


@pytest.mark.parametrize(
    "event, failing",
    [
        (paused(responseStatusCode=200), "Fetch.takeResponseBodyAsStream"),
        (paused(responseStatusCode=200), "IO.read"),
        (paused(responseStatusCode=200), "IO.close"),
        (paused(responseStatusCode=200), "Fetch.fulfillRequest"),
        (paused("Script", responseStatusCode=200), "Fetch.continueResponse"),
        (paused(responseStatusCode=302, responseHeaders=[{"name": "Location", "value": "/"}]),
         "Fetch.continueRequest"),
        (paused(), "Fetch.continueRequest"),
    ],
)
def test_the_filter_ends_what_it_cannot_decide(event, failing):
    """Released as it is, a document would reach the page without the policy."""
    sent = decided(event, failing)
    assert sent[-1] == "Fetch.failRequest" and sent.count("Fetch.failRequest") == 1
    assert sent.index(failing) == len(sent) - 2 or failing == "IO.read", sent


def test_the_filter_ends_what_raises_before_anything_is_sent(monkeypatch):
    async def respond(self, event):
        raise KeyError("responseStatusCode")

    monkeypatch.setattr(browser.Filter, "respond", respond)
    assert decided(paused(responseStatusCode=200)) == ["Fetch.failRequest"]


def test_the_filter_lets_a_request_that_is_gone_be():
    from playwright.async_api import Error

    assert decided(paused(method="POST"), "Fetch.failRequest", Error) == [
        "Fetch.failRequest",
        "Fetch.failRequest",
    ]


def test_the_filter_drops_what_described_the_body_as_it_was():
    """The body it takes is decoded, so what said how it was sent is stale."""
    sent = {}

    class Session:
        async def send(self, method, params):
            sent[method] = params
            return {"stream": "1", "data": "<p>", "eof": True}

    stale = ["Content-Encoding", "Content-Length", "Transfer-Encoding"]
    headers = [{"name": name, "value": "x"} for name in [*stale, "Content-Type"]]
    event = paused(responseStatusCode=200, responseHeaders=headers)
    asyncio.run(browser.Filter(Session()).decide(event))
    kept = sent["Fetch.fulfillRequest"]["responseHeaders"]
    assert [item["name"] for item in kept] == [
        "Content-Type",
        "Content-Security-Policy",
    ]


@chromium
def test_no_service_worker_script_is_fetched(inside, sites, monkeypatch):
    """A page can reach the real register() past Playwright's override, so the
    request for the script is refused too."""
    monkeypatch.delitem(browser.CONTEXT, "service_workers")
    site = sites[0]
    emptied(site)
    register = """() => Promise.race([
      navigator.serviceWorker.register('/service.js'),
      new Promise((done) => setTimeout(done, 2000)),
    ]).then(() => 'registered', () => 'refused')"""
    (page,) = inside([site.address], visit_all("run_script", [site.url + "/"], script=register))
    assert page["value"] == "refused", page
    assert [path for _, path, _ in site.requests if path == "/service.js"] == []


# Chromium sends a WebSocket over an HTTP/2 connection it already has, which
# the proxy can't see into.
H2_SERVER = r"""
const http2 = require('http2'), fs = require('fs');
const server = http2.createSecureServer({
  key: fs.readFileSync(process.argv[2]), cert: fs.readFileSync(process.argv[3]),
  settings: {enableConnectProtocol: true}});
server.on('stream', (stream, headers) => {
  console.log(headers[':method'], headers[':path'], headers[':protocol'] || '-');
  if (headers[':method'] === 'CONNECT') return stream.respond({':status': 200});
  stream.respond({':status': 200, 'content-type': 'text/html'});
  stream.end('<p>secure</p>');
});
server.listen(0, '127.0.0.1', () => console.log(server.address().port));
"""


@chromium
@pytest.mark.skipif(not shutil.which("node"), reason="requires node")
def test_no_socket_opens_over_http2(inside, tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "events.example")])
    today = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(today - datetime.timedelta(days=1))
        .not_valid_after(today + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    (tmp_path / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (tmp_path / "cert.pem").write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM)
    )
    (tmp_path / "server.js").write_text(H2_SERVER)
    monkeypatch.setitem(browser.CONTEXT, "ignore_https_errors", True)
    script = """async () => {
      const open = 'new Promise((done) => {' +
        "const socket = new WebSocket(location.origin.replace('https', 'wss') + PATH);" +
        "socket.onopen = () => done('open'); socket.onerror = () => done('refused');})";
      await fetch('/again');
      const page = await eval(open.replace('PATH', "'/from-page'"));
      const source = open.replace('location.origin', "'" + location.origin + "'")
        .replace('PATH', "'/from-worker'") + '.then(postMessage)';
      const worker = await new Promise((done) => {
        const url = URL.createObjectURL(new Blob([source], {type: 'text/javascript'}));
        new Worker(url).onmessage = (event) => done(event.data);
      });
      return [page, worker];
    }"""
    node = subprocess.Popen(
        ["node", "server.js", "key.pem", "cert.pem"],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        port = int(node.stdout.readline())
        url = f"https://127.0.0.1:{port}/"
        (page,) = inside(
            [f"127.0.0.1:{port}"], visit_all("run_script", [url], script=script)
        )
    finally:
        node.terminate()
        seen = node.communicate(timeout=10)[0].splitlines()
    assert page["value"] == ["refused", "refused"], page
    assert seen == ["GET / -", "GET /again -"]


@chromium
def test_webrtc_sends_nothing(inside, sites):
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.bind(("127.0.0.1", 0))
    listener.settimeout(1)
    script = """async (port) => {
      const connection = new RTCPeerConnection({iceServers: [{urls: `stun:127.0.0.1:${port}`}]});
      connection.createDataChannel('data');
      await connection.setLocalDescription(await connection.createOffer());
      await new Promise((done) => setTimeout(done, 2000));
      return 'done';
    }"""
    site = sites[0]
    try:
        (page,) = inside(
            [site.address],
            visit_all(
                "run_script",
                [site.url + "/"],
                script=script,
                arg=listener.getsockname()[1],
            ),
        )
        assert page["value"] == "done", page
        with pytest.raises(socket.timeout):
            listener.recv(2000)
    finally:
        listener.close()


@chromium
def test_a_page_is_closed_once_it_has_been_read(inside, sites):
    """With everything it held: its cookies, storage and whatever still ran."""
    site = sites[0]

    async def steps(server):
        urls = [site.url + "/", "https://nothing.invalid/"]
        await visit_all("read_pages", urls)(server)
        return server.browser.contexts

    assert inside([site.address], steps) == []


@chromium
def test_a_page_whose_process_ends_fails_alone(inside, sites, monkeypatch):
    """As when the kernel ends one for using too much memory."""
    site, _ = sites
    evaluate, crashes = browser.evaluate, []

    async def crashing(session, target, script, arg=None):
        where = {"expression": "location.pathname", "returnByValue": True}
        found = await session.send("Runtime.evaluate", where)
        if found["result"]["value"] == "/heavy":
            # Once the script is running, and never to finish.
            asyncio.get_running_loop().call_later(
                0.5,
                lambda: crashes.append(
                    asyncio.ensure_future(session.send("Page.crash"))
                ),
            )
        return await evaluate(session, target, script, arg)

    monkeypatch.setattr(browser, "evaluate", crashing)
    monkeypatch.setattr(browser, "PAGE_SECONDS", 20)
    script = "() => location.pathname === '/heavy' ? new Promise(() => {}) : 'read'"
    urls = [site.url + path for path in ("/heavy", "/a", "/b", "/c")]

    async def steps(server):
        first = await server.call("run_script", {"urls": urls, "script": script})
        again = await server.call("run_script", {"urls": urls[1:2], "script": script})
        await asyncio.gather(*crashes, return_exceptions=True)
        return first["pages"], again["pages"]

    (heavy, *others), again = inside([site.address], steps)
    assert len(crashes) == 1
    assert heavy["error"] == "script_failed", heavy
    assert heavy["detail"] == "The page's process ended."
    assert [page["value"] for page in others + again] == ["read"] * 4


@chromium
def test_downloads_are_refused(inside, sites):
    site = sites[0]
    site.pages["/file"] = (
        200,
        [("Content-Type", "text/plain"), ("Content-Disposition", "attachment")],
        b"contents",
    )
    saved = []

    async def steps(server):
        new_context = server.browser.new_context

        async def watched(**options):
            context = await new_context(**options)

            async def record(download):
                try:
                    saved.append(await download.path())
                except Exception:
                    saved.append(None)

            context.on("page", lambda page: page.on("download", record))
            return context

        server.browser.new_context = watched
        script = """async () => {
          const link = document.createElement('a');
          link.href = '/file';
          document.body.append(link);
          link.click();
          await new Promise((done) => setTimeout(done, 1500));
        }"""
        return await visit_all("run_script", [site.url + "/"], script=script)(server)

    (page,) = inside([site.address], steps)
    assert page["ok"], page
    assert saved == [None]


def start_with(*failures, fails_at="launch"):
    """Start a server over a stand-in for Playwright, whose step `fails_at`
    raises each of `failures` in turn and then works. Returns the server, the
    options of each attempt to launch Chromium, the browsers it gave and what
    start() raised."""
    launched, browsers, failures = [], [], list(failures)

    def step(name):
        if name == fails_at and failures:
            if failure := failures.pop(0):
                raise failure

    class Session:
        def on(self, *args):
            pass

        async def send(self, method, params=None):
            step(method)
            return {}

    class Page:
        async def close(self):
            pass

    class Chromium:
        closed = False

        def is_connected(self):
            return not self.closed

        async def close(self):
            self.closed = True

        async def new_page(self):
            step("new_page")
            return Page()

        async def new_browser_cdp_session(self):
            step("session")
            return Session()

    class Playwright:
        class chromium:
            @staticmethod
            async def launch(**options):
                launched.append(options)
                step("launch")
                browsers.append(Chromium())
                return browsers[-1]

    async def go():
        server = browser.Browser(browser.Gate())
        server.playwright = Playwright()
        try:
            await server.start()
            raised = None
        except Exception as exc:
            raised = exc
        server.gate.server.close()
        return server, launched, browsers, raised

    return asyncio.run(go())


def test_launch_keeps_off_what_the_limits_cannot_hold():
    """Some of these change nothing a test can see while the proxy is in
    place, so they are checked as the arguments Chromium gets."""
    server, [launched], _, raised = start_with()
    assert set(launched["args"]) == {
        "--disable-shared-workers",
        "--disable-blink-features=FetchLaterAPI",
        "--disable-quic",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    }
    assert launched["proxy"]["bypass"] == "<-loopback>"
    # Chromium's own sandbox, unless it can't be had.
    assert launched["chromium_sandbox"] is True and server.sandboxed is True
    assert raised is None
    # Playwright's own limit is longer than Orcheo waits for a call.
    assert launched["timeout"] == browser.START_SECONDS * 1000
    assert browser.START_SECONDS < bundled.PROBE_SECONDS
    assert browser.CALL_SECONDS < bundled.TIMEOUT


# What Chromium, and Playwright for it, say of a host that refuses the sandbox.
REFUSALS = [
    "BrowserType.launch: Chromium sandboxing failed!",
    "FATAL:zygote_host_impl_linux.cc(128)] No usable sandbox! If you are running on",
    "ERROR: Running as root without --no-sandbox is not supported. See https://crbug.com/638180.",
    "FATAL: The SUID sandbox helper binary was found, but is not configured correctly."
    " See https://crbug.com/357670",
]


@pytest.mark.parametrize("says", REFUSALS)
@pytest.mark.parametrize("fails_at", ["launch", "new_page"])
def test_chromium_goes_without_its_sandbox_only_when_refused(says, fails_at):
    from playwright.async_api import Error

    server, launched, browsers, raised = start_with(Error(says), fails_at=fails_at)
    assert [options["chromium_sandbox"] for options in launched] == [True, False]
    assert server.sandboxed is False and raised is None
    # The one that was refused isn't left running.
    assert [made.closed for made in browsers[:-1]] == [True] * (len(browsers) - 1)


@chromium
@pytest.mark.skipif(sys.platform != "linux", reason="Chromium's Linux sandbox")
def test_a_refusal_in_chromiums_own_words_is_recognized(monkeypatch):
    """Left with neither of its sandboxes, it says what a host that forbids
    them has it say."""
    neither = ["--disable-namespace-sandbox", "--disable-setuid-sandbox"]
    monkeypatch.setattr(browser, "FLAGS", [*browser.FLAGS, *neither])
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", bundled.locations(os.environ)[0])

    async def go():
        server = browser.Browser(browser.Gate())
        try:
            await server.start()
            return server.sandboxed
        finally:
            await server.close()

    assert asyncio.run(go()) is False, "Chromium started with neither sandbox"


@pytest.mark.parametrize("fails_at", ["launch", "new_page"])
@pytest.mark.parametrize(
    "failure", ["BrowserType.launch: Timeout 180000ms exceeded.", "Page crashed"]
)
def test_the_sandbox_stays_on_through_any_other_failure(fails_at, failure):
    """A slow start or a page that ran out of memory says nothing about the
    host, and the pages read next must not lose the sandbox for it."""
    from playwright.async_api import Error, TimeoutError

    kind = TimeoutError if "Timeout" in failure else Error
    server, launched, browsers, raised = start_with(kind(failure), fails_at=fails_at)
    assert [options["chromium_sandbox"] for options in launched] == [True]
    assert isinstance(raised, Error) and server.browser is None
    assert all(made.closed for made in browsers)


@pytest.mark.parametrize("fails_at", ["new_page", "session", "Fetch.enable"])
def test_nothing_is_opened_unless_the_filter_is_in_place(fails_at):
    """A browser kept without it would serve the next call unfiltered."""
    server, launched, [made], raised = start_with(RuntimeError("no"), fails_at=fails_at)
    assert str(raised) == "no"
    assert made.closed and server.browser is None and server.filter is None


@pytest.mark.parametrize("hangs_at", ["launch", "new_page"])
def test_a_browser_that_does_not_start_in_time_fails_its_call(monkeypatch, hangs_at):
    monkeypatch.setattr(browser, "START_SECONDS", 0.2)
    closed = []

    async def step(name):
        if name == hangs_at:
            await asyncio.sleep(30)

    class Chromium:
        async def new_page(self):
            await step("new_page")

        async def close(self):
            closed.append(True)

    class Playwright:
        class chromium:
            @staticmethod
            async def launch(**options):
                await step("launch")
                return Chromium()

    async def go():
        server = browser.Browser(browser.Gate())
        server.playwright = Playwright()
        started = time.monotonic()
        arguments = {"urls": ["https://events.example/"]}
        with pytest.raises(asyncio.TimeoutError):
            await server.call("read_pages", arguments)
        server.gate.server.close()
        return server, time.monotonic() - started

    server, took = asyncio.run(go())
    assert took < 5 and server.browser is None
    # One that launched isn't left running.
    assert closed == ([True] if hangs_at == "new_page" else [])


def test_the_time_chromium_takes_to_start_is_part_of_the_calls(monkeypatch):
    monkeypatch.setattr(browser, "CALL_SECONDS", 2.5)

    async def visit(tool, url, arguments):
        await asyncio.sleep(30)

    server = stubbed(visit)

    async def start():
        await asyncio.sleep(2)

    server.start = start
    started = time.monotonic()
    result = asyncio.run(
        server.call("read_pages", {"urls": ["https://events.example/"]})
    )
    assert [page["error"] for page in result["pages"]] == ["deadline"]
    assert time.monotonic() - started < 3.5


def stubbed(visit):
    """A server whose pages come from `visit`, with no Chromium."""
    server = browser.Browser(browser.Gate())

    async def start():
        pass

    server.start, server.visit = start, visit
    return server


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("open_page", {"urls": ["https://events.example/"]}),
        ("read_pages", {"urls": []}),
        ("read_pages", {"urls": ["https://events.example/"], "headers": {}}),
        ("read_pages", None),
        ("read_pages", {"urls": ["https://events.example/"]}),
    ],
)
def test_a_call_that_cannot_be_made_fails_without_saying_why(name, arguments):
    """What isn't a contract's tool with its arguments opens nothing, and what
    goes wrong inside, as where Chromium doesn't start, stays inside."""
    called = []

    class Browser:
        async def call(self, tool, arguments):
            called.append(tool)
            raise RuntimeError("/srv/secret/chromium")

    params = {"name": name, "arguments": arguments}
    result = asyncio.run(
        browser.answer(Browser(), browser.manifest(), "tools/call", params)
    )
    assert result == {"content": [{"type": "text", "text": "Failed."}], "isError": True}
    fits = name == "read_pages" and arguments == {"urls": ["https://events.example/"]}
    assert called == ([name] if fits else [])


@pytest.mark.parametrize(
    "starts, status", [(True, 0), (False, bundled.UNSANDBOXED), (None, 1)]
)
def test_the_probe_says_how_chromium_started(monkeypatch, starts, status):
    closed = []

    async def start(self):
        if starts is None:
            raise RuntimeError("no Chromium")
        self.sandboxed = starts

    async def close(self):
        closed.append(True)

    monkeypatch.setattr(browser.Browser, "start", start)
    monkeypatch.setattr(browser.Browser, "close", close)
    assert asyncio.run(browser.probe()) == status
    assert closed == [True]


def call_stubbed(visit, count):
    urls = [f"https://events.example/{number}" for number in range(count)]
    result = asyncio.run(stubbed(visit).call("run_script", {"urls": urls}))
    assert [page["url"] for page in result["pages"]] == urls
    return result["pages"]


def test_a_call_keeps_its_result_within_one_message():
    async def visit(tool, url, arguments):
        return {**browser.empty_page(tool, url), "value": "x" * 400_000}

    pages = call_stubbed(visit, 5)
    assert [page["error"] for page in pages] == [None] * 3 + ["result_too_large"] * 2
    assert browser.as_json(pages)[1] < browser.RESULT_BYTES + 2000


def test_a_call_opens_three_pages_at_once():
    open_pages, most = 0, 0

    async def visit(tool, url, arguments):
        nonlocal open_pages, most
        open_pages += 1
        most = max(most, open_pages)
        await asyncio.sleep(0.05)
        open_pages -= 1
        return browser.empty_page(tool, url)

    call_stubbed(visit, 8)
    assert most == browser.CONCURRENCY == 3


@pytest.mark.parametrize(
    "limits, errors",
    [
        ({"PAGE_SECONDS": 0.2}, [None, "timeout", None, "timeout", None]),
        ({"CALL_SECONDS": 0.2}, [None, "deadline", None, "deadline", None]),
    ],
)
def test_a_call_settles_in_time(monkeypatch, limits, errors):
    for name, value in limits.items():
        monkeypatch.setattr(browser, name, value)

    async def visit(tool, url, arguments):
        if int(url.rsplit("/", 1)[1]) % 2:
            await asyncio.sleep(5)
        return browser.empty_page(tool, url)

    started = time.monotonic()
    assert [page["error"] for page in call_stubbed(visit, 5)] == errors
    assert time.monotonic() - started < 3


def nested(depth):
    value = "leaf"
    for _ in range(depth):
        value = [value]
    return value


def test_no_page_can_spoil_the_reply():
    values = ["\ud800", {"\udfff": "a\ud83d"}]

    async def visit(tool, url, arguments):
        number = int(url.rsplit("/", 1)[1])
        return {**browser.empty_page(tool, url, detail="\ud800"), "value": values[number]}

    pages = call_stubbed(visit, len(values))
    assert pages[0]["value"] == pages[0]["detail"] == "\ufffd"
    assert pages[1]["value"] == {"\ufffd": "a\ufffd"}
    json.dumps(pages, ensure_ascii=False).encode()


def test_a_page_whose_reading_raises_is_still_a_page():
    async def visit(tool, url, arguments):
        if url.endswith("0"):
            raise RuntimeError("no context")
        return {**browser.empty_page(tool, url), "value": float("nan")}

    pages = call_stubbed(visit, 2)
    assert [page["error"] for page in pages] == ["navigation_failed", "script_failed"]
    json.dumps(pages, allow_nan=False)


@pytest.mark.parametrize("userinfo", ["user:password", ":password", "user", ""])
@pytest.mark.parametrize("tool", ["read_pages", "run_script"])
def test_url_userinfo_is_rejected_and_never_returned(userinfo, tool):
    class NoResolution:
        async def resolve(self, *args):
            pytest.fail("A URL with userinfo must not be resolved")

    url = f"https://{userinfo}@example.org:443/path?q=1"
    server = browser.Browser(NoResolution())
    page = asyncio.run(server.visit(tool, url, {}))
    assert page["error"] == "invalid_url"
    assert page["url"] == "https://example.org:443/path?q=1"
    assert browser.empty_page(tool, url, "timeout")["url"] == page["url"]
    assert browser.public_detail(f"Navigation failed at {url}") == (
        "Navigation failed at https://example.org:443/path?q=1"
    )
    fields = browser.read_fields({"links": [{"url": url, "text": "link"}]})
    assert fields["links"][0]["url"] == page["url"]


@pytest.mark.parametrize("failure", [OSError(), browser.Refused()])
def test_resolution_errors_do_not_echo_url_credentials(failure):
    class FailedResolution:
        async def resolve(self, *args):
            raise failure

    server = browser.Browser(FailedResolution())
    page = asyncio.run(server.visit("read_pages", "https://example.org/path", {}))
    assert page["error"] in ("navigation_failed", "blocked_address")
    assert browser.public_url("https://user:password@[broken") == "https://[broken"
    assert browser.public_url("https://:password@[broken") == "https://[broken"


@chromium
def test_a_result_is_measured_in_bytes(call, sites):
    """The page holds it to a length, which may be far fewer."""
    (page,) = call(
        "run_script", urls=[sites[0].url + "/"], script="() => 'é'.repeat(300000)"
    )
    assert page["error"] == "result_too_large", page["error"]


def test_a_value_too_deep_to_send_does_not_stop_the_server():
    """The reply holds a page's value deeper than the value is on its own, and
    JSON has a limit."""

    def fits(depth):
        try:
            json.dumps(nested(depth))
            return True
        except RecursionError:
            return False

    low, high = 1, 1_000_000
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if fits(middle) else (low, middle)
    depth = 0

    async def visit(tool, url, arguments):
        return {**browser.empty_page(tool, url), "value": nested(depth)}

    async def replies():
        nonlocal depth
        server, package = stubbed(visit), browser.manifest()
        errors = []
        for depth in range(low - 40, low + 2):
            result = await browser.answer(
                server,
                package,
                "tools/call",
                {
                    "name": "run_script",
                    "arguments": {"urls": ["https://events.example/"], "script": "1"},
                },
            )
            # As the server writes it out.
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()
            errors.append(result["structuredContent"]["pages"][0]["error"])
        return errors

    errors = asyncio.run(replies())
    assert errors[0] is None and errors[-1] == "script_failed"


@chromium
def test_strings_a_page_cuts_in_half(call, sites):
    site = sites[0]
    face = "\U0001f600"
    # Each value has the emoji across the limit, as UTF-16 counts it.
    markup = (
        f"<meta charset=utf-8><title>{'t' * 499}{face}</title>"
        f'<meta name="description" content="{"d" * 1999}{face}">'
        f'<meta property="og:{"k" * 196}{face}" content="long key">'
        f'<script type="application/ld+json">{{"name": "\\ud800"}}</script>'
        f'<body><a href="/fair">{"l" * 199}{face}</a>'
        f"<p>{'b' * (50000 - 201 - 1)}{face}</p></body>"
    )
    site.pages["/emoji"] = (200, [("Content-Type", "text/html")], markup.encode())
    # A page that replaces what would read it.
    site.pages["/hostile"] = (
        200,
        [("Content-Type", "text/html")],
        b"<title>Hostile</title><script>"
        b"document.querySelectorAll = () => { throw new Error('\\ud800') };"
        b"String.prototype.slice = () => '\\ud800';</script>",
    )
    emoji, hostile = call(
        "read_pages", urls=[site.url + "/emoji", site.url + "/hostile"]
    )
    assert emoji["ok"], emoji
    assert emoji["title"] == "t" * 499
    assert emoji["meta"] == {"description": "d" * 1999, "og:" + "k" * 196: "long key"}
    assert emoji["links"] == [{"url": site.url + "/fair", "text": "l" * 199}]
    assert emoji["text"].endswith("b") and "\ufffd" not in emoji["text"]
    assert len(emoji["text"]) == 49999
    assert emoji["jsonld"] == [{"name": "\ufffd"}]
    assert hostile["ok"] and hostile["title"] == "Hostile", hostile

    failed, fine = call(
        "run_script",
        urls=[site.url + "/", site.url + "/fair"],
        script="() => { if (location.pathname === '/') throw new Error('\\ud800');"
        " return ['\\ud83d', {'\\udc00': 1}] }",
    )
    assert failed["error"] == "script_failed" and failed["detail"] == "Error: \ufffd"
    assert fine["value"] == ["\ufffd", {"\ufffd": 1}]


@chromium
def test_what_is_read_from_a_page_has_limits(call, sites):
    site = sites[0]
    names = "".join(f"<meta property='og:{n}' content='v'>" for n in range(60))
    long_url = "/" + "u" * 3000
    links = "".join(f"<a href='/l{n}'>l</a>" for n in range(400))
    html_type = [("Content-Type", "text/html")]
    jsonld = "<script type='application/ld+json'>{}</script>"
    site.pages["/many-links"] = (
        200,
        html_type,
        f"<a href='mailto:a@example.org'>mail</a><a href='{long_url}'>long</a>"
        f"{links}".encode(),
    )
    site.pages["/long-text"] = (
        200,
        html_type,
        f"<meta name='author' content='someone'><meta name='robots' content='all'>"
        f"{names}<p>{'word ' * 12000}".encode(),
    )
    site.pages["/much-data"] = (
        200,
        html_type,
        (jsonld.format('{"n": 1}') + jsonld.format(json.dumps({"n": "x" * 100_000})))
        .encode(),
    )
    many, long, data = call(
        "read_pages",
        urls=[site.url + path for path in ("/many-links", "/long-text", "/much-data")],
    )
    assert len(many["links"]) == 300 and many["truncated"]
    assert all(link["url"].startswith("http") for link in many["links"])
    assert many["links"][0]["url"] == (site.url + long_url)[:2000]
    assert len(long["text"]) == 50000 and long["truncated"]
    assert len(long["meta"]) == 50 and all(k.startswith("og:") for k in long["meta"])
    assert data["jsonld"] == [{"n": 1}] and data["truncated"]


@chromium
def test_a_page_too_long_to_send_is_cut_to_fit(call, sites):
    """What is taken from a page can add up to more than a page's cap. Links
    go first, then JSON-LD, then text, and meta tags last."""
    site = sites[0]
    html_type = [("Content-Type", "text/html; charset=utf-8")]
    links = "".join(f"<a href='/{n}/{'u' * 1700}'>l</a>" for n in range(300))
    jsonld = json.dumps({"n": "€" * 40_000}, ensure_ascii=False)
    wide = "€" * 2000
    meta = "".join(f"<meta property='og:{n}' content='{wide}'>" for n in range(50))
    data = f"<script type='application/ld+json'>{jsonld}</script>" * 2
    # Six bytes a character, as JSON writes it.
    control = "&#1;" * 2000
    heavy = "".join(
        f"<meta property='og:{n}' content='{control}'>" for n in range(50)
    )
    site.pages["/long-links"] = (200, html_type, f"<p>One line</p>{links}".encode())
    site.pages["/much-of-all"] = (
        200,
        html_type,
        f"{meta}{data}<p>{'€' * 50_000}".encode(),
    )
    site.pages["/much-meta"] = (200, html_type, f"{heavy}<p>One line".encode())
    paths = ("/long-links", "/much-of-all", "/much-meta")
    pages = call("read_pages", urls=[site.url + path for path in paths])
    assert [page["error"] for page in pages] == [None] * 3
    assert all(page["truncated"] for page in pages)
    read = ("title", "text", "links", "meta", "jsonld", "truncated")
    sizes = [browser.as_json({key: page[key] for key in read})[1] for page in pages]
    assert all(size <= browser.PAGE_BYTES for size in sizes), sizes
    many, mixed, tagged = pages
    assert many["text"].startswith("One line") and 0 < len(many["links"]) < 300
    # As many as fit: the next one wouldn't.
    assert sizes[0] > browser.PAGE_BYTES - 2000
    assert mixed["jsonld"] == [] and len(mixed["text"]) == 50_000
    assert len(mixed["meta"]) == 50
    assert (tagged["text"], tagged["links"], tagged["jsonld"]) == ("", [], [])
    assert 0 < len(tagged["meta"]) < 50


def test_what_a_page_gives_is_held_to_the_results_shape():
    """Its markup can hide the document's own properties behind elements."""
    found = {
        "title": {},
        "text": None,
        "links": ["no", {"url": 5, "text": None}],
        "meta": None,
        "jsonld": None,
        "truncated": 1,
    }
    assert browser.read_fields(found) == {
        "title": "",
        "text": "",
        "links": [{"url": "5", "text": ""}],
        "meta": {},
        "jsonld": [],
        "truncated": True,
    }


@chromium
def test_a_large_value_does_not_leave_the_page(inside, sites):
    site = sites[0]
    size = 30_000_000

    async def steps(server):
        results = []
        for script in [
            f"() => 'x'.repeat({size})",
            f"() => {{ throw new Error('x'.repeat({size})) }}",
            # The page's own functions can't make the value leave it.
            f"() => {{ const big = 'x'.repeat({size}); JSON.stringify = () => big;"
            " return 1 }",
            "() => { history.pushState(null, '', '/' + 'u'.repeat(100000)); return 1 }",
            # Nor by giving back what only turns into a string afterwards, or
            # by keeping a message from being cut.
            f"() => {{ const big = 'x'.repeat({size});"
            " JSON.stringify = () => ({toString: () => big}); return 1 }",
            "() => { String.prototype.slice = function () { return String(this) };"
            f" throw new Error('x'.repeat({size})) }}",
        ]:
            tracemalloc.start()
            (page,) = await visit_all("run_script", [site.url + "/"], script=script)(
                server
            )
            results.append((page, tracemalloc.get_traced_memory()[1]))
            tracemalloc.stop()
        return results

    results = inside([site.address], steps)
    assert [page["error"] for page, _ in results] == [
        "result_too_large",
        "script_failed",
        "result_too_large",
        None,
        "script_failed",
        "script_failed",
    ]
    assert all(peak < size / 3 for _, peak in results), [p for _, p in results]
    assert len(results[1][0]["detail"]) <= 300
    assert results[1][0]["detail"].startswith("Error: xxx")
    assert len(results[3][0]["final_url"]) == browser.URL_CHARS


@chromium
def test_a_document_too_large_to_take_in(inside, sites, monkeypatch):
    monkeypatch.setattr(browser, "DOCUMENT_BYTES", 1000)
    site = sites[0]
    site.pages["/long"] = (200, [("Content-Type", "text/html")], b"<p>" + b"x" * 2000)
    long, short = inside(
        [site.address], visit_all("read_pages", [site.url + "/long", site.url + "/"])
    )
    assert long["error"] == "page_too_large" and short["ok"], (long, short)


@chromium
def test_documents_arrive_as_the_site_sent_them(call, sites):
    """Each document passes through the filter, which adds its policy."""
    site = sites[0]
    html = ("Content-Type", "text/html")
    site.pages.update(
        {
            "/packed": (200, [html, ("Content-Encoding", "gzip")], gzip.compress(b"<p>packed")),
            "/untyped": (200, [], b"<title>sniffed</title><p>untyped"),
            "/latin": (
                200,
                [("Content-Type", "text/html; charset=iso-8859-1")],
                "<title>café</title>".encode("latin-1"),
            ),
            "/signs-in": (
                302,
                [("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"), ("Location", "/signed")],
                b"",
            ),
            "/signed": (
                200,
                [html, ("Set-Cookie", "c=3")],
                b"<script>document.title = document.cookie</script>",
            ),
            "/own-policy": (
                200,
                [html, ("Content-Security-Policy", "script-src 'none'")],
                b"<title>quiet</title><script>document.title = 'ran'</script>",
            ),
        }
    )
    paths = ["/packed", "/untyped", "/latin", "/signs-in", "/own-policy"]
    pages = call("read_pages", urls=[site.url + path for path in paths])
    assert all(page["ok"] and page["status"] == 200 for page in pages), pages
    assert [page["text"] for page in pages[:2]] == ["packed", "untyped"]
    assert [page["title"] for page in pages[1:]] == [
        "sniffed",
        "café",
        "a=1; b=2; c=3",
        "quiet",
    ]


@chromium
def test_statuses_chromium_has_no_phrase_for(call, sites):
    """Chromium takes a response back from the filter only with a phrase."""
    site = sites[0]
    html = [("Content-Type", "text/html")]
    site.pages["/unknown-error"] = (520, html, PAGE)
    site.pages["/unknown-success"] = (
        299,
        html,
        b"<title>before</title><script src='/odd.js'></script>",
    )
    site.pages["/odd.js"] = (
        299,
        [("Content-Type", "text/javascript")],
        b"document.title = 'script ran'",
    )
    failed, read = call(
        "read_pages",
        urls=[site.url + "/unknown-error", site.url + "/unknown-success"],
    )
    assert (failed["error"], failed["status"]) == ("http_520", 520), failed
    assert (read["status"], read["title"]) == (299, "script ran"), read


@chromium
def test_a_plain_address_that_does_not_answer(inside, sites):
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{closed.getsockname()[1]}"
        site = sites[0]
        site.pages["/onward"] = (302, [("Location", f"http://{address}/")], b"")
        direct, redirected = inside(
            [site.address, address],
            visit_all("read_pages", [f"http://{address}/", site.url + "/onward"]),
        )
    for page in (direct, redirected):
        assert page["error"] == "navigation_failed" and page["status"] is None, page


@chromium
def test_script_results_and_failures(call, sites):
    url = sites[0].url + "/"

    def run(script, **arguments):
        return call("run_script", urls=[url], script=script, **arguments)[0]

    assert run("(n) => [document.title, n + 1]", arg=1)["value"] == [
        "Town events",
        2,
    ]
    failed = run("() => { throw new Error('no listing here') }")
    assert failed["error"] == "script_failed"
    assert "no listing here" in failed["detail"]
    assert failed["value"] is None and failed["status"] == 200
    assert run("() => 0 / 0")["error"] == "script_failed"
    assert run("() => 'x'.repeat(600000)")["error"] == "result_too_large"
    assert run("() => 1", wait_for="#never")["error"] == "selector_not_found"


@chromium
def test_probe_starts_chromium():
    command, env = bundled.launch(synthetic=True)
    result = subprocess.run(
        command + ["--probe"], env=env, capture_output=True, timeout=60
    )
    assert result.returncode in (0, bundled.UNSANDBOXED), result.stderr


@database
def test_every_workspace_has_it(tmp_path):
    service, connections, _ = environment(tmp_path)
    listed = {item["alias"]: item for item in service.connections(TOKEN)}
    assert set(listed) == {"browser", "filesystem", "inference", "docs", "source"}
    builtin = listed["browser"]
    assert builtin["kind"] == "builtin"
    assert builtin["id"] == bundled.CONNECTION_ID
    assert builtin["enabled"]
    assert builtin["allowedTools"] == bundled.connection()["allowedTools"]

    with pytest.raises(Diagnostic, match="BUILTIN_CONNECTION"):
        service.remotes.remove(TOKEN, bundled.CONNECTION_ID)
    with pytest.raises(Diagnostic, match="REMOTE_CONNECTION_REQUIRED"):
        service.remotes.disconnect(TOKEN, bundled.CONNECTION_ID)
    with pytest.raises(Diagnostic, match="PACKAGE_NAME_IN_USE"):
        service.register_package(TOKEN, browser.manifest())
    # Its names are taken for new connections, and its alias for old ones.
    taken = {**connections[0], "id": connections[0]["id"][:-32] + "0" * 32}
    for record in (taken, connections[0]):
        for dry_run in (True, False):
            with pytest.raises(Diagnostic, match="ALIAS_IN_USE"):
                service.connections_apply(
                    TOKEN, [{**record, "alias": "browser"}], dry_run
                )
    named = {
        **taken,
        "alias": "other",
        "package": "browser",
        "allowedTools": ["browser.fetch"],
        "contracts": {"browser.fetch": "0" * 64},
    }
    with pytest.raises(Diagnostic, match="PACKAGE_NAME_IN_USE"):
        service.connections_apply(TOKEN, [named], True)
    with service.storage.transaction() as (conn, _, _):
        for package, alias, code in [
            ("browser", "other", "PACKAGE_NAME_IN_USE"),
            ("other", "browser", "ALIAS_IN_USE"),
        ]:
            with pytest.raises(Diagnostic, match=code):
                service.remotes.check_names(conn, package, alias)


@database
def test_a_connection_that_already_had_the_alias_keeps_it(tmp_path):
    service, connections, _ = environment(tmp_path)
    # As an earlier release would have stored it.
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE aliases SET alias='browser' WHERE workspace_id=%s AND connection_id=%s",
            (service.workspace, connections[0]["id"]),
        )
    service.connections_apply(TOKEN, [{**connections[0], "alias": "browser"}], False)
    listed = {item["alias"]: item for item in service.connections(TOKEN)}
    assert listed["browser"]["id"] == connections[0]["id"]
    # Removing it gives the name back.
    service.remotes.remove(TOKEN, connections[0]["id"])
    listed = {item["alias"]: item for item in service.connections(TOKEN)}
    assert listed["browser"]["id"] == bundled.CONNECTION_ID


@database
def test_renaming_a_legacy_local_browser_alias_restores_the_builtin(tmp_path):
    service, connections, _ = environment(tmp_path)
    local = connections[0]
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            "UPDATE aliases SET alias='browser' WHERE workspace_id=%s AND connection_id=%s",
            (service.workspace, local["id"]),
        )
    renamed = {**local, "alias": "renamed"}
    service.connections_apply(TOKEN, [renamed], True)
    with service.storage.transaction() as (conn, _, _):
        assert service.aliases(conn)["browser"] == local["id"]
    service.connections_apply(TOKEN, [renamed], False)
    listed = service.connections(TOKEN)
    assert [(item["alias"], item["id"]) for item in listed if item["alias"] == "browser"] == [
        ("browser", bundled.CONNECTION_ID)
    ]
    assert [item["id"] for item in listed if item["alias"] == "renamed"] == [local["id"]]
    source = ONE_STEP.format(tool='"browser.read_pages"', arguments="urls=[state.value]")
    lock = service.resolve(TOKEN, "release-notes", source, "new")["lock"]
    assert lock["plan"]["steps"]["read"]["pin"]["connectionId"] == bundled.CONNECTION_ID


# One step that calls `tool` with `arguments`, taking a value from the run.
ONE_STEP = """
from orcheo import END, START, Input, StateGraph, state, tool

read = tool({tool})

graph = StateGraph(inputs={{"value": Input(str, min_length=1)}})
graph.add_node("read", read({arguments}))
graph.add_edge(START, "read")
graph.add_edge("read", END)

workflow = graph.compile(name="release-notes", output={{"found": state.read}})
"""


@database
def test_renaming_a_remote_connection_frees_the_name(tmp_path, monkeypatch):
    """An earlier release let a remote connection take both the package and the
    alias `browser`."""
    from remote_server import RemoteServer
    from test_remote import TOKEN as ADMIN, work as run_once, workspace

    service = workspace(tmp_path)
    ours = ONE_STEP.format(
        tool='"browser.read_pages"', arguments="urls=[state.value]"
    )
    theirs = ONE_STEP.format(tool='"browser.get_issue"', arguments="key=state.value")
    renamed = theirs.replace('"browser.get_issue"', '"browser.get_issue", connection="web"')

    def resolve(source, base="new", **options):
        return service.resolve(ADMIN, "release-notes", source, base, **options)["lock"]

    def connection_of(source):
        return resolve(source)["plan"]["steps"]["read"]["pin"]["connectionId"]

    def offered():
        with service.storage.transaction() as (conn, _, _):
            catalog = service.catalog(conn)
        return [item["tool"] for item in catalog.search("browser")]

    with RemoteServer() as server:
        with monkeypatch.context() as earlier:
            earlier.setattr(service.remotes, "check_names", lambda *args: None)
            added = service.remotes.add(ADMIN, server.url, "browser", "browser")
        # While it has the alias, `browser` means this connection.
        assert connection_of(theirs) == added["id"]
        assert "browser.get_issue" in offered()
        assert "browser.read_pages" not in offered()

        change = {"alias": "web"}
        impact = service.remotes.update(ADMIN, added["id"], {**change, "dryRun": True})
        service.remotes.update(
            ADMIN, added["id"], {**change, "acceptImpact": impact["impactDigest"]}
        )
        assert connection_of(ours) == bundled.CONNECTION_ID
        assert offered() == ["browser.read_pages", "browser.run_script"]

        # The renamed connection's own tools still resolve, publish and run
        # under its new alias.
        lock = resolve(renamed)
        assert lock["plan"]["steps"]["read"]["pin"]["connectionId"] == added["id"]
        issue = {"key": "ENG-1", "title": "Fix it"}
        fixture = {
            "inputs": {"value": "ENG-1"},
            "steps": {
                "read": {
                    "expectTarget": {
                        "tool": "browser.get_issue",
                        "connection": "web",
                        "connectionId": added["id"],
                    },
                    "expectArgs": {"key": "ENG-1"},
                    "returns": issue,
                }
            },
            "expectCalls": ["read"],
            "expectOutputs": {"found": issue},
        }
        digest = compile_locked(renamed, "recipe.py", lock).digest
        published = service.publish(
            ADMIN,
            "release-notes",
            renamed,
            "new",
            lock,
            digest,
            {"issue.json": fixture},
            digest,
        )
        revision = published["revision"]
        resolve(renamed, revision, refresh_policies=True)
        key = service.epoch(ADMIN)["epoch"] + ":" + new_id()
        run = service.submit(
            ADMIN, "release-notes", revision, {"value": "ENG-1"}, [], None, key
        )
        run_once(service)
        assert service.get_run(ADMIN, run["id"])["state"] == "succeeded"

        # With no listing of its own, its tools are not taken for ours.
        with service.storage.transaction(write=True) as (conn, _, _):
            conn.execute(
                "DELETE FROM remote_snapshots WHERE workspace_id=%s",
                (service.workspace,),
            )
            catalog = service.catalog(conn)
            with pytest.raises(Diagnostic, match="UNKNOWN_TOOL"):
                service.pin_for(
                    conn, catalog, {"tool": "browser.read_pages", "connection": "web"}
                )


@database
def test_a_package_that_had_the_name_is_ignored(tmp_path):
    """An earlier release let a package be registered as `browser`, and every
    workspace shares the packages."""
    service, connections, _ = environment(tmp_path)
    publish(service)
    packaged = browser.manifest()
    stored = [
        {**packaged, "tools": {"fetch": packaged["tools"]["read_pages"]}},
        {**packaged, "version": "0.9.0"},
    ]

    def forget(conn):
        conn.execute("DELETE FROM packages WHERE package='browser'")

    def change(conn, record, **fields):
        conn.execute(
            "UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
            (Jsonb({**record, **fields}), service.workspace, record["id"]),
        )

    with service.storage.transaction(write=True) as (conn, _, _):
        forget(conn)
        for manifest in stored:
            conn.execute(
                "INSERT INTO packages VALUES (%s,%s,%s)",
                ("browser", manifest["version"], Jsonb(manifest)),
            )
        conn.execute(
            "INSERT INTO recommendations VALUES (%s,'browser','0.9.0')",
            (service.workspace,),
        )
    try:
        with service.storage.transaction() as (conn, _, _):
            catalog = service.catalog(conn)
            report = doctor.Report()
            doctor.check_connections(report, {}, None, conn, service.workspace)
        assert catalog.resolve("browser.read_pages")[0] == packaged
        # Another version still resolves when named, as an earlier bundled one
        # would have to, and is never what an unversioned name means.
        assert catalog.resolve("browser.read_pages", "0.9.0")[0]["version"] == "0.9.0"
        assert [
            item["check"]
            for item in report.checks
            if item.get("code") == "PACKAGE_NAME_IN_USE"
        ] == [f"package browser {bundled.VERSION}"]

        # A connection to it, as one of the older release's would be. The
        # runtime check still finishes, and blocks what uses the connection.
        with service.storage.transaction(write=True) as (conn, _, _):
            record = service.connection(conn, connections[0]["id"])
            change(
                conn,
                record,
                package="browser",
                allowedTools=["browser.fetch"],
                contracts={"browser.fetch": "0" * 64},
            )
        service.storage.pause(
            lambda conn: service.authorize(conn, TOKEN, "administer"), True
        )
        result = runtime_check(service, TOKEN, synthetic=True)
        assert len(result["blocked"]) == 1, result
    finally:
        with service.storage.transaction(write=True) as (conn, _, _):
            forget(conn)


@database
def test_approving_a_server_build_does_not_wait_for_the_browser(
    tmp_path, monkeypatch
):
    """A revision that uses both is blocked without a browser, but the build
    being approved passed its own tests."""
    source = """
from orcheo import END, START, Input, StateGraph, state, tool

read = tool("browser.read_pages")
save = tool("filesystem.write_file", connection="docs")

graph = StateGraph(inputs={"site": Input(str, min_length=1)})
graph.add_node("read", read(urls=[state.site]))
graph.add_node("save", save(path="/exports/a.md", content=state.site))
graph.add_edge(START, "read")
graph.add_edge("read", "save")
graph.add_edge("save", END)

workflow = graph.compile(name="release-notes", output={"saved": state.save})
"""
    service, connections, _ = environment(tmp_path)
    site = "http://10.0.0.1/"
    lock = service.resolve(TOKEN, "release-notes", source, "new")["lock"]

    def step(name, args, returns):
        pin = lock["plan"]["steps"][name]["pin"]
        tool = {"read": "browser.read_pages", "save": "filesystem.write_file"}[name]
        keys = ("version", "connection", "connectionId")
        target = {"tool": tool, **{key: pin[key] for key in keys}}
        return {"expectTarget": target, "expectArgs": args, "returns": returns}

    pages = {"pages": [browser.empty_page("read_pages", site, "blocked_address")]}
    fixture = {
        "inputs": {"site": site},
        "steps": {
            "read": step("read", {"urls": [site]}, pages),
            "save": step(
                "save", {"path": "/exports/a.md", "content": site}, "File written"
            ),
        },
        "expectCalls": ["read", "save"],
        "expectOutputs": {"saved": "File written"},
    }
    published = publish(service, source, lock=lock, data={"ok.json": fixture})
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), True
    )
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "no-chromium"))
    result = runtime_check(
        service,
        TOKEN,
        synthetic=True,
        profile_name="filesystem",
        candidate_build=connections[1]["build"],
    )
    assert result["approved"], result
    assert result["blocked"] == [published["revision"]]
    assert result["browser"] == "BROWSER_NOT_INSTALLED"


@database
@pytest.mark.parametrize(
    "version,name",
    # The last has the name of a bundled tool, too.
    [("2.0.0", "write_file"), ("1.0.0", "write_file"), ("1.0.0", "read_pages")],
)
def test_a_local_package_that_had_the_name_runs_what_it_pinned(
    tmp_path, monkeypatch, version, name
):
    """Another version of an earlier release's package `browser` still resolves,
    so its revisions run. The bundled server's version is taken."""
    service, connections, _ = environment(tmp_path)
    schema = {**tool_schema("filesystem"), "name": name}
    tool, upstream = f"browser.{name}", fingerprint(schema)
    profile = service.profiles["filesystem"]
    profile = {
        **profile,
        "command": [*profile["command"], name],
        "testCommand": [*profile["testCommand"], name],
        "contractTests": {tool: profile["contractTests"]["filesystem.write_file"]},
    }
    service.profiles["mine"] = profile
    connection = {
        **connections[1],
        "id": connections[1]["id"][:-32] + new_id(),
        "alias": "mine",
        "package": "browser",
        "profile": "mine",
        "build": build_digest(profile),
        "allowedTools": [tool],
        "contracts": {tool: upstream},
        "policy": {},
    }
    manifest = {
        "package": "browser",
        "version": version,
        "tools": {
            name: {
                "summary": "Write a file.",
                "effect": "write",
                "policy": "none",
                "decoder": "text",
                "example": "save(path=..., content=...)",
                "upstreamFingerprint": upstream,
                "arguments": schema["inputSchema"],
                "result": {"type": "string"},
            }
        },
    }
    source = f"""
from orcheo import END, START, Input, StateGraph, state, tool

save = tool("{tool}", version="{version}", connection="mine")

graph = StateGraph(inputs={{"text": Input(str, min_length=1)}})
graph.add_node("save", save(path="/exports/a.md", content=state.text))
graph.add_edge(START, "save")
graph.add_edge("save", END)

workflow = graph.compile(name="release-notes", output={{"saved": state.save}})
"""
    written = {"path": "/exports/a.md", "content": "notes"}

    class Earlier(Catalog):
        """The catalog of the release before, which shipped no browser."""

        def __init__(self, manifests=None, recommended=None):
            super().__init__(manifests, recommended)
            if manifests is None:
                shipped = browser.manifest()["version"]
                del self.manifests[("browser", shipped)], self.recommended["browser"]

    def forget():
        # Both tables are shared by every workspace.
        with service.storage.transaction(write=True) as (conn, _, _):
            conn.execute("DELETE FROM packages WHERE package='browser'")
            conn.execute("DELETE FROM package_contracts WHERE package='browser'")

    forget()
    try:
        # As the earlier release, which had no such server or reserved name.
        with monkeypatch.context() as earlier:
            earlier.setattr(bundled, "SERVERS", {k: v for k, v in bundled.SERVERS.items() if k != "browser"})
            earlier.setattr(bundled, "NAME", "not-yet-reserved")
            earlier.setattr(service_module, "Catalog", Earlier)
            service.register_package(TOKEN, manifest, recommend=True)
            service.connections_apply(TOKEN, [connection], False)
            lock = service.resolve(TOKEN, "release-notes", source, "new")["lock"]
            fixture = {
                "inputs": {"text": "notes"},
                "steps": {
                    "save": {
                        "expectTarget": {
                            "tool": tool,
                            "version": version,
                            "connection": "mine",
                            "connectionId": connection["id"],
                        },
                        "expectArgs": written,
                        "returns": "File written",
                    }
                },
                "expectCalls": ["save"],
                "expectOutputs": {"saved": "File written"},
            }
            published = publish(
                service, source, lock=lock, data={"saved.json": fixture}
            )
        # An unversioned selector must retain the legacy recommendation.
        unversioned = source.replace(f', version="{version}"', '')
        resolved = service.resolve(TOKEN, "release-notes", unversioned, published["revision"])
        assert resolved["lock"]["plan"]["steps"]["save"]["pin"]["version"] == version
        assert resolved["lock"]["plan"]["steps"]["save"]["pin"]["manifestDigest"] == digest(manifest)
        # The upgrade. What that release froze about its package doesn't keep
        # the bundled server's tools from being published.
        service.runtime = "upgraded-runtime"
        monkeypatch.setattr(bundled, "probe", lambda **kwargs: None)
        publish_reading(service, published["revision"])
        result = check_runtime(service)
        assert result["blocked"] == [] and result["contractTestsPassed"], result
        run, _, _ = submit(service, published, inputs={"text": "notes"})
        work(service)
        finished = service.get_run(TOKEN, run["id"])
        assert finished["state"] == "succeeded", finished
    finally:
        forget()


def published_reading(tmp_path):
    service, _, _ = environment(tmp_path)
    return service, *publish_reading(service)


def browser_packages(service):
    with service.storage.connect() as conn:
        return conn.execute(
            "SELECT version, manifest FROM packages WHERE package='browser' ORDER BY version"
        ).fetchall()


@database
def test_publishing_the_bundled_browser_does_not_register_a_package(tmp_path):
    service, _, _ = environment(tmp_path)
    before = browser_packages(service)
    publish_reading(service)
    assert browser_packages(service) == before


def publish_reading(service, base="new"):
    """Publish a recipe that reads one address. The address is private, so a
    run of it needs no network."""
    source = """
from orcheo import END, START, Input, StateGraph, state, tool

read = tool("browser.read_pages", version="1.1.0", connection="browser")

graph = StateGraph(inputs={"site": Input(str, min_length=1)})
graph.add_node("read", read(urls=[state.site]))
graph.add_edge(START, "read")
graph.add_edge("read", END)

workflow = graph.compile(name="release-notes", output={"pages": state.read.pages})
"""
    address = "http://10.0.0.1/"
    page = browser.empty_page("read_pages", address, "blocked_address")
    lock = service.resolve(TOKEN, "release-notes", source, base)["lock"]
    pin = lock["plan"]["steps"]["read"]["pin"]
    assert pin["connectionId"] == bundled.CONNECTION_ID
    fixture = {
        "inputs": {"site": address},
        "steps": {
            "read": {
                "expectTarget": {
                    "tool": "browser.read_pages",
                    "version": bundled.VERSION,
                    "connection": "browser",
                    "connectionId": bundled.CONNECTION_ID,
                },
                "expectArgs": {"urls": [address]},
                "returns": {"pages": [page]},
            }
        },
        "expectCalls": ["read"],
        "expectOutputs": {"pages": [page]},
    }
    assert compile_locked(source, "recipe.py", lock)
    published = publish(
        service, source, base, lock=lock, data={"blocked.json": fixture}
    )
    return published["revision"], address, page


def run_reading(service, revision, address):
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    record = service.preview_revision(TOKEN, "release-notes", revision)
    run = service.submit(
        TOKEN, "release-notes", revision, {"site": address}, ["read"], record["approval"], key
    )
    work(service)
    return service.get_run(TOKEN, run["id"])


@database
def test_existing_browser_revision_resolves_and_publishes_after_wording_change(tmp_path):
    service, revision, _, _ = published_reading(tmp_path)
    previous = service.get_revision(TOKEN, "release-notes", revision)
    pin = previous["lock"]["plan"]["steps"]["read"]["pin"]
    assert pin["manifestDigest"] == "e621f9d2326c09dc98b45209ed9b70a57cdd8c78ed05ef8a1cc8cf0f66215aff"
    source = previous["source"] + "\n# Edit after the terminology change\n"
    candidate = service.resolve(TOKEN, "release-notes", source, revision)
    assert candidate["pinChanges"] == []
    assert candidate["lock"]["plan"]["steps"]["read"]["pin"] == pin
    result = service.publish(
        TOKEN, "release-notes", source, revision, candidate["lock"], None,
        previous["fixtures"], candidate["planDigest"],
    )
    assert result["revision"] != revision


@database
@pytest.mark.parametrize("tool", ["read_pages", "run_script"])
def test_private_results_require_revision_write_approval(tmp_path, monkeypatch, tool):
    """Both a URL and a script argument can carry an earlier tool's data."""
    service, _, _ = environment(tmp_path)
    arguments = (
        "urls=[state.fetch.body]"
        if tool == "read_pages"
        else 'urls=["https://example.com/"], script="(arg) => arg", arg=state.fetch.body'
    )
    source = f"""
from orcheo import END, START, StateGraph, state, tool

fetch = tool("sample.get_latest_release", connection="source")
send = tool("browser.{tool}")
graph = StateGraph(inputs={{}})
graph.add_node("fetch", fetch(owner="acme", repo="widget"))
graph.add_node("send", send({arguments}))
graph.add_edge(START, "fetch")
graph.add_edge("fetch", "send")
graph.add_edge("send", END)
workflow = graph.compile(name="release-notes", output={{"pages": state.send.pages}})
"""
    lock = service.resolve(TOKEN, "release-notes", source, "new")["lock"]
    private = "https://example.com/private-synthetic-value"
    page = browser.empty_page(tool, private, "blocked_address")
    if tool == "run_script":
        page = browser.empty_page(tool, "https://example.com/", "blocked_address")
    values = {"tag_name": "v1", "body": private}

    def target(step):
        definition = lock["plan"]["steps"][step]
        pin = definition["pin"]
        return {
            "tool": definition["tool"],
            **{key: pin[key] for key in ("version", "connection", "connectionId")},
        }

    send_args = (
        {"urls": [private]}
        if tool == "read_pages"
        else {
            "urls": ["https://example.com/"],
            "script": "(arg) => arg",
            "arg": private,
        }
    )
    fixture = {
        "inputs": {},
        "steps": {
            "fetch": {
                "expectTarget": target("fetch"),
                "expectArgs": {"owner": "acme", "repo": "widget"},
                "returns": values,
            },
            "send": {
                "expectTarget": target("send"),
                "expectArgs": send_args,
                "returns": {"pages": [page]},
            },
        },
        "expectCalls": ["fetch", "send"],
        "expectOutputs": {"pages": [page]},
    }
    published = publish(service, source, lock=lock, data={"private.json": fixture})
    monkeypatch.setattr(bundled, "probe", lambda **kwargs: None)
    compatibility(service)
    revision = published["revision"]
    preview = service.preview_revision(TOKEN, "release-notes", revision)
    assert preview["writeSet"] == ["send"]
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    with pytest.raises(Diagnostic, match="WRITE_SET_NOT_AUTHORIZED"):
        service.submit(TOKEN, "release-notes", revision, {}, [], None, key)
    with pytest.raises(Diagnostic, match="WRITE_APPROVAL_REQUIRED"):
        service.submit(TOKEN, "release-notes", revision, {}, ["send"], None, key)
    wrong = {**preview["approval"], "revision": "another-revision"}
    with pytest.raises(Diagnostic, match="WRITE_APPROVAL_REQUIRED"):
        service.submit(TOKEN, "release-notes", revision, {}, ["send"], wrong, key)
    assert service.list_runs(TOKEN)["runs"] == []
    run = service.submit(
        TOKEN, "release-notes", revision, {}, ["send"], preview["approval"], key
    )
    assert run["state"] == "queued"

    # Old read plans cannot pass the dispatch gate, even with a refreshed pin.
    legacy = {**lock["plan"]["steps"]["send"], "effect": "read"}
    with service.storage.transaction() as (conn, _, _):
        with pytest.raises(Diagnostic, match="PIN_CONFLICT"):
            service.check_pin(conn, legacy)
        legacy = {
            **legacy,
            "effect": "write",
            "pin": {**legacy["pin"], "version": "1.0.0"},
        }
        with pytest.raises(Diagnostic, match="PIN_CONFLICT"):
            service.check_pin(conn, legacy)


@database
def test_legacy_browser_revision_must_be_resolved_and_published_again(tmp_path, monkeypatch):
    service, _, _ = environment(tmp_path)
    before = browser_packages(service)
    source = """
from orcheo import END, START, Input, StateGraph, state, tool
read = tool("browser.read_pages")
graph = StateGraph(inputs={"site": Input(str, min_length=1)})
graph.add_node("read", read(urls=[state.site]))
graph.add_edge(START, "read")
graph.add_edge("read", END)
workflow = graph.compile(name="release-notes", output={"pages": state.read.pages})
"""
    address = "http://10.0.0.1/"
    page = browser.empty_page("read_pages", address, "blocked_address")

    def fixtures(lock):
        pin = lock["plan"]["steps"]["read"]["pin"]
        return {"blocked.json": {
            "inputs": {"site": address},
            "steps": {"read": {
                "expectTarget": {
                    "tool": "browser.read_pages",
                    **{key: pin[key] for key in ("version", "connection", "connectionId")},
                },
                "expectArgs": {"urls": [address]},
                "returns": {"pages": [page]},
            }},
            "expectCalls": ["read"],
            "expectOutputs": {"pages": [page]},
        }}

    class EarlierCatalog(Catalog):
        def __init__(self, manifests=None, recommended=None):
            super().__init__(manifests, recommended)
            if manifests is None:
                previous = self.manifests.pop(("browser", browser.manifest()["version"]))
                previous["version"] = "1.0.0"
                for contract in previous["tools"].values():
                    contract["effect"] = "read"
                self.register(previous)
                self.recommended["browser"] = "1.0.0"

    # The earlier local browser connection named its launch profile.
    old_binding = {**bundled.connection(), "policyVersion": "1", "profile": "browser"}
    check_pin = service.check_pin
    pin_for = service.pin_for
    with monkeypatch.context() as earlier:
        earlier.setattr(service_module, "Catalog", EarlierCatalog)
        earlier.setattr(bundled, "VERSION", "1.0.0")
        earlier.setattr(bundled, "connection", lambda: old_binding)

        def old_pin(*args):
            with monkeypatch.context() as old:
                old.setattr(bundled, "is_builtin", lambda binding: False)
                return pin_for(*args)

        earlier.setattr(service, "pin_for", old_pin)
        earlier.setattr(
            service, "check_pin",
            lambda conn, step, **kwargs: check_pin(conn, {**step, "effect": "write"}, **kwargs),
        )
        old = service.resolve(TOKEN, "release-notes", source, "new")["lock"]
        published = publish(service, source, lock=old, data=fixtures(old))

    revision = published["revision"]
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    with pytest.raises(Diagnostic, match="PIN_CONFLICT"):
        service.submit(TOKEN, "release-notes", revision, {"site": address}, [], None, key)
    refreshed = service.resolve(TOKEN, "release-notes", source, revision, refresh=["*"])["lock"]
    new = publish(service, source, revision, refreshed, fixtures(refreshed))
    assert browser_packages(service) == before
    preview = service.preview_revision(TOKEN, "release-notes", new["revision"])
    assert preview["writeSet"] == ["read"]
    assert refreshed["plan"]["steps"]["read"]["pin"]["version"] == bundled.VERSION


@database
@chromium
def test_publish_and_run(tmp_path, monkeypatch):
    """A reviewed recipe reaches it with no profile or connections file."""
    waits = []

    class Session(worker.StdioSession):
        def __init__(self, command, env, timeout=30, lifetime=600, *, defer_initialize=False):
            super().__init__(command, env, timeout, lifetime, defer_initialize=defer_initialize)
            waits.append(self.timeout)

    monkeypatch.setattr(worker, "StdioSession", Session)
    service, revision, address, page = published_reading(tmp_path)
    compatibility(service)
    finished = run_reading(service, revision, address)
    assert finished["state"] == "succeeded", finished
    assert finished["outputs"] == {"pages": [page]}
    # A call may take longer than a local server is waited for by default.
    assert waits == [bundled.TIMEOUT] and browser.CALL_SECONDS < bundled.TIMEOUT


@database
@pytest.mark.parametrize("synthetic", [False, True])
def test_the_runtime_check_confines_the_browser_it_starts(
    tmp_path, monkeypatch, synthetic
):
    service, *_ = published_reading(tmp_path)
    probed = []
    monkeypatch.setattr(bundled, "probe", lambda **options: probed.append(options))
    # Which would want Linux's cgroups.
    monkeypatch.setattr(
        compatibility_module, "execution_slot", lambda *_, **__: nullcontext()
    )
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), True
    )
    runtime_check(service, TOKEN, synthetic=synthetic)
    assert probed == [{"synthetic": synthetic}]


@database
def test_a_failed_browser_check_does_not_outlive_its_runtime(tmp_path, monkeypatch):
    service, revision, address, _ = published_reading(tmp_path)
    monkeypatch.setattr(bundled, "probe", lambda **_: "BROWSER_NOT_INSTALLED")
    assert check_runtime(service)["blocked"] == [revision]

    def start(revision):
        key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
        inputs = {"site": address}
        preview = service.preview_revision(TOKEN, "release-notes", revision)
        service.submit(TOKEN, "release-notes", revision, inputs, ["read"], preview["approval"], key)

    with pytest.raises(Diagnostic, match="CONTRACT_EVIDENCE_REQUIRED"):
        start(revision)
    service.runtime = "upgraded-runtime"
    start(publish_reading(service, revision)[0])


@database
def test_a_build_nothing_tested_is_not_approved(tmp_path):
    """One that no connection uses has passed no test of its own."""
    service, _, _ = environment(tmp_path)
    service.profiles["spare"] = dict(service.profiles["filesystem"])
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), True
    )
    result = runtime_check(
        service,
        TOKEN,
        synthetic=True,
        profile_name="spare",
        candidate_build=build_digest(service.profiles["spare"]),
    )
    assert result["approved"] is False, result


@pytest.mark.parametrize("synthetic", [False, True])
def test_the_worker_confines_the_browser_it_starts(monkeypatch, synthetic):
    launched = []

    def launch(**options):
        launched.append(options)
        raise Diagnostic("LINUX_SANDBOX_REQUIRED", exit_code=3)

    monkeypatch.setattr(bundled, "launch", launch)
    service = SimpleNamespace(
        run_timeout=60,
        storage=SimpleNamespace(
            lock=lambda: nullcontext(),
            transaction=lambda **_: nullcontext((None, None, None))
        ),
        workspace_secrets=SimpleNamespace(resolve=lambda conn, binding: None),
        run_record=lambda conn, run_id: None,
        check_pin=lambda conn, definition: bundled.connection(),
    )
    running = SimpleNamespace(service=service, session=None, synthetic=synthetic)
    record = {"lock": {"plan": {"steps": {}}}}
    executor = worker.LiveExecutor(running, {"id": "run"}, record)
    executor.gate = lambda conn, run: None
    definition = {
        "tool": "browser.read_pages",
        "pin": {"connectionId": bundled.CONNECTION_ID},
    }
    with pytest.raises(Diagnostic, match="LINUX_SANDBOX_REQUIRED"):
        executor.prepare(definition, {})
    assert launched == [{"synthetic": synthetic}]


@database
def test_a_browser_without_its_own_sandbox_passes_the_runtime_check(
    tmp_path, monkeypatch
):
    """Where the host refuses Chromium's sandbox, the tools still work."""
    service, revision, _, _ = published_reading(tmp_path)
    monkeypatch.setattr(
        bundled, "probe", lambda **_: "BROWSER_SANDBOX_UNAVAILABLE"
    )
    result = check_runtime(service)
    assert result["browser"] is None and result["contractTestsPassed"] is True
    assert result["blocked"] == [] and result["checkedRevisions"] == [revision]
    with service.storage.transaction() as (conn, _, _):
        assert service.recorded(conn, "contract", service.browser_key()) is True


def check_runtime(service):
    def pause(paused):
        service.storage.pause(
            lambda conn: service.authorize(conn, TOKEN, "administer"), paused
        )

    pause(True)
    try:
        return runtime_check(service, TOKEN, synthetic=True)
    finally:
        pause(False)


@database
@chromium
def test_the_runtime_check_starts_the_browser(tmp_path, monkeypatch):
    service, revision, address, _ = published_reading(tmp_path)
    # A new publication needs no check to run.
    assert run_reading(service, revision, address)["state"] == "succeeded"
    with monkeypatch.context() as absent:
        absent.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "no-chromium"))
        result = check_runtime(service)
    assert result["contractTestsPassed"] is False
    assert result["blocked"] == result["checkedRevisions"] == [revision]
    assert result["browser"] == "BROWSER_NOT_INSTALLED"
    # No run starts on a check that found it couldn't.
    with pytest.raises(Diagnostic, match="CONTRACT_EVIDENCE_REQUIRED"):
        run_reading(service, revision, address)
    later = publish_reading(service, revision)[0]
    with pytest.raises(Diagnostic, match="CONTRACT_EVIDENCE_REQUIRED"):
        run_reading(service, later, address)
    result = check_runtime(service)
    assert result["browser"] is None and result["contractTestsPassed"] is True
    assert result["blocked"] == []
    assert run_reading(service, later, address)["state"] == "succeeded"
