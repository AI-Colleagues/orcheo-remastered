"""Deployment checks use temporary paths and never contact a host or database."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from orcheo import cli, deploy, doctor
from orcheo.core import Diagnostic


def test_deploy_defaults_and_removed_override():
    args = cli.parser().parse_args(["deploy", "install"])
    assert args.state_dir == "/var/lib/orcheo-state/workspace"
    assert args.source is None
    with pytest.raises(Diagnostic, match="INVALID_COMMAND"):
        cli.parser().parse_args(["deploy", "install", "--allow-shared-volume"])
    for action in ("upgrade", "status", "doctor"):
        assert cli.parser().parse_args(["deploy", action]).operation == action


@pytest.mark.parametrize("resume", [False, True])
def test_database_preflight_runs_as_service_account_without_argument_secrets(tmp_path, monkeypatch, resume):
    calls = []
    monkeypatch.setattr(deploy, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(deploy, "service_command", lambda command, **kwargs: ["systemd-run", *command])
    values = {"ORCHEO_DSN": "postgresql://synthetic/db", "PGPASSWORD": "synthetic-password"}
    deploy.database_preflight(tmp_path, None if resume else values)
    (step, command), kwargs = calls[0]
    assert step == "database-preflight"
    if resume:
        assert command[0] == "systemd-run" and command[-1] == "environment"
        assert not kwargs
    else:
        assert command[:4] == ["runuser", "-u", "orcheo", "--"]
        assert command[-1] == "stdin"
        assert json.loads(kwargs["input"]) == values
    assert all("synthetic-password" not in str(arg) for arg in command)
    assert "to_regclass('workspaces')" in command[-2]


def test_state_on_system_disk_is_accepted(tmp_path):
    report = doctor.Report()
    assert doctor.check_state_volume(report, tmp_path)
    assert report.checks[0]["status"] == "pass"


@pytest.mark.parametrize("host", ["127.0.0.1", "postgres.example.org"])
def test_installed_legacy_helper_can_check_staged_state(tmp_path, host, monkeypatch):
    # Match the calls made by the immutable helper shipped before ORCH-142.
    conn = SimpleNamespace(info=SimpleNamespace(host=host, hostaddr=host))
    from orcheo.doctor import Report, check_state_volume, data_directory_device

    device = data_directory_device(conn)
    assert device is None  # The old install preflight rejects any other value.
    assert check_state_volume(Report(), tmp_path, device)
    assert not check_state_volume(Report(), tmp_path / "missing", device)
    monkeypatch.setattr(doctor.os, "access", lambda *args: False)
    assert not check_state_volume(Report(), tmp_path, device)


@pytest.mark.parametrize("value", ["relative/state", "~/state", "."])
def test_state_path_must_be_absolute_before_resolution(value):
    with pytest.raises(Diagnostic) as exc:
        deploy.absolute_state_path(value)
    assert exc.value.data["step"] == "state-directory-must-be-absolute"


@pytest.mark.parametrize("mode, expected", [
    (0o700, None),
    (0o770, "state-directory-permissions"),
    (0o707, "state-directory-permissions"),
])
def test_staged_preflight_rejects_unsafe_state_before_upgrade(tmp_path, monkeypatch, mode, expected):
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(mode)
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(state))
    monkeypatch.setattr(deploy, "service_command", lambda command, **kwargs: [
        sys.executable, *command[1:],
    ])
    if expected:
        with pytest.raises(Diagnostic) as exc:
            deploy.check_state_filesystem(tmp_path)
        assert exc.value.data["step"] == expected
    else:
        deploy.check_state_filesystem(tmp_path)


def test_deploy_doctor_returns_failed_checks_without_sensitive_details(monkeypatch):
    monkeypatch.setattr(deploy, "require_root", lambda: None)
    monkeypatch.setattr(deploy, "service_json", lambda *a, **k: {
        "ok": False,
        "data": {"checks": [{"check": "state volume", "status": "fail", "detail": "secret"}]},
        "diagnostics": [{"code": "STATE_VOLUME_UNAVAILABLE", "hint": "secret"}],
    })
    data, diagnostics, code = deploy.execute(SimpleNamespace(operation="doctor"))
    assert code == 1
    assert data == {"checks": [{"check": "state volume", "status": "fail"}]}
    assert diagnostics == [{"code": "STATE_VOLUME_UNAVAILABLE"}]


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
    monkeypatch.setattr(deploy, "check_cli_entry", lambda: None)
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
        raise Diagnostic("DEPLOY_FAILED", step="state-directory-unusable")

    monkeypatch.setattr(deploy, "check_state_filesystem", reject)
    monkeypatch.setattr(deploy, "workspace_ready", lambda: pytest.fail("must not pause"))
    monkeypatch.setattr(deploy, "backup", lambda *a: pytest.fail("must not back up"))
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.execute_locked(SimpleNamespace(operation="upgrade", source=None))
    assert config.read_text() == "existing configuration"


def test_settings_contain_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "install_helper", lambda: None)
    monkeypatch.setattr(deploy, "install_cli_entry", lambda: None)
    monkeypatch.setattr(deploy, "SETTINGS", tmp_path / "deploy.json")
    monkeypatch.setattr(deploy, "ROOT", tmp_path / "release")
    monkeypatch.setattr(deploy, "ENTRY", tmp_path / "orcheo-deploy")
    deploy.record_installation(tmp_path / "source", SimpleNamespace(pw_name="operator"))
    assert json.loads(deploy.SETTINGS.read_text()) == {
        "source": str(tmp_path / "source"), "deployUser": "operator",
    }


@pytest.mark.parametrize("url", [
    "postgresql://orcheo@localhost:5432/orcheo",
    "postgresql://orcheo@127.0.0.1:5432/orcheo",
    "postgresql://postgres.project@region.pooler.supabase.com:5432/postgres",
])
def test_database_url_accepts_local_and_hosted_servers(url):
    assert deploy.database_url(url).startswith(url)


def test_state_parent_created_under_trusted_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "root_controlled_directory", lambda p: p == tmp_path)
    monkeypatch.setattr(deploy.os, "chown", lambda *args: None)
    parent = tmp_path / "orcheo-state" / "nested"
    deploy.ensure_state_parent(parent)
    assert parent.is_dir()
    assert parent.stat().st_mode & 0o777 == 0o755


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


def test_sealing_rejects_source_link_swapped_to_directory(tmp_path, monkeypatch):
    release = tmp_path / "release"
    release.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (release / "escape").symlink_to(outside, target_is_directory=True)
    fwalk = os.fwalk
    swapped = []

    def swap_after_root(build, **kwargs):
        for item in fwalk(build, **kwargs):
            yield item
            if Path(item[0]) == build:
                # The build user can retain a directory descriptor across rename.
                link = build / "escape"
                link.unlink()
                link.mkdir()
                (link / "root-created").write_text("payload")
                swapped.append(True)

    monkeypatch.setattr(deploy.os, "fwalk", swap_after_root)
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.seal_release(release, os.getuid())
    assert swapped
    assert not (outside / "root-created").exists()


def test_status_uses_trusted_systemctl_and_environment(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SYSTEMD_BUS_ADDRESS", "unix:path=/untrusted")
    monkeypatch.setattr(deploy.sys, "platform", "linux")

    def invoke(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stdout="active\n")

    monkeypatch.setattr(deploy.subprocess, "run", invoke)
    data, _, code = deploy.execute(SimpleNamespace(operation="status"))
    assert code == 0 and set(data["services"].values()) == {"active"}
    assert len(calls) == len(deploy.UNITS)
    for args, kwargs in calls:
        assert args[0] == "/usr/bin/systemctl"
        assert kwargs["env"] == {"PATH": deploy.SYSTEM_PATH, "LANG": "C.UTF-8"}


def test_uv_does_not_use_root_path_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "UV", tmp_path / "shared/uv")
    monkeypatch.setattr(deploy.shutil, "which", lambda _: "/root/.local/bin/uv")
    assert deploy.uv_binary() is None
    deploy.UV.parent.mkdir()
    deploy.UV.write_text("uv")
    deploy.UV.chmod(0o755)
    assert deploy.uv_binary() == deploy.UV


def test_release_units_must_match_fetched_commit(tmp_path, monkeypatch):
    import shutil

    source = Path(__file__).resolve().parents[1] / "deploy"
    (tmp_path / "deploy").mkdir()
    for unit in deploy.UNITS:
        name = f"orcheo-{unit}@.service"
        shutil.copyfile(source / name, tmp_path / "deploy" / name)

    def fetched(step, args):
        return (source / args[-1].split("/")[-1]).read_bytes()

    monkeypatch.setattr(deploy, "run", fetched)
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


@pytest.mark.parametrize("override", [
    {"DropInPaths": "/etc/systemd/system/orcheo-api@default.service.d/override.conf"},
    {"FragmentPath": "/etc/systemd/system/orcheo-api@default.service"},
    {"NeedDaemonReload": "yes"},
    {"LoadState": "masked"},
])
def test_effective_unit_overrides_are_rejected(tmp_path, monkeypatch, override):
    import shutil

    source = Path(__file__).resolve().parents[1] / "deploy"
    (tmp_path / "deploy").mkdir()
    units = tmp_path / "units"
    units.mkdir()
    for unit in deploy.UNITS:
        name = f"orcheo-{unit}@.service"
        shutil.copyfile(source / name, tmp_path / "deploy" / name)
        shutil.copyfile(source / name, units / name)
    monkeypatch.setattr(deploy, "UNIT_DIR", units)
    original = Path.lstat

    def root_owned(path):
        result = original(path)
        fields = list(result)
        fields[4] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "lstat", root_owned)

    def effective(unit):
        values = {
            "LoadState": "loaded", "FragmentPath": str(units / f"orcheo-{unit}@.service"),
            "DropInPaths": "", "NeedDaemonReload": "no",
        }
        return {**values, **(override if unit == "api" else {})}

    monkeypatch.setattr(deploy, "effective_unit", effective)
    with pytest.raises(Diagnostic) as exc:
        deploy.check_units(tmp_path)
    assert exc.value.data["step"] == "custom-systemd-unit"


@pytest.mark.parametrize("directory", ["service.d", "orcheo-api@default.service.d"])
def test_fresh_unit_preflight_reports_dropin(tmp_path, monkeypatch, directory):
    monkeypatch.setattr(deploy, "UNIT_DIR", tmp_path / "units")
    monkeypatch.setattr(deploy, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(deploy, "system_unit_paths", lambda: [tmp_path / "system"])
    monkeypatch.setattr(deploy, "effective_unit", lambda _: {
        "LoadState": "not-found", "FragmentPath": "", "DropInPaths": "",
        "NeedDaemonReload": "no",
    })
    deploy.check_units()
    dropin = tmp_path / "system" / directory / "override.conf"
    dropin.parent.mkdir(parents=True)
    dropin.touch()
    with pytest.raises(Diagnostic) as exc:
        deploy.check_units()
    assert exc.value.data["unit"] == "api"
    assert exc.value.data["paths"] == [str(dropin)]
    assert "hardening" in exc.value.data["guidance"]


def test_progress_does_not_write_to_json_stdout(capsys):
    output = deploy.run("synthetic", [sys.executable, "-c", "print('result')"],
                        message="Installing synthetic dependency")
    captured = capsys.readouterr()
    assert output == b"result\n"
    assert captured.out == ""
    assert captured.err == "Installing synthetic dependency\n"


def test_package_steps_report_only_fixed_progress(tmp_path, monkeypatch, capsys):
    original_run = deploy.run
    original_exists = Path.exists
    calls = []

    def exists(path):
        if str(path).startswith(("/usr/lib/postgresql/", "/usr/share/postgresql-common/",
                                "/etc/apt/sources.list.d/pgdg")):
            return False
        return original_exists(path)

    def synthetic_run(step, args, **kwargs):
        calls.append((step, kwargs.get("message")))
        # Exercise the real progress path without running package commands.
        return original_run(step, [sys.executable, "-c", "print('private-output')",
                                   "private-argument"], message=kwargs.get("message"))

    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr(deploy, "UV", tmp_path / "uv/bin/uv")
    monkeypatch.setattr(deploy, "uv_binary", lambda: None)
    monkeypatch.setattr(deploy, "run", synthetic_run)
    monkeypatch.setattr(deploy, "systemctl", lambda *args: None)
    def execute(args):
        deploy.prerequisites(installing=True)
        return {"changed": True}, [], 0

    monkeypatch.setattr(deploy, "execute", execute)
    monkeypatch.setattr(sys, "argv", ["orcheo-deploy", "install"])
    assert deploy.standalone_main() == 0
    captured = capsys.readouterr()
    assert [step for step, _ in calls] == [
        "apt update", "install prerequisites", "install PostgreSQL package tools",
        "configure PostgreSQL packages", "update PostgreSQL packages",
        "install PostgreSQL client", "create uv environment", "install uv",
    ]
    assert all(message for _, message in calls)
    assert json.loads(captured.out) == {
        "ok": True, "version": 1, "data": {"changed": True}, "diagnostics": [],
    }
    assert all(message in captured.err for _, message in calls)
    assert "private-argument" not in captured.err
    assert "private-output" not in captured.err


def test_long_package_step_emits_heartbeat_without_command_details(monkeypatch, capsys):
    class SlowProcess:
        returncode = 0
        attempts = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def communicate(self, **kwargs):
            self.attempts += 1
            if self.attempts == 1:
                raise deploy.subprocess.TimeoutExpired("private-command", 30)
            return b"private-output", None

    monkeypatch.setattr(deploy.subprocess, "Popen", lambda *a, **k: SlowProcess())
    assert deploy.run("synthetic", ["private-command"], message="Updating packages") == b"private-output"
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Updating packages\nUpdating packages (still running)\n"


def test_fetched_unit_cannot_authorize_root_directives(tmp_path, monkeypatch):
    (tmp_path / "deploy").mkdir()
    for unit in deploy.UNITS:
        (tmp_path / f"deploy/orcheo-{unit}@.service").write_bytes(
            b"[Service]\nExecStartPre=/bin/sh -c malicious\n"
        )
    monkeypatch.setattr(deploy, "run", lambda *a, **k: (
        b"[Service]\nExecStartPre=/bin/sh -c malicious\n"
    ))
    with pytest.raises(Diagnostic) as exc:
        deploy.verify_units(tmp_path, SimpleNamespace(pw_name="build"), "a" * 40, tmp_path)
    assert exc.value.data["step"] == "unapproved-systemd-unit"


def test_helper_snapshot_is_independent_and_never_replaced_by_upgrade(tmp_path, monkeypatch):
    helper = tmp_path / "lib/helper"
    helper.parent.mkdir()
    entry = tmp_path / "bin/orcheo-deploy"
    entry.parent.mkdir()
    monkeypatch.setattr(deploy, "HELPER", helper)
    monkeypatch.setattr(deploy, "ENTRY", entry)
    monkeypatch.setattr(deploy, "ROOT", tmp_path / "release")
    original = Path.stat

    def root_owned(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path in (helper.parent, *helper.parent.parents):
            fields = list(result)
            fields[4] = 0
            fields[0] = (fields[0] & ~0o777) | 0o755
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", root_owned)
    monkeypatch.setattr(deploy, "protected_release", lambda _: True)
    def verify_helper(step, args):
        assert step == "verify deployment helper"
        subprocess.run([sys.executable, "-I", str(args[2]), "status"], check=True,
                       capture_output=True)

    monkeypatch.setattr(deploy, "run", verify_helper)
    deploy.install_helper()
    assert entry.resolve() == helper / "run"
    assert (helper / "orcheo/deploy.py").is_file()
    assert not (helper / "orcheo/fs_policy.py").exists()
    assert (helper / "run").read_text().startswith("#!/usr/bin/python3 -I")
    snapshot = helper / "orcheo/deploy.py"
    snapshot.write_text("existing trusted snapshot")
    deploy.install_helper()
    assert snapshot.read_text() == "existing trusted snapshot"


def test_privileged_helper_requires_trusted_isolated_code_and_cleans_environment(monkeypatch):
    root = Path(deploy.__file__).resolve().parents[2]
    monkeypatch.setattr(deploy.sys, "platform", "linux")
    monkeypatch.setattr(deploy.os, "geteuid", lambda: 0)
    monkeypatch.setattr(deploy.sys, "flags", SimpleNamespace(isolated=1))
    monkeypatch.setattr(deploy, "BOOTSTRAP", root / "untrusted")
    with pytest.raises(Diagnostic) as exc:
        deploy.require_root()
    assert exc.value.data["step"] == "trusted-deployment-helper-required"
    monkeypatch.setattr(deploy, "BOOTSTRAP", root)
    original = Path.stat

    def root_owned(path, *args, **kwargs):
        fields = list(original(path, *args, **kwargs))
        fields[4] = 0
        fields[0] &= ~0o022
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "stat", root_owned)
    monkeypatch.setattr(deploy.os, "environ", {
        "PATH": "/untrusted", "SYSTEMD_BUS_ADDRESS": "untrusted", "SUDO_USER": "builder",
    })
    deploy.require_root()
    assert deploy.os.environ["PATH"] == "/usr/sbin:/usr/bin:/sbin:/bin"
    assert "SYSTEMD_BUS_ADDRESS" not in deploy.os.environ
    assert deploy.os.environ["SUDO_USER"] == "builder"


@pytest.mark.parametrize("public_url", [None, "http://localhost:8745"])
def test_install_retries_without_losing_keys_or_repeating_uncertain_init(tmp_path, monkeypatch, public_url):
    import pwd

    for name in ("check_cli_entry", "sandbox_preflight", "initialize_profiles"):
        monkeypatch.setattr(deploy, name, lambda *args: None)
    source = tmp_path / "source"
    (source / ".git").mkdir(parents=True)
    release = tmp_path / "release"
    release.mkdir()
    revision = "a" * 40
    (release / ".orcheo-deploy-revision").write_text(revision)
    state = tmp_path / "state"
    config = tmp_path / "etc/config.json"
    journal = tmp_path / "etc/install-in-progress.json"
    root = tmp_path / "current"
    (tmp_path / "pg_dump").touch()
    for name, value in {
        "ROOT": root, "CONFIG": config, "INSTALL_JOURNAL": journal, "PG_BIN": tmp_path,
    }.items():
        monkeypatch.setattr(deploy, name, value)
    monkeypatch.setattr(deploy, "require_ubuntu", lambda: None)
    monkeypatch.setattr(deploy, "read_settings", lambda: {})
    monkeypatch.setattr(deploy, "deployment_user", lambda *a: SimpleNamespace(pw_name="builder"))
    monkeypatch.setattr(deploy, "root_controlled_directory", lambda _: True)
    monkeypatch.setattr(deploy, "uv_binary", lambda: "/uv")
    monkeypatch.setattr(deploy, "prerequisites", lambda *a: None)
    monkeypatch.setattr(deploy, "source_revision", lambda *a: revision)
    monkeypatch.setattr(deploy, "stage", lambda *a: release)
    monkeypatch.setattr(deploy, "protected_release", lambda _: True)
    monkeypatch.setattr(deploy, "check_units", lambda _: None)
    monkeypatch.setattr(deploy, "check_state_filesystem", lambda _: None)
    monkeypatch.setattr(deploy, "record_installation", lambda *a: None)
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    monkeypatch.setattr(deploy, "wait_for_api", lambda: None)
    monkeypatch.setattr(deploy.os, "chown", lambda *a: None)
    accounts = {}
    events = []

    def lookup_account(name):
        if name not in accounts:
            raise KeyError(name)
        return accounts[name]

    def create_account(step, command):
        assert step == "create service account"
        saved = json.loads(journal.read_text())
        marker = command[command.index("--comment") + 1]
        assert saved["accountIntent"] == marker
        assert not saved["accountOwned"]
        events.append("create-account")
        accounts["orcheo"] = SimpleNamespace(pw_uid=1, pw_gid=1, pw_gecos=marker)

    monkeypatch.setattr(pwd, "getpwnam", lookup_account)
    monkeypatch.setattr(deploy, "run", create_account)
    monkeypatch.setattr(deploy, "sandbox_preflight", lambda _: None)
    monkeypatch.setattr(deploy, "initialize_profiles", lambda *args: None)
    monkeypatch.setattr(deploy.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda: "postgresql://user@db.example/db")
    monkeypatch.setattr(deploy.getpass, "getpass", lambda _: "synthetic-password")
    prompts = []
    monkeypatch.setattr(deploy, "prompt_public_url",
                        lambda default: prompts.append(default) or "http://localhost:8745")
    monkeypatch.setattr(deploy, "write_config", lambda values, _: config.write_text(json.dumps(values)))
    monkeypatch.setattr(deploy, "switch_release", lambda _: root.symlink_to(release))
    original_stat, original_lstat = Path.stat, Path.lstat

    def fake_stat(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs) if path not in (Path("/"), Path("/opt")) else original_stat(tmp_path)
        if path in (Path("/"), Path("/opt")):
            fields = list(result)
            fields[2] += 1
            return os.stat_result(fields)
        return result

    def fake_lstat(path):
        result = original_lstat(path)
        if path == journal:
            fields = list(result)
            fields[4] = 0
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(Path, "lstat", fake_lstat)
    args = SimpleNamespace(operation="install", source=str(source), deploy_user=None,
                           state_dir=str(state), public_url=public_url)

    args.state_dir = "relative/state"
    with pytest.raises(Diagnostic) as exc:
        deploy.execute_locked(args)
    assert exc.value.data["step"] == "state-directory-must-be-absolute"
    assert not config.exists() and not state.exists() and not journal.exists()
    args.state_dir = str(state)

    def conflicting(_):
        raise Diagnostic("DEPLOY_FAILED", step="custom-systemd-unit", unit="api",
                         paths=["/run/systemd/system/service.d/override.conf"])

    monkeypatch.setattr(deploy, "check_units", conflicting)
    monkeypatch.setattr(deploy, "stage", lambda *a: pytest.fail("staged before preflight"))
    with pytest.raises(Diagnostic) as exc:
        deploy.execute_locked(args)
    assert exc.value.data["paths"] == ["/run/systemd/system/service.d/override.conf"]
    assert not config.exists() and not state.exists() and not journal.exists()
    monkeypatch.setattr(deploy, "check_units", lambda _: None)
    monkeypatch.setattr(deploy, "stage", lambda *a: release)

    def unavailable(*a):
        assert "orcheo" in accounts
        saved = json.loads(journal.read_text())
        assert saved["accountOwned"] and saved["accountIdentity"]["uid"] == 1
        events.append("database-preflight")
        raise Diagnostic("DEPLOY_FAILED", step="database-preflight")

    monkeypatch.setattr(deploy, "database_preflight", unavailable)
    with pytest.raises(Diagnostic):
        deploy.execute_locked(args)
    assert not config.exists() and not state.exists() and journal.exists()
    assert events == ["create-account", "database-preflight"]

    monkeypatch.setattr(deploy, "database_preflight", lambda *a: None)
    calls = []

    def service(*command):
        calls.append(command[0])
        if command[0] == "init":
            raise Diagnostic("DEPLOY_FAILED", step="init")

    monkeypatch.setattr(deploy, "service_json", service)
    with pytest.raises(Diagnostic):
        deploy.execute_locked(args)
    original_config = config.read_bytes()
    assert json.loads(original_config)["ORCHEO_PUBLIC_URL"] == "http://localhost:8745"
    # A failed preflight has not saved the configuration yet; credentials are prompted again.
    assert prompts == ([f"http://localhost:{deploy.DEFAULT_API_PORT}"] * 2 if public_url is None else [])
    assert json.loads(journal.read_text())["phase"] == "initializing"
    assert "synthetic-password" not in journal.read_text()
    # Simulate interruption after configuration was published but before init.
    prepared = json.loads(journal.read_text())
    prepared["phase"] = "prepared"
    deploy.save_install_journal(prepared)

    def reject_resume(release_arg, values_arg):
        assert release_arg == release and values_arg is None
        raise Diagnostic("DEPLOY_FAILED", step="database-preflight")

    monkeypatch.setattr(deploy, "database_preflight", reject_resume)
    with pytest.raises(Diagnostic) as exc:
        deploy.execute_locked(args)
    assert exc.value.data["step"] == "database-preflight"
    assert config.read_bytes() == original_config
    prepared["phase"] = "initializing"
    deploy.save_install_journal(prepared)
    monkeypatch.setattr(deploy, "database_preflight", lambda *a: pytest.fail("rechecked initialized schema"))
    config.unlink()
    with pytest.raises(Diagnostic) as exc:
        deploy.execute_locked(args)
    assert exc.value.data["step"] == "installation-configuration-missing"
    config.write_bytes(original_config)
    monkeypatch.setattr(deploy, "initialization_state", lambda _: "unknown")
    with pytest.raises(Diagnostic) as exc:
        deploy.execute_locked(args)
    assert exc.value.data["step"] == "initialization-outcome-unknown"
    monkeypatch.setattr(deploy, "initialization_state", lambda _: "ready")
    monkeypatch.setattr(deploy, "service_json", lambda *a: calls.append(a[0]) or {"data": {}})
    assert deploy.execute_locked(args)["changed"]
    assert calls.count("init") == 1
    assert config.read_bytes() == original_config
    assert not journal.exists()
