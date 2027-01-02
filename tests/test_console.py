"""Offline checks for the browser console and its HTTP serving.

These run without PostgreSQL: the console's static routes never touch the
service, and API routes are exercised against a small stand-in service.
"""

import hashlib
import http.client
import json
import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from threading import Thread

import pytest

from orcheo.api import API_POLICY, CONSOLE_POLICY, console_assets, create_server
from orcheo.core import Diagnostic

CONSOLE = Path(__file__).resolve().parents[1] / "src/orcheo/console"
TOKEN = "console-test-token"


class StubService:
    """Answers the few API operations these tests call."""

    workspace = "default"

    def record_key_use(self, token):
        pass

    def __init__(self):
        self.calls = []

    def workspace_status(self, token):
        if token != TOKEN:
            raise Diagnostic("ACCESS_DENIED", exit_code=3)
        return {
            "workspace": "default",
            "actor": "operator",
            "permissions": ["read"],
            "paused": False,
            "verified": True,
        }

    def list_runs(self, token, **query):
        if token != TOKEN:
            raise Diagnostic("ACCESS_DENIED", exit_code=3)
        self.calls.append(query)
        return {"runs": [], "next": None}


@pytest.fixture
def server():
    service = StubService()
    instance = create_server(service, port=0)
    thread = Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        yield instance, service
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=2)


def request(server, method, path, headers=None):
    instance, _ = server
    connection = http.client.HTTPConnection(
        "127.0.0.1", instance.server_port, timeout=5
    )
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_every_console_file_is_served_and_nothing_else():
    assets = console_assets()
    on_disk = {
        path.name
        for path in CONSOLE.iterdir()
        if path.is_file() and not path.name.startswith(".")
    }
    assert set(assets) == on_disk
    assert {"index.html", "app.js", "app.css", "favicon.svg"} <= set(assets)
    for name, (data, content_type, tag) in assets.items():
        assert data == (CONSOLE / name).read_bytes()
        assert content_type.split(";")[0] in {
            "text/html",
            "text/javascript",
            "text/css",
            "image/svg+xml",
        }
        assert re.fullmatch(r'"[0-9a-f]{32}"', tag)


def test_workflow_icon_license_is_in_served_ui():
    ui = console_assets()["ui.js"][0].decode()
    assert "Copyright (c) 2026 Lucide Icons and Contributors" in ui
    assert "Permission to use, copy, modify, and/or distribute this software" in ui
    assert "copyright notice and this permission notice appear in all copies." in ui
    assert "THE SOFTWARE IS PROVIDED \"AS IS\"" in ui


class Inspector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inline = []
        self.references = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "style" or "style" in values:
            self.inline.append(tag)
        if any(name.startswith("on") for name in values):
            self.inline.append(tag)
        if tag == "script":
            if not values.get("src"):
                self.inline.append(tag)
            else:
                self.references.append(values["src"])
        if tag == "link":
            self.references.append(values["href"])


def test_index_has_no_inline_code_and_references_served_assets():
    inspector = Inspector()
    inspector.feed((CONSOLE / "index.html").read_text())
    assert inspector.inline == []
    assert set(inspector.references) == {"favicon.svg", "app.css", "app.js"}
    assert set(inspector.references) <= set(console_assets())


def test_modules_never_render_html_strings_or_evaluate_code():
    forbidden = re.compile(
        r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function|"
        r"setAttribute\(\s*[\"']style|setAttribute\(\s*[\"']on"
    )
    vendor = CONSOLE / "mermaid-11-15-0.js"
    assert hashlib.sha256(vendor.read_bytes()).hexdigest() == (
        "70137e77bb273bb2ef972b86e8b0400cca8be53cb25bfc45911a186dc98665de"
    )
    for path in CONSOLE.glob("*.js"):
        if path != vendor:
            assert not forbidden.search(path.read_text()), path.name
    imports = re.compile(r'from\s+"([^"]+)"|import\s+"([^"]+)"')
    for path in CONSOLE.glob("*.js"):
        if path == vendor:
            continue
        for found in imports.finditer(path.read_text()):
            target = found[1] or found[2]
            # Only relative imports of files that are served.
            assert target.startswith("./") and target[2:] in console_assets()


def test_console_routes_and_security_headers(server):
    for path in ("/", "/ui"):
        status, headers, body = request(server, "GET", path)
        assert status == 302 and headers["Location"] == "ui/" and body == b""
    status, headers, body = request(server, "GET", "/ui/")
    assert status == 200
    assert body == (CONSOLE / "index.html").read_bytes()
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Content-Security-Policy"] == CONSOLE_POLICY
    assert "'unsafe-inline'" not in CONSOLE_POLICY
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["Cache-Control"] == "no-cache"
    for name, content_type in [
        ("app.js", "text/javascript; charset=utf-8"),
        ("app.css", "text/css; charset=utf-8"),
        ("favicon.svg", "image/svg+xml"),
    ]:
        status, headers, body = request(server, "GET", f"/ui/{name}?cache=1")
        assert status == 200 and headers["Content-Type"] == content_type
        assert body == (CONSOLE / name).read_bytes()


def test_unchanged_assets_revalidate(server):
    _, headers, _ = request(server, "GET", "/ui/app.js")
    tag = headers["ETag"]
    status, headers, body = request(
        server, "GET", "/ui/app.js", {"If-None-Match": f'"other", {tag}'}
    )
    assert status == 304 and body == b"" and headers["ETag"] == tag
    assert "Content-Length" not in headers
    status, _, body = request(server, "GET", "/ui/app.js", {"If-None-Match": '"stale"'})
    assert status == 200 and body


@pytest.mark.parametrize("name", ["diagram-frame.css", "diagram-frame.js", "mermaid-11-15-0.js"])
def test_sandbox_assets_revalidate_with_cross_origin_policy(server, name):
    status, headers, body = request(server, "GET", f"/ui/{name}")
    assert status == 200 and body
    tag = headers["ETag"]
    assert headers["Cross-Origin-Resource-Policy"] == "cross-origin"
    status, headers, body = request(server, "GET", f"/ui/{name}", {"If-None-Match": tag})
    assert status == 304 and body == b"" and headers["ETag"] == tag
    assert headers["Cross-Origin-Resource-Policy"] == "cross-origin"
    assert "Content-Length" not in headers


@pytest.mark.parametrize(
    "path",
    [
        "/ui/missing.js",
        "/ui/../api.py",
        "/ui/%2e%2e/api.py",
        "/ui/..%2fapi.py",
        "/ui/console/app.js",
        "/ui/App.js",
        "/ui/.hidden.js",
        "/ui/__init__.py",
        "/favicon.ico",
    ],
)
def test_unknown_console_paths_are_not_found(server, path):
    status, headers, body = request(server, "GET", path)
    assert status == 404
    assert headers["Content-Type"] == "application/json"
    assert headers["Content-Security-Policy"] == API_POLICY
    assert json.loads(body)["diagnostics"] == [{"code": "NOT_FOUND"}]


def test_api_still_requires_a_bearer_token(server):
    for method, path in [("GET", "/workspace"), ("POST", "/ui/"), ("GET", "/runs")]:
        status, headers, body = request(server, method, path)
        response = json.loads(body)
        assert status == 409 and not response["ok"]
        assert response["diagnostics"][0]["code"] == "ACCESS_DENIED"
        assert headers["Cache-Control"] == "no-store"
        assert headers["Content-Security-Policy"] == API_POLICY
    status, _, body = request(
        server, "GET", "/workspace", {"Authorization": "Bearer wrong"}
    )
    assert status == 409
    status, _, body = request(
        server, "GET", "/workspace", {"Authorization": f"Bearer {TOKEN}"}
    )
    assert status == 200 and json.loads(body)["data"]["actor"] == "operator"


def test_run_listing_query_parameters(server):
    _, service = server
    auth = {"Authorization": f"Bearer {TOKEN}"}
    status, _, _ = request(
        server,
        "GET",
        "/runs?recipe=release-notes&state=failed&limit=5&before=run_1",
        auth,
    )
    assert status == 200
    status, _, _ = request(server, "GET", "/runs", auth)
    assert status == 200
    assert service.calls == [
        {"recipe": "release-notes", "state": "failed", "limit": 5, "before": "run_1"},
        {"recipe": None, "state": None, "limit": 50, "before": None},
    ]
    for query in ("limit=abc", "limit=-1", "limit=99999", "bogus=1", "limit=1&limit=2"):
        status, _, body = request(server, "GET", f"/runs?{query}", auth)
        assert status == 400, query
        assert json.loads(body)["diagnostics"] == [{"code": "INVALID_REQUEST"}]
    assert len(service.calls) == 2


def test_each_diagnostic_has_one_console_message():
    text = (CONSOLE / "messages.js").read_text()
    codes = re.findall(r"^  ([A-Z][A-Z0-9_]+):", text, re.M)
    # A second entry would silently replace the first.
    assert [code for code, count in Counter(codes).items() if count > 1] == []
    assert {
        "AUTHORIZATION_SERVER_UNAVAILABLE",
        "CLIENT_REGISTRATION_FAILED",
        "CLIENT_REGISTRATION_UNSUPPORTED",
        "PUBLIC_URL_REQUIRED",
        "SERVICE_BUSY",
        "MCP_CONNECT_FAILED",
        "MCP_HTTP_ERROR",
        "MCP_INVALID_TOOL_LIST",
    } <= set(codes)


def test_workflow_api_routes_share_legacy_handlers():
    from orcheo.api import API

    for method, suffix in (
        ("GET", ""),
        ("POST", "/resolve"),
        ("POST", "/example/resolve"),
        ("GET", "/example/revisions"),
        ("POST", "/example/revisions"),
        ("GET", "/example/revisions/r_1"),
        ("POST", "/example/revisions/r_1/preview"),
    ):
        current, current_params, current_query = API.find(method, "/workflows" + suffix)
        legacy, legacy_params, legacy_query = API.find(method, "/recipes" + suffix)
        assert current is legacy
        assert current_params == legacy_params
        assert current_query == legacy_query
