"""Deployment checks use temporary paths and never contact a host or database."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from orcheo import cli, deploy, doctor
from orcheo.core import Diagnostic


def test_deploy_defaults_and_removed_override():
    args = cli.parser().parse_args(["deploy", "install"])
    assert args.state_dir == "/mnt/orcheo-state/workspace"
    assert args.source is None
    with pytest.raises(Diagnostic, match="INVALID_COMMAND"):
        cli.parser().parse_args(["deploy", "install", "--allow-shared-volume"])
    for action in ("upgrade", "status", "doctor"):
        assert cli.parser().parse_args(["deploy", action]).operation == action


def test_state_on_system_disk_or_database_fails_closed(tmp_path, monkeypatch):
    device = tmp_path.stat().st_dev
    root_stat = Path("/").stat()
    original = Path.stat
    root_device = device

    def stat(path, *args, **kwargs):
        if path == Path("/"):
            fields = list(root_stat)
            fields[2] = root_device
            return os.stat_result(fields)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    report = doctor.Report()
    assert not doctor.check_state_volume(report, tmp_path)
    assert report.checks[0]["code"] == "STATE_VOLUME_NOT_INDEPENDENT"
    assert report.checks[0]["status"] == "fail"
    # Simulate a state filesystem distinct from root, then the database.
    root_device = device + 1
    assert not doctor.check_state_volume(doctor.Report(), tmp_path, device)
    assert doctor.check_state_volume(
        doctor.Report(), tmp_path, device + 2, application_directory=Path("/")
    )


def test_remote_database_paths_are_never_read_locally():
    conn = SimpleNamespace(info=SimpleNamespace(host="region.pooler.supabase.com"))
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(doctor, "local_database_host", lambda _: False)
        assert doctor.data_directory_device(conn) is None
    finally:
        monkeypatch.undo()


def test_deploy_doctor_returns_failed_checks_without_sensitive_details(monkeypatch):
    monkeypatch.setattr(deploy, "require_root", lambda: None)
    monkeypatch.setattr(deploy, "service_json", lambda *a, **k: {
        "ok": False,
        "data": {"checks": [{"check": "state volume", "status": "fail", "detail": "secret"}]},
        "diagnostics": [{"code": "STATE_VOLUME_NOT_INDEPENDENT", "hint": "secret"}],
    })
    data, diagnostics, code = deploy.execute(SimpleNamespace(operation="doctor"))
    assert code == 1
    assert data == {"checks": [{"check": "state volume", "status": "fail"}]}
    assert diagnostics == [{"code": "STATE_VOLUME_NOT_INDEPENDENT"}]


def test_database_url_supports_supabase_session_and_rejects_secrets():
    url = "postgresql://postgres.project@region.pooler.supabase.com:5432/postgres"
    secured = deploy.database_url(url)
    assert "sslmode=verify-full" in secured
    assert "sslrootcert=" in secured
    for invalid in (
        "postgresql://user:secret@host/db",
        "postgresql://user@region.pooler.supabase.com:6543/db",
        "postgresql://user@host/db?password=secret",
    ):
        with pytest.raises(Diagnostic) as exc:
            deploy.database_url(invalid)
        assert "secret" not in str(exc.value.data)


def test_discovery_finds_checkout_from_subdirectory(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy/orcheo-deploy.py").touch()
    (tmp_path / "src/orcheo").mkdir(parents=True)
    (tmp_path / "src/orcheo/deploy.py").touch()
    child = tmp_path / "nested"
    child.mkdir()
    monkeypatch.chdir(child)
    assert deploy.discover_source() == tmp_path


def test_switch_preserves_directory_and_restores_it_on_failure(tmp_path, monkeypatch):
    root = tmp_path / "orcheo"
    root.mkdir()
    (root / "old").write_text("old release")
    release = tmp_path / "release"
    release.mkdir()
    monkeypatch.setattr(deploy, "ROOT", root)
    monkeypatch.setattr(deploy, "check_units", lambda _: None)
    monkeypatch.setattr(deploy, "run", lambda *a, **k: None)
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    replace = deploy.os.replace

    def fail_replace(*args):
        raise OSError("switch failed")

    monkeypatch.setattr(deploy.os, "replace", fail_replace)
    with pytest.raises(OSError):
        deploy.switch_release(release)
    assert (root / "old").read_text() == "old release"
    assert not (tmp_path / ".orcheo-next").is_symlink()
    monkeypatch.setattr(deploy.os, "replace", replace)
    deploy.switch_release(release)
    assert root.is_symlink() and root.resolve() == release
    previous, = tmp_path.glob("orcheo-before-*")
    assert (previous / "old").read_text() == "old release"


def test_upgrade_rejects_bad_state_before_pausing_or_changing_config(tmp_path, monkeypatch):
    root = tmp_path / "release"
    root.mkdir()
    config = tmp_path / "default.env"
    config.write_text("existing configuration")
    source = tmp_path / "source"
    (source / ".git").mkdir(parents=True)
    monkeypatch.setattr(deploy, "ROOT", root)
    monkeypatch.setattr(deploy, "CONFIG", config)
    monkeypatch.setattr(deploy, "require_ubuntu", lambda: None)
    monkeypatch.setattr(deploy, "read_settings", lambda: {"source": str(source)})
    monkeypatch.setattr(deploy, "deployment_user", lambda *a: SimpleNamespace(pw_name="test"))
    monkeypatch.setattr(deploy, "uv_binary", lambda: "/uv")
    monkeypatch.setattr(deploy, "PG_BIN", tmp_path)
    (tmp_path / "pg_dump").touch()
    monkeypatch.setattr(deploy, "source_revision", lambda *a: "a" * 40)
    monkeypatch.setattr(deploy, "stage", lambda *a: root)
    monkeypatch.setattr(deploy, "check_units", lambda *a: None)

    def reject(_):
        raise Diagnostic("DEPLOY_FAILED", step="independent-state-filesystem-required")

    monkeypatch.setattr(deploy, "check_state_filesystem", reject)
    monkeypatch.setattr(deploy, "workspace_ready", lambda: pytest.fail("must not pause"))
    monkeypatch.setattr(deploy, "backup", lambda *a: pytest.fail("must not back up"))
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.execute_locked(SimpleNamespace(operation="upgrade", source=None))
    assert config.read_text() == "existing configuration"


def test_settings_contain_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "SETTINGS", tmp_path / "deploy.json")
    monkeypatch.setattr(deploy, "ROOT", tmp_path / "release")
    monkeypatch.setattr(deploy, "ENTRY", tmp_path / "orcheo-deploy")
    deploy.record_installation(tmp_path / "source", SimpleNamespace(pw_name="operator"))
    assert json.loads(deploy.SETTINGS.read_text()) == {
        "source": str(tmp_path / "source"), "deployUser": "operator",
    }


def test_state_sharing_application_device_is_rejected(tmp_path, monkeypatch):
    state = tmp_path / "state"
    app = tmp_path / "application"
    state.mkdir()
    app.mkdir()
    device = state.stat().st_dev
    root_stat = Path("/").stat()
    original = Path.stat

    def stat(path, *args, **kwargs):
        if path == Path("/"):
            fields = list(root_stat)
            fields[2] = device + 1
            return os.stat_result(fields)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    report = doctor.Report()
    assert not doctor.check_state_volume(report, state, device + 2, app)
    assert report.checks[0]["code"] == "STATE_VOLUME_NOT_INDEPENDENT"
    assert "application filesystem" in report.checks[0]["hint"]


def test_local_database_addresses_and_unverified_paths(tmp_path, monkeypatch):
    import errno
    import socket

    assert doctor.local_database_host("127.0.1.1") is True
    assert doctor.local_database_host("::1") is True
    assert doctor.local_database_host("/var/run/postgresql") is True

    def addresses(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.10", 0))]

    class Probe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def bind(self, address):
            if not local[0]:
                raise OSError(errno.EADDRNOTAVAIL, "not local")

    local = [True]
    monkeypatch.setattr(socket, "getaddrinfo", addresses)
    monkeypatch.setattr(socket, "socket", lambda *args: Probe())
    assert doctor.local_database_host("server.example") is True
    local[0] = False
    assert doctor.local_database_host("server.example") is False
    local[0] = True
    conn = SimpleNamespace(
        info=SimpleNamespace(host="server.example", hostaddr="192.0.2.10"),
        execute=lambda _: SimpleNamespace(fetchone=lambda: {"data_directory": str(tmp_path)}),
    )
    assert doctor.data_directory_device(conn) == tmp_path.stat().st_dev
    conn.execute = lambda _: SimpleNamespace(fetchone=lambda: {"data_directory": "relative"})
    assert doctor.data_directory_device(conn) is False
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert doctor.data_directory_device(conn) is False


def trusted_test_parents(monkeypatch, parent):
    original = Path.stat
    ancestors = {parent, *parent.parents}
    uid = os.getuid()

    def stat(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path in ancestors:
            fields = list(result)
            fields[0] = (fields[0] & ~0o777) | 0o755
            fields[4] = uid
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", stat)


def test_release_requires_protected_tree_before_trusting_marker(tmp_path, monkeypatch):
    trusted_test_parents(monkeypatch, tmp_path)
    release = tmp_path / "orcheo-release-aaaaaaa"
    release.mkdir()
    marker = release / ".orcheo-deploy-revision"
    marker.write_text("a" * 40)
    executable = release / "python"
    executable.write_text("untrusted")
    assert deploy.protected_release(release, os.getuid())
    executable.chmod(0o666)
    assert not deploy.protected_release(release, os.getuid())
    monkeypatch.setattr(deploy, "RELEASES", tmp_path)
    monkeypatch.setattr(deploy, "protected_release", lambda _: False)

    def stop_chown(*args):
        raise Diagnostic("DEPLOY_FAILED", step="stop")

    monkeypatch.setattr(deploy.os, "chown", stop_chown)
    with pytest.raises(Diagnostic):
        deploy.stage(tmp_path, SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()), "a" * 40)
    assert marker.read_text() == "a" * 40
    assert len(list(tmp_path.glob("orcheo-release-aaaaaaa-*"))) == 1


def test_sealing_copies_inodes_and_rejects_external_links(tmp_path, monkeypatch):
    trusted_test_parents(monkeypatch, tmp_path)
    release = tmp_path / "release"
    release.mkdir()
    program = release / "python"
    program.write_text("original")
    program.chmod(0o755)
    (release / "alias").symlink_to("python")
    protected = deploy.protected_release
    monkeypatch.setattr(deploy, "protected_release", lambda path: protected(path, os.getuid()))
    with program.open("r+") as old:
        deploy.seal_release(release, os.getuid())
        old.seek(0)
        old.write("modified")
        old.flush()
        assert program.read_text() == "original"
    assert (release / "alias").read_text() == "original"

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "escape").symlink_to(tmp_path / "outside")
    (tmp_path / "outside").write_text("outside")
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.seal_release(bad, os.getuid())


def test_sealing_rejects_hardlinks(tmp_path):
    release = tmp_path / "release"
    release.mkdir()
    (release / "file").write_text("data")
    os.link(release / "file", release / "other")
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.seal_release(release, os.getuid())


def test_uv_does_not_use_root_path_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "UV", tmp_path / "shared/uv")
    monkeypatch.setattr(deploy.shutil, "which", lambda _: "/root/.local/bin/uv")
    assert deploy.uv_binary() is None
    deploy.UV.parent.mkdir()
    deploy.UV.write_text("uv")
    deploy.UV.chmod(0o755)
    assert deploy.uv_binary() == deploy.UV


def test_release_units_must_match_fetched_commit(tmp_path, monkeypatch):
    (tmp_path / "deploy").mkdir()
    for unit in deploy.UNITS:
        (tmp_path / f"deploy/orcheo-{unit}@.service").write_bytes(b"expected")
    monkeypatch.setattr(deploy, "run", lambda *a, **k: b"expected")
    user = SimpleNamespace(pw_name="deploy")
    deploy.verify_units(tmp_path, user, "a" * 40, tmp_path)
    (tmp_path / "deploy/orcheo-api@.service").write_bytes(b"changed")
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.verify_units(tmp_path, user, "a" * 40, tmp_path)


def test_backup_runs_staged_python_as_service_account(tmp_path, monkeypatch):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o700)
    original_lstat = Path.lstat

    def root_owned(path):
        result = original_lstat(path)
        if path == backup_dir:
            fields = list(result)
            fields[4] = 0
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "lstat", root_owned)
    monkeypatch.setattr(deploy, "BACKUPS", backup_dir)
    monkeypatch.setattr(deploy, "postgres_client", lambda _: tmp_path)
    calls = []

    def run(step, args, **kwargs):
        calls.append((step, [str(a) for a in args]))
        if step == "read PostgreSQL version":
            return b"17"
        if step == "database backup":
            kwargs["stdout"].write(b"synthetic dump")
        if step == "verify database backup":
            assert kwargs["stdin"].read() == b"synthetic dump"

    monkeypatch.setattr(deploy, "run", run)
    path = deploy.backup(tmp_path / "release")
    assert Path(path).read_bytes() == b"synthetic dump"
    for step, args in calls[:2]:
        assert "User=orcheo" in args
        assert str(tmp_path / "release/.venv/bin/python") in args
    assert calls[2][1][:4] == ["runuser", "-u", "orcheo", "--"]
