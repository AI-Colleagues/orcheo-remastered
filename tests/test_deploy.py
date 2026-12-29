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
    monkeypatch.setattr(doctor, "persistent_state_filesystem", lambda _: True)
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
    monkeypatch.setattr(deploy, "install_helper", lambda: None)
    monkeypatch.setattr(deploy, "SETTINGS", tmp_path / "deploy.json")
    monkeypatch.setattr(deploy, "ROOT", tmp_path / "release")
    monkeypatch.setattr(deploy, "ENTRY", tmp_path / "orcheo-deploy")
    deploy.record_installation(tmp_path / "source", SimpleNamespace(pw_name="operator"))
    assert json.loads(deploy.SETTINGS.read_text()) == {
        "source": str(tmp_path / "source"), "deployUser": "operator",
    }


def test_state_sharing_application_device_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "persistent_state_filesystem", lambda _: True)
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
    # Even a readable host path says nothing about a local server's namespace.
    assert doctor.data_directory_device(conn) is False
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert doctor.data_directory_device(conn) is False


@pytest.mark.parametrize("host,hostaddr", [
    ("localhost", "127.0.0.1"),
    ("alias.example", "127.0.1.1"),
    ("ipv6.example", "::1"),
    ("mapped.example", "::ffff:127.0.0.1"),
    ("server.example", "192.0.2.10"),
    ("/var/run/postgresql", ""),
    ("", ""),
])
def test_local_proxy_cannot_claim_host_data_directory(host, hostaddr, tmp_path, monkeypatch):
    import socket

    class LocalProbe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def bind(self, address):
            pass

    def addresses(name, *args, **kwargs):
        try:
            import ipaddress
            ip = ipaddress.ip_address(name)
        except ValueError:
            ip = ipaddress.ip_address("192.0.2.10")
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 0, "", (str(ip), 0))]

    monkeypatch.setattr(socket, "getaddrinfo", addresses)
    monkeypatch.setattr(socket, "socket", lambda *args: LocalProbe())
    # A container can report this existing host path while using a different
    # device in its own namespace. A host stat cannot establish identity.
    conn = SimpleNamespace(
        info=SimpleNamespace(host=host, hostaddr=hostaddr),
        execute=lambda _: pytest.fail(f"must not trust server path {tmp_path}"),
    )
    device = doctor.data_directory_device(conn)
    assert device is False
    report = doctor.Report()
    assert not doctor.check_state_volume(report, tmp_path, device)
    assert report.checks[0]["code"] == "STATE_VOLUME_NOT_INDEPENDENT"


def test_remote_connected_address_does_not_read_server_path(monkeypatch):
    import errno
    import socket

    class RemoteProbe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def bind(self, address):
            raise OSError(errno.EADDRNOTAVAIL, "not local")

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.20", 0)),
    ])
    monkeypatch.setattr(socket, "socket", lambda *args: RemoteProbe())
    conn = SimpleNamespace(
        info=SimpleNamespace(host="region.pooler.supabase.com", hostaddr="192.0.2.20"),
        execute=lambda _: pytest.fail("must not inspect remote paths"),
    )
    assert doctor.data_directory_device(conn) is None


def test_mapped_loopback_is_local_without_a_successful_bind(monkeypatch):
    import socket

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::ffff:127.0.0.1", 0, 0, 0)),
    ])
    monkeypatch.setattr(socket, "socket", lambda *a: pytest.fail("must recognize loopback"))
    assert doctor.local_database_host("mapped.example") is True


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
    deploy.install_helper()
    assert entry.resolve() == helper / "run"
    assert (helper / "orcheo/deploy.py").is_file()
    assert (helper / "orcheo/fs_policy.py").is_file()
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


@pytest.mark.parametrize("filesystem,expected", [
    ("tmpfs", False), ("ramfs", False), ("overlay", False), ("ext4", True), ("xfs", True),
])
def test_state_filesystem_uses_deepest_mount(tmp_path, filesystem, expected):
    from orcheo.fs_policy import persistent_state_filesystem

    escaped = str(tmp_path).replace("\\", r"\134").replace(" ", r"\040")
    mounts = (
        "1 0 8:1 / / rw - ext4 /dev/root rw\n"
        f"2 1 8:2 / {escaped} rw - {filesystem} /dev/state rw\n"
    )
    assert persistent_state_filesystem(tmp_path, mounts) is expected
    assert not persistent_state_filesystem(tmp_path, "invalid mount info")


def test_install_retries_without_losing_keys_or_repeating_uncertain_init(tmp_path, monkeypatch):
    import pwd

    source = tmp_path / "source"
    (source / ".git").mkdir(parents=True)
    release = tmp_path / "release"
    release.mkdir()
    revision = "a" * 40
    (release / ".orcheo-deploy-revision").write_text(revision)
    state = tmp_path / "state"
    config = tmp_path / "etc/default.env"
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
    monkeypatch.setattr(deploy, "persistent_state_filesystem", lambda _: True)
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
    monkeypatch.setattr(pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=1, pw_gid=1))
    monkeypatch.setattr(deploy.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda: "postgresql://user@db.example/db")
    monkeypatch.setattr(deploy.getpass, "getpass", lambda _: "synthetic-password")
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
                           state_dir=str(state), public_url="http://localhost:8745")

    def unavailable(*a):
        raise Diagnostic("DEPLOY_FAILED", step="database-preflight")

    monkeypatch.setattr(deploy, "database_preflight", unavailable)
    with pytest.raises(Diagnostic):
        deploy.execute_locked(args)
    assert not config.exists() and not state.exists() and not journal.exists()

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
    assert json.loads(journal.read_text())["phase"] == "initializing"
    assert "synthetic-password" not in journal.read_text()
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
    monkeypatch.setattr(deploy, "service_json", lambda *a: calls.append(a[0]))
    assert deploy.execute_locked(args)["changed"]
    assert calls.count("init") == 1
    assert config.read_bytes() == original_config
    assert not journal.exists()
