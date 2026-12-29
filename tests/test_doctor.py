"""Host preflight checks. Database cases need ORCHEO_TEST_DSN."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from threading import Thread

import pytest
from cryptography.fernet import Fernet

from orcheo import doctor
from orcheo.core import canonical
from orcheo.doctor import check_broker
from orcheo.mcp import build_digest

FAKE = Path(__file__).with_name("fake_mcp.py")
database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)


def by_name(checks):
    return {item["check"]: item for item in checks}


@pytest.fixture(autouse=True)
def isolate_broker(monkeypatch):
    # Other doctor tests never contact a host's default Redis instance.
    monkeypatch.setattr(doctor, "check_broker", lambda report, env: report.add("broker", "pass"))


def test_broker_check_redacts_credentials_and_errors():
    url = "redis://user:private-password@localhost:6379/0"
    report = doctor.Report()
    assert check_broker(report, {"ORCHEO_BROKER_URL": url},
                        lambda _: SimpleNamespace(ping=lambda: True, close=lambda: None))
    assert report.checks[0]["status"] == "pass"

    def failed(_):
        raise OSError(url)

    report = doctor.Report()
    assert not check_broker(report, {"ORCHEO_BROKER_URL": url}, failed)
    assert report.checks[0]["code"] == "BROKER_UNAVAILABLE"
    assert "private-password" not in repr(report.checks)
    report = doctor.Report()
    assert not check_broker(report, {"ORCHEO_BROKER_URL": "bad://private-password"}, failed)
    assert "private-password" not in repr(report.checks)


def test_configuration_reports_missing_and_invalid_settings():
    report = doctor.Report()
    assert not doctor.check_configuration(
        report,
        {"ORCHEO_DSN": "postgresql://x", "ORCHEO_PORT": "0", "ORCHEO_WORKSPACE": "a b"},
    )
    item = report.checks[0]
    assert item["code"] == "SERVICE_CONFIGURATION_REQUIRED"
    assert item["detail"] == {
        "missing": ["ORCHEO_STATE_DIR", "ORCHEO_PAYLOAD_KEY"],
        "invalid": ["ORCHEO_PORT", "ORCHEO_WORKSPACE"],
    }
    assert "environment file" in item["hint"] and "1 to 65535" in item["hint"]
    report = doctor.Report()
    env = {
        "ORCHEO_DSN": "postgresql://x",
        "ORCHEO_STATE_DIR": "/srv/state",
        "ORCHEO_PAYLOAD_KEY": "not-a-key",
    }
    assert doctor.check_configuration(report, env)
    assert not doctor.check_payload_key(report, env)
    assert [item["code"] for item in report.checks[1:]] == ["INVALID_PAYLOAD_KEY"]
    counts, diagnostics = report.result()
    assert counts == {"pass": 1, "warn": 0, "fail": 1, "skip": 0}
    assert diagnostics[0]["severity"] == "error"
    assert diagnostics[0]["check"] == "payload key"


def test_host_needs_systemd_cgroup_v2_and_working_namespaces(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "sys/fs/cgroup").mkdir(parents=True)
    (root / "sys/fs/cgroup/cgroup.controllers").write_text("cpu memory pids\n")
    (root / "proc/sys/user").mkdir(parents=True)
    (root / "proc/sys/user/max_user_namespaces").write_text("0\n")
    uname = os.uname()
    monkeypatch.setattr(
        doctor.os,
        "uname",
        lambda: os.uname_result(("Linux", "host", "6.8.0", "#1", uname.machine)),
    )
    monkeypatch.setattr(
        doctor, "check_sandbox", lambda report, root: report.skip("sandbox", "test")
    )
    report = doctor.Report()
    assert doctor.check_platform(report, root)
    checks = by_name(report.checks)
    assert checks["platform"]["status"] == "pass"
    assert checks["systemd"]["code"] == "SYSTEMD_REQUIRED"
    assert checks["cgroup"] == {
        "check": "cgroup",
        "status": "pass",
        "detail": {"version": 2},
    }
    monkeypatch.undo()

    def refused(command, **options):
        # The trial mirrors the worker's namespaces around a no-op command.
        assert command[:2] == [sys.executable, "--unshare-all"]
        assert command[-2] == "--" and options["timeout"] == 10
        return subprocess.CompletedProcess(
            command, 1, b"", b"bwrap: No permissions to create new namespace\n"
        )

    report = doctor.Report()
    doctor.check_sandbox(report, root, refused, bwrap=sys.executable)
    item = report.checks[0]
    assert item["code"] == "USER_NAMESPACES_UNAVAILABLE"
    assert item["detail"] == {
        "error": "bwrap: No permissions to create new namespace",
        "sysctl": {"user.max_user_namespaces": "0"},
    }
    report = doctor.Report()
    doctor.check_sandbox(
        report,
        root,
        lambda command, **options: subprocess.CompletedProcess(command, 0, b"", b""),
        bwrap=sys.executable,
    )
    assert report.checks[0]["status"] == "pass"
    report = doctor.Report()
    doctor.check_sandbox(report, root, refused, bwrap=str(tmp_path / "missing"))
    assert report.checks[0]["code"] == "BUBBLEWRAP_REQUIRED"


def profile(tmp_path, **changes):
    mounts = tmp_path / "mounts"
    mounts.mkdir(exist_ok=True)
    value = {
        "package": "sample",
        "command": [sys.executable, str(FAKE)],
        "artifacts": [str(FAKE)],
        "readOnlyPaths": [str(mounts)],
        "testCredentialRef": "TEST_GITHUB_TOKEN",
    }
    value.update(changes)
    return {key: item for key, item in value.items() if item is not None}


def test_profile_checks_mirror_what_the_worker_needs(tmp_path):
    env = {"TEST_GITHUB_TOKEN": "x"}
    status, detail = doctor.profile_problem(profile(tmp_path), env, False)
    assert status == "pass" and detail == {"build": build_digest(profile(tmp_path))}
    exports, tests = tmp_path / "exports", tmp_path / "exports-test"
    exports.mkdir()
    tests.mkdir()
    filesystem = profile(
        tmp_path,
        package="filesystem",
        exportDirectory=str(exports),
        testExportDirectory=str(tests),
        testCredentialRef=None,
    )
    assert doctor.profile_problem(filesystem, {}, False)[0] == "pass"
    cases = [
        (profile(tmp_path, synthetic=True), "fail", "SYNTHETIC_PROFILE"),
        (
            profile(tmp_path, artifacts=[str(tmp_path / "gone")]),
            "fail",
            "BUILD_ARTIFACT_UNAVAILABLE",
        ),
        (profile(tmp_path, command=["relative"]), "fail", "INVALID_SERVER_PROFILE"),
        (
            profile(tmp_path, command=[str(FAKE)]),
            "fail",
            "SERVER_COMMAND_UNAVAILABLE",
        ),
        (
            profile(tmp_path, readOnlyPaths=[str(tmp_path / "absent")]),
            "fail",
            "SANDBOX_MOUNT_UNAVAILABLE",
        ),
        (
            {**filesystem, "exportDirectory": str(tmp_path / "nowhere")},
            "fail",
            "EXPORT_VOLUME_REQUIRED",
        ),
        (
            {**filesystem, "testExportDirectory": str(tmp_path / "nowhere")},
            "warn",
            "EXPORT_VOLUME_REQUIRED",
        ),
        (
            {**filesystem, "testExportDirectory": str(exports)},
            "warn",
            "DISPOSABLE_VOLUME_REQUIRED",
        ),
        (profile(tmp_path), "warn", "CREDENTIAL_UNAVAILABLE"),
    ]
    for value, status, code in cases:
        found = doctor.profile_problem(value, {}, False)
        assert (found[0], found[1]["code"]) == (status, code), value
        assert found[1]["hint"]
    missing = profile(tmp_path, artifacts=[str(FAKE), str(tmp_path / "gone")])
    assert doctor.profile_problem(missing, {}, False)[1]["path"] == str(
        tmp_path / "gone"
    )


class Answer(BaseHTTPRequestHandler):
    body = b""

    def do_GET(self):
        self.send_response(401)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass


@pytest.mark.parametrize(
    "body,status,code",
    [
        (
            canonical({"version": 1, "ok": False, "data": None, "diagnostics": []}),
            "pass",
            None,
        ),
        (b"<html>another program</html>", "fail", "PORT_IN_USE"),
    ],
)
def test_port_check_recognizes_orcheo_without_sending_a_token(body, status, code):
    handler = type("Handler", (Answer,), {"body": body})
    seen = []

    class Recording(handler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            super().do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Recording)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        report = doctor.Report()
        doctor.check_port(report, {"ORCHEO_PORT": str(server.server_port)})
    finally:
        server.shutdown()
        server.server_close()
    item = report.checks[0]
    assert item["status"] == status and item.get("code") == code
    assert seen == [None]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    report = doctor.Report()
    doctor.check_port(report, {"ORCHEO_PORT": str(free)})
    assert report.checks[0]["detail"] == {"port": free, "listening": False}


def test_state_directory_must_exist_be_absolute_and_writable(tmp_path, monkeypatch):
    report = doctor.Report()
    assert not doctor.check_state_volume(report, tmp_path / "missing")
    assert not doctor.check_state_volume(report, "relative/state")
    assert doctor.check_state_volume(report, tmp_path)
    monkeypatch.setattr(doctor.os, "access", lambda *args: False)
    assert not doctor.check_state_volume(report, tmp_path)
    assert [item.get("code") for item in report.checks] == [
        "STATE_VOLUME_UNAVAILABLE", "STATE_VOLUME_UNAVAILABLE", None,
        "STATE_VOLUME_NOT_WRITABLE",
    ]


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o1777])
def test_state_directory_rejects_other_writers(tmp_path, mode):
    tmp_path.chmod(mode)
    try:
        report = doctor.Report()
        assert not doctor.check_state_volume(report, tmp_path)
        check, = report.checks
        assert check["status"] == "fail"
        assert check["code"] == "STATE_VOLUME_PERMISSIONS"
        assert "chmod go-w" in check["hint"]
        # The installed helper still passes legacy device arguments.
        assert not doctor.check_state_volume(doctor.Report(), tmp_path, None, None)
    finally:
        tmp_path.chmod(0o700)


@database
def test_doctor_reads_a_workspace_without_changing_it(tmp_path, monkeypatch):
    from orcheo.service import runtime_id
    from test_service import compatibility, environment, publish, submit

    key = Fernet.generate_key().decode()
    service, connections, _ = environment(tmp_path, key=key)
    published = publish(service)
    compatibility(service)
    submit(service, published)
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"profiles": service.profiles}))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    env = {
        "ORCHEO_DSN": os.environ["ORCHEO_TEST_DSN"],
        "ORCHEO_WORKSPACE": service.workspace,
        "ORCHEO_STATE_DIR": str(service.storage.directory),
        "ORCHEO_PAYLOAD_KEY": key,
        "ORCHEO_PROFILES": str(profiles),
        "ORCHEO_PORT": str(free),
    }
    state = service.storage.state_path.read_bytes()

    data, diagnostics, code = doctor.diagnose(env)
    checks = by_name(data["checks"])
    for name in ("configuration", "database", "schema", "workspace", "history"):
        assert checks[name]["status"] == "pass", checks[name]
    assert checks["database"]["detail"]["encoding"] == "UTF8"
    assert checks["payload key"]["detail"] == {"matched": ["revision", "run"]}
    assert checks["history"]["detail"] == {"paused": False}
    # The test profiles are synthetic, which a production worker refuses.
    assert checks["profile sample"]["code"] == "SYNTHETIC_PROFILE"
    assert checks["connection source"]["status"] == "pass"
    assert checks["connection docs"]["status"] == "pass"
    # Evidence was recorded for the test runtime, not this installation's.
    blocked = checks["recipes"]
    assert blocked["status"] == "warn" and blocked["code"] == "RECIPES_BLOCKED"
    assert [item["code"] for item in blocked["detail"]["blocked"]] == [
        "FIXTURE_EVIDENCE_REQUIRED"
    ]
    assert code == 1 and data["runtime"] == runtime_id()
    assert {item["code"] for item in diagnostics} >= {
        "SYNTHETIC_PROFILE",
        "RECIPES_BLOCKED",
    }

    # A key that didn't sign the locks or encrypt the inputs.
    other = {**env, "ORCHEO_PAYLOAD_KEY": Fernet.generate_key().decode()}
    checks = by_name(doctor.diagnose(other)[0]["checks"])
    assert checks["payload key"]["code"] == "PAYLOAD_KEY_MISMATCH"
    assert checks["recipes"]["status"] in ("pass", "warn")

    # Server artifacts that differ from the approved build.
    extra = tmp_path / "patched.py"
    extra.write_text("# patched\n")
    changed = json.loads(profiles.read_text())
    changed["profiles"]["sample"]["artifacts"].append(str(extra))
    patched = tmp_path / "patched.json"
    patched.write_text(json.dumps(changed))
    checks = by_name(
        doctor.diagnose({**env, "ORCHEO_PROFILES": str(patched)})[0]["checks"]
    )
    mismatch = checks["connection source"]
    assert mismatch["code"] == "SERVER_BUILD_MISMATCH"
    assert mismatch["detail"] == {
        "approved": connections[0]["build"],
        "installed": build_digest(changed["profiles"]["sample"]),
    }
    assert "orcheo servers approve sample --build" in mismatch["hint"]

    # A workspace name that doesn't exist lists the ones that do.
    checks = by_name(
        doctor.diagnose({**env, "ORCHEO_WORKSPACE": "absent"})[0]["checks"]
    )
    assert checks["workspace"]["code"] == "WORKSPACE_NOT_INITIALIZED"
    existing = checks["workspace"]["detail"]["existing"]
    assert existing == sorted(existing) and 0 < len(existing) <= 20

    # Disagreeing history is reported, never repaired or paused by doctor.
    record = json.loads(state)
    record["committed"] = {**record["committed"], "number": 999}
    service.storage.state_path.write_bytes(canonical(record))
    checks = by_name(doctor.diagnose(env)[0]["checks"])
    assert checks["history"]["code"] == "HISTORY_UNVERIFIED"
    assert checks["recipes"]["status"] == "skip"
    assert service.storage.state_path.read_bytes() == canonical(record)
    service.storage.state_path.write_bytes(state)
    assert by_name(doctor.diagnose(env)[0]["checks"])["history"]["status"] == "pass"
    assert service.storage.state_path.read_bytes() == state

    # A state file that can't be read is reported like any other failed check.
    read = Path.read_bytes

    def refuse(self):
        if self == service.storage.state_path:
            raise PermissionError(13, "Permission denied")
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    checks = by_name(doctor.diagnose(env)[0]["checks"])
    assert checks["history"]["code"] == "HISTORY_STATE_UNREADABLE"
    assert checks["recipes"]["status"] == "skip"


def test_doctor_command_reports_through_the_envelope(monkeypatch):
    for name in list(os.environ):
        if name.startswith("ORCHEO_"):
            monkeypatch.delenv(name)
    result = subprocess.run(
        [sys.executable, "-m", "orcheo.cli", "doctor", "--json"],
        capture_output=True,
        check=False,
    )
    response = json.loads(result.stdout)
    assert result.returncode == 1 and response["ok"] is False
    checks = by_name(response["data"]["checks"])
    assert checks["configuration"]["code"] == "SERVICE_CONFIGURATION_REQUIRED"
    assert checks["database"] == {
        "check": "database",
        "status": "skip",
        "detail": {"reason": "configuration incomplete"},
    }
    assert response["data"]["summary"]["fail"] == len(
        [item for item in response["diagnostics"] if item["severity"] == "error"]
    )


def test_doctor_reports_invalid_process_broker_url_without_disclosing_it(tmp_path):
    # Validate the process environment before initializing the Celery app.
    url = "redis://synthetic-user:synthetic-password@localhost:invalid/0"
    env = {
        "ORCHEO_BROKER_URL": url,
        "ORCHEO_DSN": "invalid_dsn",
        "ORCHEO_STATE_DIR": str(tmp_path),
        "ORCHEO_PAYLOAD_KEY": Fernet.generate_key().decode(),
        "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "no-browser"),
    }
    result = subprocess.run(
        [sys.executable, "-m", "orcheo.cli", "doctor", "--json"],
        env=env, capture_output=True, text=True, check=False, timeout=30,
    )
    response = json.loads(result.stdout)
    assert result.returncode == 1 and response["ok"] is False
    checks = by_name(response["data"]["checks"])
    assert checks["configuration"]["status"] == "pass"
    assert checks["broker"]["code"] == "SERVICE_CONFIGURATION_REQUIRED"
    assert checks["broker"]["status"] == "fail"
    assert "database" in checks and "profiles" in checks
    for secret in (url, "synthetic-user", "synthetic-password"):
        assert secret not in result.stdout and secret not in result.stderr


def test_public_access_reports_the_address_and_limits_in_force():
    from orcheo.doctor import Report, check_public_access

    report = Report()
    check_public_access(
        report,
        {"ORCHEO_PUBLIC_URL": "https://orcheo.example.com/", "ORCHEO_MAX_BODY_BYTES": "1048576"},
    )
    check_public_access(
        report,
        {"ORCHEO_PUBLIC_URL": "https://orcheo.example.com", "ORCHEO_TRUST_PROXY": "1"},
    )
    check_public_access(report, {"ORCHEO_PUBLIC_URL": "http://orcheo.example.com"})
    check_public_access(report, {"ORCHEO_MAX_STREAMS": "0"})
    check_public_access(report, {})
    check_public_access(report, {"ORCHEO_EMAIL_DOMAINS": "example.com; example.org"})
    proxied, trusted, plain, invalid, local, email = report.checks
    assert (email["status"], email["code"]) == ("fail", "SERVICE_CONFIGURATION_REQUIRED")
    assert email["detail"] == {"invalid": ["ORCHEO_EMAIL_DOMAINS"]}
    assert (proxied["status"], proxied["code"]) == ("warn", "PROXY_NOT_TRUSTED")
    assert proxied["detail"]["publicUrl"] == "https://orcheo.example.com"
    assert proxied["detail"]["limits"]["ORCHEO_MAX_BODY_BYTES"] == 1048576
    assert proxied["detail"]["limits"]["ORCHEO_MAX_CONNECTIONS"] == 200
    assert trusted["status"] == "pass" and trusted["detail"]["trustProxy"]
    assert (plain["status"], plain["code"]) == ("fail", "SERVICE_CONFIGURATION_REQUIRED")
    assert invalid["detail"] == {"invalid": ["ORCHEO_MAX_STREAMS"]}
    assert local["status"] == "pass"
    assert local["detail"]["publicUrl"] == "http://localhost:8745"


def test_the_bundled_browser_is_started_in_its_sandbox(monkeypatch):
    def check(status, *, installed=True, system="Linux", sandbox="pass"):
        monkeypatch.setattr(doctor.bundled, "installed", lambda env=None: installed)
        monkeypatch.setattr(doctor.os, "uname", lambda: SimpleNamespace(sysname=system))
        report = doctor.Report()
        report.add("sandbox", sandbox, "BUBBLEWRAP_REQUIRED" if sandbox == "fail" else None)
        started = []

        def run(command, **options):
            started.append(command)
            # Nothing of the host's environment goes with it.
            assert set(options["env"]) == {
                "LANG", "PATH", "HOME", "PLAYWRIGHT_BROWSERS_PATH"
            }
            assert options["env"]["HOME"] == "/tmp" and options["timeout"] == 60
            if status is None:
                raise subprocess.TimeoutExpired(command, 60)
            return SimpleNamespace(returncode=status)

        doctor.check_browser(report, {}, run)
        item = by_name(report.checks)["browser"]
        return item["status"], item.get("code"), started

    state, code, [command] = check(0)
    assert (state, code) == ("pass", None)
    assert command[0] == "/usr/bin/bwrap" and command[-1] == "--probe"
    assert check(3)[:2] == ("warn", "BROWSER_SANDBOX_UNAVAILABLE")
    assert check(1)[:2] == ("warn", "BROWSER_START_FAILED")
    assert check(None)[:2] == ("warn", "BROWSER_START_FAILED")
    assert check(0, installed=False) == ("warn", "BROWSER_NOT_INSTALLED", [])
    # Nothing is started where the sandbox can't be.
    assert check(0, sandbox="fail") == ("skip", None, [])
    assert check(0, system="Darwin") == ("skip", None, [])


@database
def test_doctor_needs_no_sandbox_or_profiles_for_remote_servers_only(
    tmp_path, monkeypatch
):
    from remote_server import RemoteServer
    from test_remote import TOKEN, workspace

    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
    env = {
        "ORCHEO_DSN": os.environ["ORCHEO_TEST_DSN"],
        "ORCHEO_WORKSPACE": service.workspace,
        "ORCHEO_STATE_DIR": str(service.storage.directory),
        "ORCHEO_PAYLOAD_KEY": Fernet.generate_key().decode(),
        # A host where the bundled browser isn't installed.
        "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "no-browser"),
    }
    # A Linux host, whichever this is, where a sandbox trial would be seen.
    uname = os.uname()
    monkeypatch.setattr(
        doctor.os,
        "uname",
        lambda: os.uname_result(("Linux", "host", "6.8.0", "#1", uname.machine)),
    )
    trials = []
    monkeypatch.setattr(
        doctor, "check_sandbox", lambda report, root: trials.append(root)
    )
    check_browser = doctor.check_browser
    monkeypatch.setattr(
        doctor,
        "check_browser",
        lambda report, env: check_browser(
            report, env, lambda command, **_: SimpleNamespace(returncode=0)
        ),
    )

    def diagnose(**changes):
        return by_name(doctor.diagnose({**env, **changes})[0]["checks"])

    checks = diagnose()
    assert checks["sandbox"]["status"] == checks["profiles"]["status"] == "skip"
    assert checks["browser"]["code"] == "BROWSER_NOT_INSTALLED"
    assert checks["browser"]["status"] == "warn"
    assert not trials
    # A remote connection's sign-in is still checked.
    assert checks["connection tracker"]["status"] == "pass"
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"profiles": {}}))
    checks = diagnose(ORCHEO_PROFILES=str(empty))
    assert checks["profiles"]["status"] == "pass" and not trials
    # A named file that can't be read fails, as it would fail the services.
    for path in ("", str(tmp_path / "missing.toml")):
        checks = diagnose(ORCHEO_PROFILES=path)
        assert checks["profiles"]["code"] == "INVALID_CONFIG"
        assert checks["connection tracker"]["status"] == "pass"
    assert len(trials) == 2
    # With the browser installed, this host does need the sandbox.
    monkeypatch.setattr(doctor.bundled, "installed", lambda env=None: True)
    assert diagnose()["browser"]["status"] == "pass"
    assert len(trials) == 3


@database
def test_doctor_requires_profiles_for_a_local_connection(tmp_path):
    from test_service import environment

    service, _, _ = environment(tmp_path)
    env = {
        "ORCHEO_DSN": os.environ["ORCHEO_TEST_DSN"],
        "ORCHEO_WORKSPACE": service.workspace,
        "ORCHEO_STATE_DIR": str(service.storage.directory),
        "ORCHEO_PAYLOAD_KEY": Fernet.generate_key().decode(),
    }
    checks = by_name(doctor.diagnose(env)[0]["checks"])
    assert checks["profiles"]["code"] == "SERVER_PROFILES_REQUIRED"
    assert checks["profiles"]["detail"] == {"connections": ["docs", "source"]}
    assert checks["connection source"]["status"] == "skip"
    # Without a database, whether any connection is local isn't known.
    checks = by_name(doctor.diagnose({})[0]["checks"])
    assert checks["profiles"]["status"] == "skip"
