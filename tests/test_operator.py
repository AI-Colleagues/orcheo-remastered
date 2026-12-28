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

import test_remote as remote_tests
from orcheo import cli, mcp_server
from orcheo.catalog import Catalog
from orcheo.compatibility import runtime_check
from orcheo.core import Diagnostic, new_id
from orcheo.mcp import build_digest
from orcheo.remote import manifest
from orcheo.service import MCPToken
from remote_server import DEFAULT_TOOLS, RemoteServer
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


def test_an_update_installs_what_uv_sync_leaves_alone():
    """A host that predates the browser has none of its system libraries, and
    keeps its old unit's limits."""
    guide = (ROOT / "deploy/README.md").read_text()
    update = guide.split("## Runtime and server updates")[1].split("\n## ")[0]
    for step in [
        "uv sync --locked --no-dev",
        "orcheo-worker@.service",
        "systemctl daemon-reload",
        "apt-get install -y libatomic1",
        "playwright install-deps chromium",
        "orcheo browser install",
    ]:
        assert step in update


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
        assert "filesystem.write_file" in found("file")
        assert set(paths) == {"/packages"}


def test_nodes_work_offline_without_a_token_or_a_server(client, tmp_path):
    with answering(workspace_packages()) as (port, paths):
        client.setenv("ORCHEO_URL", f"http://127.0.0.1:{port}")
        client.delenv("ORCHEO_TOKEN")
        assert "tracker.create_issue" not in found("issue")
        assert "filesystem.write_file" in found("file")
        # A snapshot named for offline work is used as it is.
        snapshot = tmp_path / "catalog.json"
        snapshot.write_text(json.dumps(workspace_packages()))
        client.setenv("ORCHEO_TOKEN", "operator-token")
        client.setenv("ORCHEO_CATALOG", str(snapshot))
        assert "tracker.create_issue" in found("issue")
        assert paths == []
    # A token whose API doesn't answer falls back to the bundled packages.
    client.delenv("ORCHEO_CATALOG")
    assert "github.get_latest_release" not in found("release")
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


def declaration(service, url, **changes):
    """A `connections apply` entry for a remote connection."""
    epoch = service.epoch(remote_tests.TOKEN)["epoch"]
    return {
        "id": f"conn_{epoch}_{new_id()}",
        "kind": "remote",
        "alias": "tracker",
        "package": "tracker",
        "url": url,
        "auth": "oauth",
        "enabled": True,
        **changes,
    }


@needs_database
def test_connections_apply_declares_a_remote_connection_to_sign_in_to(tmp_path):
    service = remote_tests.workspace(tmp_path)
    token = remote_tests.TOKEN
    with RemoteServer(auth="oauth") as server:
        entry = declaration(service, server.url)
        preview = service.connections_apply(token, [entry], True)
        assert preview["changes"] == [
            {
                "id": entry["id"],
                "alias": "tracker",
                "previousId": None,
                "policyChanged": True,
                "enabled": True,
            }
        ]
        assert preview["blocked"] == [] and remote_tests.own_connections(service, token) == []
        service.connections_apply(token, [entry], False)
        # Declared without a credential or a word to the server.
        assert server.requests == []
        [connection] = remote_tests.own_connections(service, token)
        assert connection["id"] == entry["id"] and connection["kind"] == "remote"
        assert (connection["signIn"], connection["snapshot"]) == ("required", None)
        added = service.list_audit(token, "remote-connection-add")["events"]
        assert [event["details"]["connection"] for event in added] == [entry["id"]]
        with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
            service.resolve(token, remote_tests.RECIPE, remote_tests.SOURCE, "new")

        remote_tests.sign_in(service, entry["id"])
        published, _ = remote_tests.publish(service)
        run = remote_tests.submit(service, published)
        remote_tests.work(service)
        assert service.get_run(token, run["id"])["state"] == "succeeded"

        # Applying the same file again changes nothing, and any other entry
        # for the connection is refused.
        [before] = remote_tests.own_connections(service, token)
        preview = service.connections_apply(token, [entry], True)
        assert preview["changes"][0]["policyChanged"] is False
        service.connections_apply(token, [entry], False)
        assert remote_tests.own_connections(service, token) == [before]
        assert before["signIn"] == "active"
        for change in (
            {"enabled": False},
            {"url": "https://elsewhere.example/mcp"},
            {"auth": "token"},
            {"alias": "other"},
            {"package": "other"},
            {"disabledTools": ["tracker.notes"]},
        ):
            for dry_run in (True, False):
                with pytest.raises(Diagnostic, match="REMOTE_CONNECTION_IN_CONSOLE"):
                    service.connections_apply(token, [{**entry, **change}], dry_run)
        assert remote_tests.own_connections(service, token) == [before]
        assert len(service.list_audit(token, "remote-connection-add")["events"]) == 1


@needs_database
def test_a_declared_token_connection_takes_its_token_in_the_console(tmp_path):
    service = remote_tests.workspace(tmp_path)
    token = remote_tests.TOKEN
    with RemoteServer(auth="token") as server:
        entry = declaration(
            service, server.url, auth="token", disabledTools=["tracker.notes"]
        )
        service.connections_apply(token, [entry], False)
        assert server.requests == []
        service.remotes.replace_token(token, entry["id"], server.static_token)
        [connection] = remote_tests.own_connections(service, token)
        assert connection["signIn"] == "active" and connection["snapshot"]["tools"]
        assert connection["disabledTools"] == ["tracker.notes"]


@needs_database
def test_connections_apply_refuses_remote_entries_it_could_not_keep(tmp_path):
    service = remote_tests.workspace(tmp_path)
    token = remote_tests.TOKEN
    url = "https://tracker.example/mcp"
    cases = [
        ({"auth": "none"}, "INVALID_CONNECTION_CONFIG"),
        ({"token": "a-credential"}, "INVALID_CONNECTION_CONFIG"),
        ({"enabled": "yes"}, "INVALID_CONNECTION_CONFIG"),
        ({"disabledTools": ["other.tool"]}, "INVALID_CONNECTION_CONFIG"),
        ({"url": "http://tracker.example/mcp"}, "HTTPS_REQUIRED"),
        ({"url": "tracker"}, "INVALID_REMOTE_URL"),
        ({"package": "Tracker"}, "INVALID_PACKAGE_NAME"),
        ({"package": "browser"}, "PACKAGE_NAME_IN_USE"),
        ({"alias": "Not an alias"}, "INVALID_ALIAS"),
        ({"id": "conn_mine"}, "INVALID_NEW_CONNECTION_ID"),
    ]
    for change, code in cases:
        with pytest.raises(Diagnostic, match=code):
            service.connections_apply(
                token, [{**declaration(service, url), **change}], False
            )
    missing = declaration(service, url)
    del missing["url"]
    with pytest.raises(Diagnostic, match="INVALID_CONNECTION_CONFIG"):
        service.connections_apply(token, [missing], False)
    # Its package belongs to it alone within one file too.
    local = {
        key: value
        for key, value in declaration(service, url, alias="issues").items()
        if key in ("id", "alias", "package", "enabled")
    } | {
        "profile": "tracker",
        "build": "1" * 64,
        "allowedTools": ["tracker.get_issue"],
        "contracts": {"tracker.get_issue": "2" * 64},
        "policy": {},
    }
    for other in (local, declaration(service, url, alias="second")):
        with pytest.raises(Diagnostic, match="PACKAGE_NAME_IN_USE"):
            service.connections_apply(
                token, [declaration(service, url), other], False
            )
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.connections_apply(
            MCPToken(remote_tests.READER), [declaration(service, url)], False
        )
    assert service.connections_apply(
        MCPToken(token), [declaration(service, url)], True
    )["changes"]
    assert remote_tests.own_connections(service, token) == []
    # A declared alias is the connection's own.
    service.connections_apply(token, [declaration(service, url)], False)
    with pytest.raises(Diagnostic, match="ALIAS_IN_USE"):
        service.connections_apply(
            token, [declaration(service, url, package="second")], False
        )
    # A local connection's ID can't be declared again as a remote one.
    local |= {
        "alias": "files",
        "package": "files",
        "allowedTools": ["files.write"],
        "contracts": {"files.write": "2" * 64},
    }
    service.connections_apply(token, [local], False)
    reused = declaration(
        service, url, id=local["id"], alias="third", package="third"
    )
    with pytest.raises(Diagnostic, match="INVALID_NEW_CONNECTION_ID"):
        service.connections_apply(token, [reused], False)


@pytest.mark.parametrize("code", ["UNKNOWN_REFRESH_STEP", "INVALID_FIXTURE_NAME"])
def test_agents_get_a_hint_for_a_code_they_can_act_on(code):
    result = mcp_server.failure({"code": code})["structuredContent"]
    assert result["diagnostics"][0].get("hint")
