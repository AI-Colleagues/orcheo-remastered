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
    assert doctor.check_state_volume(doctor.Report(), tmp_path, device + 2)


def test_remote_database_paths_are_never_read_locally():
    conn = SimpleNamespace(info=SimpleNamespace(host="region.pooler.supabase.com"))
    assert doctor.data_directory_device(conn) is None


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
