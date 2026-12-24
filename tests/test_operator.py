"""What an operator meets on a host: the environment file, the CLI's defaults
and the commands that administer a workspace."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from orcheo import cli, mcp_server
from orcheo.catalog import Catalog
from orcheo.compatibility import runtime_check
from orcheo.core import Diagnostic
from orcheo.mcp import build_digest
from orcheo.remote import manifest
from remote_server import DEFAULT_TOOLS
from test_service import TOKEN, environment

ROOT = Path(__file__).resolve().parents[1]
ENVIRONMENT = ROOT / "deploy/workspace.env.example"
needs_database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)


def test_the_environment_example_loads_in_a_shell():
    """The guide's commands source the file with `sh`, and systemd reads the
    same file, dropping the quotes around a quoted value."""
    shell = shutil.which("dash") or shutil.which("sh")
    if not shell:
        pytest.skip("requires a POSIX shell")
    expected = {}
    for line in ENVIRONMENT.read_text().splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            expected[name] = value
    dump = "import json, os; print(json.dumps(dict(os.environ)))"
    result = subprocess.run(
        [shell, "-c", 'set -a; . "$1"; exec "$2" -I -c "$3"', "sh",
         str(ENVIRONMENT), sys.executable, dump],
        capture_output=True,
        env={},
        check=False,
    )
    assert result.returncode == 0, result.stderr
    loaded = json.loads(result.stdout)
    assert {name: loaded.get(name) for name in expected} == expected


@contextmanager
def answering(data, on_request=lambda: None):
    """A stand-in API on a free loopback port that answers every request with
    `data`, recording each path asked for."""
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            on_request()
            body = json.dumps(
                {"ok": True, "version": 1, "data": data, "diagnostics": []}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port, paths
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def client(monkeypatch):
    """The environment of a command run with only a workspace's token."""
    for name in ("ORCHEO_URL", "ORCHEO_PORT", "ORCHEO_CATALOG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ORCHEO_TOKEN", "operator-token")
    return monkeypatch


def test_commands_call_the_api_at_the_workspaces_port(client):
    with answering({"paused": True}) as (port, paths):
        client.setenv("ORCHEO_PORT", str(port))
        assert cli.api("GET", "/workspace") == {"paused": True}
        assert paths == ["/workspace"]
        # ORCHEO_URL still names the API when it is set.
        with answering({"paused": False}) as (other, _):
            client.setenv("ORCHEO_URL", f"http://127.0.0.1:{other}/")
            assert cli.api("GET", "/workspace") == {"paused": False}


def test_the_mcp_server_follows_events_at_the_workspaces_port(client):
    stop = threading.Event()
    with answering({}, on_request=stop.set) as (port, paths):
        client.setenv("ORCHEO_PORT", str(port))
        follower = threading.Thread(
            target=mcp_server.stream_events,
            args=("latest", stop, lambda event: None, lambda cursor: None),
            daemon=True,
        )
        follower.start()
        follower.join(5)
        stop.set()
        assert paths == ["/events/stream?after=latest"]


@pytest.mark.parametrize(
    "port,code",
    [("web", "SERVICE_CONFIGURATION_REQUIRED"), ("70000", "INVALID_PORT")],
)
def test_an_unusable_port_is_named_rather_than_called(client, port, code):
    client.setenv("ORCHEO_PORT", port)
    with pytest.raises(Diagnostic, match=code):
        cli.api("GET", "/workspace")


def nodes(*args):
    return cli.command(cli.parser().parse_args(["nodes", *args]))


def found(query):
    return {match["tool"] for match in nodes("search", query)[0]}


def workspace_packages():
    """What GET /packages answers for a workspace with a remote connection."""
    generated = manifest("tracker", "tracker", DEFAULT_TOOLS)
    return {
        "manifests": [*Catalog().manifests.values(), generated],
        "recommended": {"tracker": generated["version"]},
    }


def test_nodes_cover_the_workspaces_remote_tools(client):
    with answering(workspace_packages()) as (port, paths):
        client.setenv("ORCHEO_URL", f"http://127.0.0.1:{port}")
        assert "tracker.create_issue" in found("issue")
        assert nodes("show", "tracker.create_issue")[0]["effect"] == "write"
        # The bundled packages are still there.
        assert "github.get_latest_release" in found("release")
        assert set(paths) == {"/packages"}


def test_nodes_work_offline_without_a_token_or_a_server(client, tmp_path):
    with answering(workspace_packages()) as (port, paths):
        client.setenv("ORCHEO_URL", f"http://127.0.0.1:{port}")
        client.delenv("ORCHEO_TOKEN")
        assert "tracker.create_issue" not in found("issue")
        assert "github.get_latest_release" in found("release")
        # A snapshot named for offline work is used as it is.
        snapshot = tmp_path / "catalog.json"
        snapshot.write_text(json.dumps(workspace_packages()))
        client.setenv("ORCHEO_TOKEN", "operator-token")
        client.setenv("ORCHEO_CATALOG", str(snapshot))
        assert "tracker.create_issue" in found("issue")
        assert paths == []
    # A token whose API doesn't answer falls back to the bundled packages.
    client.delenv("ORCHEO_CATALOG")
    assert "github.get_latest_release" in found("release")
    assert nodes("show", "filesystem.write_file")[0]["effect"] == "write"


def head(service):
    with service.storage.transaction(snapshot=True) as (_, state, _):
        return state["committed"]


@needs_database
def test_approval_says_when_the_api_cannot_make_the_build(tmp_path):
    service, connections, _ = environment(tmp_path)
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), True
    )

    def approve(profile, build):
        return runtime_check(
            service, TOKEN, synthetic=True, profile_name=profile, candidate_build=build
        )

    approved = build_digest(service.profiles["filesystem"])
    assert approve("filesystem", approved)["approved"]
    # The API still holds the profiles it started with, so a build that only
    # the edited profile file makes is refused by name, and nothing changes.
    artifact = tmp_path / "patched-server"
    artifact.write_text("patched")
    edited = {**service.profiles["filesystem"], "artifacts": [str(artifact)]}
    before = head(service)
    with pytest.raises(Diagnostic, match="SERVER_BUILD_MISMATCH") as refused:
        approve("filesystem", build_digest(edited))
    assert refused.value.data["profile"] == "filesystem"
    assert "Restart" in refused.value.data["hint"]
    with pytest.raises(Diagnostic, match="SERVER_PROFILE_MISSING"):
        approve("added-since-the-api-started", approved)
    assert head(service) == before
    # Once the API has the edited profile, the same approval goes through.
    service.profiles["filesystem"] = edited
    assert approve("filesystem", build_digest(edited))["approved"]
