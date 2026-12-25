"""The bundled browser server. Cases that start Chromium need
`orcheo browser install`; service cases also need ORCHEO_TEST_DSN."""

import asyncio
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from orcheo import browser, bundled
from orcheo.compiler import compile_locked
from orcheo.core import Diagnostic, new_id
from orcheo.mcp import StdioSession, fingerprint
from test_service import TOKEN, compatibility, environment, publish, work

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
</head><body><h1>This week</h1><a href="/fair">The fair</a><img src="/poster.png">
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

# Every way a page's script can try to send something or reach elsewhere.
ESCAPES = r"""
async (elsewhere) => {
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
    """A local web server that records what reaches it."""

    def __init__(self):
        self.requests = requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self):
                requests.append(
                    (self.command, self.path, self.headers.get("Upgrade"))
                )
                if self.path.startswith("/redirect?"):
                    self.send_response(302)
                    self.send_header("Location", self.path.partition("?")[2])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = SCRIPTS.get(self.path, PAGE)
                self.send_response(404 if self.path == "/missing" else 200)
                self.send_header(
                    "Content-Type",
                    "text/javascript" if self.path in SCRIPTS else "text/html",
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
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
def call(sites):
    command, env = bundled.launch(synthetic=True)
    env[browser.ALLOW] = sites[0].address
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


def test_manifest_matches_the_server():
    listed = browser.tool_list(browser.manifest())
    contracts = bundled.connection()["contracts"]
    assert contracts == {f"browser.{tool['name']}": fingerprint(tool) for tool in listed}
    assert sorted(bundled.connection()["allowedTools"]) == [
        "browser.read_pages",
        "browser.run_script",
    ]


@pytest.mark.parametrize(
    "address",
    ["93.184.216.34", "2606:4700::6810:84e5", "::ffff:93.184.216.34"],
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
        "fd00::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "2002:7f00:1::",
        "64:ff9b::a00:1",
        "2001:0:4136:e378:8000:63bf:f5ff:fffe",
    ],
)
def test_private_addresses(address):
    assert not browser.is_public(address)


def test_the_gate_checks_every_address_a_name_has(monkeypatch):
    async def check(answers, port=443):
        async def getaddrinfo(*args, **kwargs):
            return [(None, None, None, "", (address, port)) for address in answers]

        monkeypatch.setattr(
            asyncio.get_running_loop(), "getaddrinfo", getaddrinfo
        )
        return await browser.Gate().resolve("events.example", port)

    assert asyncio.run(check(["93.184.216.34"])) == "93.184.216.34"
    for answers, port in [
        (["93.184.216.34", "10.0.0.1"], 443),
        ([], 443),
        (["93.184.216.34"], 8080),
        (["93.184.216.34"], 22),
    ]:
        with pytest.raises(browser.Refused):
            asyncio.run(check(answers, port))


def test_launch_needs_chromium(monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    assert not bundled.installed()
    with pytest.raises(Diagnostic, match="BROWSER_NOT_INSTALLED"):
        bundled.launch(synthetic=True)


def test_launch_is_sandboxed_with_the_network(monkeypatch):
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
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
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == "0"
    assert browser.ALLOW not in env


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
    # Images aren't loaded.
    assert all(path != "/poster.png" for _, path, _ in site.requests)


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
    assert [page["url"] for page in pages] == urls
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


@chromium
def test_nothing_but_reads_leaves_the_browser(call, sites):
    site, private = sites
    start, seen = len(site.requests), len(private.requests)
    (page,) = call(
        "run_script", urls=[site.url + "/"], script=ESCAPES, arg=private.url
    )
    assert page["ok"] and page["value"] == "done", page
    time.sleep(1)
    sent = site.requests[start:]
    assert ("GET", "/worker.js", None) in sent  # The attempts did run.
    assert [item for item in sent if item[0] not in browser.METHODS] == []
    assert [item for item in sent if item[2]] == []
    assert private.requests[seen:] == []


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
    assert set(listed) == {"browser", "docs", "source"}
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
    # Its names are taken for new connections.
    taken = {**connections[0], "id": connections[0]["id"][:-32] + "0" * 32}
    with pytest.raises(Diagnostic, match="ALIAS_IN_USE"):
        service.connections_apply(TOKEN, [{**taken, "alias": "browser"}], True)
    with service.storage.transaction() as (conn, _, _):
        for package, alias, code in [
            ("browser", "other", "PACKAGE_NAME_IN_USE"),
            ("other", "browser", "ALIAS_IN_USE"),
        ]:
            with pytest.raises(Diagnostic, match=code):
                service.remotes.check_names(conn, package, alias)


@database
@chromium
def test_publish_and_run(tmp_path):
    """A recipe reaches it with no profile, connections file or approval. The
    address is private, so the run needs no network."""
    source = """
from orcheo import END, START, Input, StateGraph, state, tool

read = tool("browser.read_pages", version="1.0.0", connection="browser")

graph = StateGraph(inputs={"site": Input(str, min_length=1)})
graph.add_node("read", read(urls=[state.site]))
graph.add_edge(START, "read")
graph.add_edge("read", END)

workflow = graph.compile(name="release-notes", output={"pages": state.read.pages})
"""
    service, _, _ = environment(tmp_path)
    address = "http://10.0.0.1/"
    page = browser.empty_page("read_pages", address, "blocked_address")
    lock = service.resolve(TOKEN, "release-notes", source, "new")["lock"]
    pin = lock["plan"]["steps"]["read"]["pin"]
    assert pin["connectionId"] == bundled.CONNECTION_ID
    fixture = {
        "inputs": {"site": address},
        "steps": {
            "read": {
                "expectTarget": {
                    "tool": "browser.read_pages",
                    "version": "1.0.0",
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
        service, source, lock=lock, data={"blocked.json": fixture}
    )
    compatibility(service)
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    revision = published["revision"]
    run = service.submit(
        TOKEN, "release-notes", revision, {"site": address}, [], None, key
    )
    work(service)
    finished = service.get_run(TOKEN, run["id"])
    assert finished["state"] == "succeeded", finished
    assert finished["outputs"] == {"pages": [page]}
