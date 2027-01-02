from types import SimpleNamespace

import pytest

from orcheo import deploy
from orcheo.core import Diagnostic


def setup_removal(tmp_path, monkeypatch):
    inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "UNIT_DIR", tmp_path)
    resource = tmp_path / "owned"
    resource.mkdir()
    (resource / "data").write_text("synthetic")
    info = resource.stat()
    unit = tmp_path / "orcheo-api@.service"
    unit.write_text("synthetic unit")
    unit_info = unit.stat()
    plan = {"resources": [{"path": str(resource), "kind": "release",
                            "device": info.st_dev, "inode": info.st_ino},
                           {"path": str(unit), "kind": "unit", "device": unit_info.st_dev,
                            "inode": unit_info.st_ino, "ctimeNs": unit_info.st_ctime_ns}],
            "removeAccount": None, "stateUnrecorded": False, "preserved": ["database"]}
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    monkeypatch.setattr(deploy, "uninstall_plan", lambda args: plan)
    monkeypatch.setattr(deploy, "uninstall_mounts", lambda: set())
    monkeypatch.setattr(deploy, "uninstall_unit_state", lambda unit: {
        "ActiveState": "inactive", "UnitFileState": "disabled" if unit == "api" else "",
        "LoadState": "loaded" if unit == "api" else "not-found",
    })
    calls = []
    monkeypatch.setattr(deploy, "systemctl", lambda *args: calls.append(args))
    return resource, calls


def confirm_removal():
    preview = deploy.uninstall(SimpleNamespace(confirm=None))
    return deploy.uninstall(SimpleNamespace(confirm=preview["digest"]))


def test_preview_and_confirm_stop_before_removal(tmp_path, monkeypatch):
    resource, calls = setup_removal(tmp_path, monkeypatch)
    preview = deploy.uninstall(SimpleNamespace(confirm=False))
    assert preview["confirmationRequired"] and resource.exists() and not calls
    result = confirm_removal()
    assert result["removed"] and not resource.exists()
    assert [call[0] for call in calls] == ["stop", "disable", "daemon-reload"]
    assert not deploy.UNINSTALL_JOURNAL.exists()


def test_interrupted_removal_rejects_replaced_resource(tmp_path, monkeypatch):
    resource, calls = setup_removal(tmp_path, monkeypatch)
    def fail_disable(*args):
        if args[0] == "disable":
            raise RuntimeError("interrupted")
    monkeypatch.setattr(deploy, "systemctl", fail_disable)
    with pytest.raises(RuntimeError):
        confirm_removal()
    assert resource.exists() and deploy.UNINSTALL_JOURNAL.exists()
    resource.rename(tmp_path / "original")
    resource.mkdir()
    monkeypatch.setattr(deploy, "systemctl", lambda *args: calls.append(args))
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        confirm_removal()
    assert resource.exists() and deploy.UNINSTALL_JOURNAL.exists()


def interrupt_after_stopping(monkeypatch):
    save = deploy.save_journal
    def interrupt(path, journal):
        save(path, journal)
        if journal["phase"] == "removing":
            raise RuntimeError("interrupted")
    monkeypatch.setattr(deploy, "save_journal", interrupt)
    return save


def test_resume_stops_and_disables_restarted_services(tmp_path, monkeypatch):
    resource, calls = setup_removal(tmp_path, monkeypatch)
    save = interrupt_after_stopping(monkeypatch)
    with pytest.raises(RuntimeError):
        confirm_removal()
    assert resource.exists()
    monkeypatch.setattr(deploy, "save_journal", save)
    calls.clear()
    confirm_removal()
    assert [call[0] for call in calls] == ["stop", "disable", "daemon-reload"]
    assert not resource.exists()


def test_resume_refuses_active_or_enabled_service(tmp_path, monkeypatch):
    resource, _ = setup_removal(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "uninstall_unit_state", lambda unit: {
        "ActiveState": "active", "UnitFileState": "enabled", "LoadState": "loaded",
    })
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        confirm_removal()
    assert resource.exists() and deploy.UNINSTALL_JOURNAL.exists()


def test_resume_checks_unit_before_stopping_it(tmp_path, monkeypatch):
    resource, calls = setup_removal(tmp_path, monkeypatch)
    save = interrupt_after_stopping(monkeypatch)
    with pytest.raises(RuntimeError):
        confirm_removal()
    (tmp_path / "orcheo-api@.service").write_text("changed stop command")
    monkeypatch.setattr(deploy, "save_journal", save)
    calls.clear()
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        confirm_removal()
    assert resource.exists() and not calls


@pytest.mark.parametrize("phase", ["confirmation", "stopping", "removing", "finalizing"])
@pytest.mark.parametrize("change", ["template", "active", "enabled"])
def test_uninstall_rejects_uninventoried_units(tmp_path, monkeypatch, phase, change):
    resource, calls = setup_removal(tmp_path, monkeypatch)
    args = SimpleNamespace(confirm=None)
    args.confirm = deploy.uninstall(args)["digest"]
    if phase != "confirmation":
        save = deploy.save_journal
        def interrupt(path, journal):
            save(path, journal)
            if journal["phase"] == phase:
                raise RuntimeError("interrupted")
        monkeypatch.setattr(deploy, "save_journal", interrupt)
        with pytest.raises(RuntimeError):
            deploy.uninstall(args)
        monkeypatch.setattr(deploy, "save_journal", save)
    calls.clear()
    if change == "template":
        (tmp_path / "orcheo-worker@.service").write_text("new unit")
    else:
        state = deploy.uninstall_unit_state
        monkeypatch.setattr(deploy, "uninstall_unit_state", lambda unit: {
            "ActiveState": "active" if change == "active" else "inactive",
            "UnitFileState": "enabled" if change == "enabled" else "", "LoadState": "loaded",
        } if unit == "worker" else state(unit))
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall(args)
    assert exc.value.data["step"] in ("uninstall-resource-changed", "custom-systemd-unit")
    assert resource.exists() and not calls


@pytest.mark.parametrize("action", ["list-units", "list-unit-files"])
def test_uninstall_rejects_nondefault_instances_without_environment(monkeypatch, action):
    def listing(step, command):
        return (b"orcheo-beat@other.service enabled\n" if action in command else
                b"orcheo-beat@default.service loaded\n orcheo-beat@.service disabled\n")
    monkeypatch.setattr(deploy, "run", listing)
    with pytest.raises(Diagnostic) as exc:
        deploy.check_uninstall_instances()
    assert exc.value.data["step"] == "additional-systemd-instances-require-manual-uninstall"


@pytest.mark.parametrize("phase", ["new", "stopping", "removing"])
@pytest.mark.parametrize("override", [
    {"DropInPaths": "/etc/systemd/system/orcheo-api@default.service.d/override.conf"},
    {"FragmentPath": "/etc/systemd/system/orcheo-api@default.service"},
    {"NeedDaemonReload": "yes"},
])
def test_stop_rechecks_effective_policy(tmp_path, monkeypatch, phase, override):
    from pathlib import Path

    check_units = deploy.check_units
    resource, calls = setup_removal(tmp_path, monkeypatch)
    unit = tmp_path / "orcheo-api@.service"
    unit.write_bytes((Path(__file__).resolve().parents[1] / "deploy" / unit.name).read_bytes())
    plan = deploy.uninstall_plan(None)
    plan["resources"][1]["ctimeNs"] = unit.stat().st_ctime_ns
    monkeypatch.setattr(deploy, "UNIT_DIR", tmp_path)
    monkeypatch.setattr(deploy, "check_units", check_units)
    effective = {"LoadState": "loaded", "FragmentPath": str(unit),
                 "DropInPaths": "", "NeedDaemonReload": "no"}
    monkeypatch.setattr(deploy, "effective_unit", lambda name: effective if name == "api" else {
        "LoadState": "not-found", "FragmentPath": "", "DropInPaths": "", "NeedDaemonReload": "no",
    })
    if phase == "stopping":
        save = deploy.save_journal
        def interrupt(path, journal):
            save(path, journal)
            raise RuntimeError("interrupted")
        monkeypatch.setattr(deploy, "save_journal", interrupt)
        with pytest.raises(RuntimeError):
            confirm_removal()
        monkeypatch.setattr(deploy, "save_journal", save)
    elif phase == "removing":
        save = interrupt_after_stopping(monkeypatch)
        with pytest.raises(RuntimeError):
            confirm_removal()
        monkeypatch.setattr(deploy, "save_journal", save)
    calls.clear()
    effective.update(override)
    with pytest.raises(Diagnostic) as exc:
        confirm_removal()
    assert exc.value.data["step"] == "custom-systemd-unit"
    assert resource.exists() and not calls


def test_stop_handles_partially_removed_templates(tmp_path, monkeypatch):
    from pathlib import Path

    check_units = deploy.check_units
    _, calls = setup_removal(tmp_path, monkeypatch)
    unit = tmp_path / "orcheo-api@.service"
    unit.write_bytes((Path(__file__).resolve().parents[1] / "deploy" / unit.name).read_bytes())
    monkeypatch.setattr(deploy, "UNIT_DIR", tmp_path)
    monkeypatch.setattr(deploy, "check_units", check_units)
    monkeypatch.setattr(deploy, "effective_unit", lambda name: {
        "LoadState": "not-found", "FragmentPath": "", "DropInPaths": "", "NeedDaemonReload": "no",
    } if name != "api" else {
        "LoadState": "loaded", "FragmentPath": str(unit), "DropInPaths": "",
        "NeedDaemonReload": "no",
    })
    plan = deploy.uninstall_plan(None)
    plan["resources"][1]["ctimeNs"] = unit.stat().st_ctime_ns
    plan["resources"].append({"kind": "unit", "path": str(tmp_path / "orcheo-worker@.service")})
    deploy.stop_uninstall_units(plan)
    assert calls == [("stop", "orcheo-api@default"), ("disable", "orcheo-api@default")]
    calls.clear()
    monkeypatch.setattr(deploy, "uninstall_unit_state", lambda _: {
        "ActiveState": "active", "UnitFileState": "disabled", "LoadState": "loaded",
    })
    with pytest.raises(Diagnostic) as exc:
        deploy.stop_uninstall_units(plan)
    assert exc.value.data["step"] == "custom-systemd-unit" and not calls


def inventory_host(tmp_path, monkeypatch):
    """Use real paths and ownership identities in a synthetic host layout."""
    import os
    import pwd
    from pathlib import Path

    for name in ("RELEASES", "ROOT", "CONFIG", "PROFILES", "SETTINGS", "ENTRY",
                 "CLI_ENTRY", "CLI_TARGET", "HELPER", "UNIT_DIR", "INSTALL_JOURNAL",
                 "UPGRADE_JOURNAL", "MANAGED_SERVERS", "BACKUPS"):
        monkeypatch.setattr(deploy, name, tmp_path / name.lower())
    monkeypatch.setattr(deploy, "read_settings", lambda: settings)
    monkeypatch.setattr(deploy, "install_journal", lambda: None)
    monkeypatch.setattr(deploy, "check_units", lambda *args, **kwargs: None)
    monkeypatch.setattr(deploy, "check_uninstall_instances", lambda: None)
    monkeypatch.setattr(deploy, "system_unit_paths", lambda: [])
    monkeypatch.setattr(deploy, "effective_unit", lambda unit: {
        "LoadState": "not-found", "FragmentPath": "", "DropInPaths": "", "NeedDaemonReload": "no",
    })
    monkeypatch.setattr(deploy, "uninstall_unit_state", lambda unit: {
        "ActiveState": "inactive", "UnitFileState": "", "LoadState": "not-found",
    })
    monkeypatch.setattr(deploy, "uninstall_mounts", lambda: set())
    monkeypatch.setattr(deploy, "root_controlled_directory", lambda path: True)
    monkeypatch.setattr(deploy, "require_single_workspace", lambda *args, **kwargs: None)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=0))
    original = Path.lstat
    def root_lstat(path):
        info = original(path)
        from types import SimpleNamespace
        return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_gid=os.getgid(),
                               st_dev=info.st_dev, st_ino=info.st_ino,
                               st_ctime_ns=info.st_ctime_ns)
    monkeypatch.setattr(Path, "lstat", root_lstat)
    settings = {}
    return settings


def test_resume_preserves_in_place_configuration_changes(tmp_path, monkeypatch):
    inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "require_install_uninstall_workspaces", lambda *a: None)
    deploy.CONFIG.write_text("synthetic original")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    plan = deploy.uninstall_plan(inventory_args(str(state)))
    monkeypatch.setattr(deploy, "uninstall_plan", lambda args: plan)
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    save = interrupt_after_stopping(monkeypatch)
    with pytest.raises(RuntimeError):
        confirm_removal()
    deploy.CONFIG.write_text("synthetic replacement")
    monkeypatch.setattr(deploy, "save_journal", save)
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED") as exc:
        confirm_removal()
    assert exc.value.data["step"] == "uninstall-resource-changed"
    assert deploy.CONFIG.read_text() == "synthetic replacement"


def test_inventory_accepts_only_supported_legacy_helper_link(tmp_path, monkeypatch):
    inventory_host(tmp_path, monkeypatch)
    (deploy.ROOT / "deploy").mkdir(parents=True)
    (deploy.ROOT / "deploy/orcheo-deploy.py").write_text("synthetic")
    deploy.ENTRY.symlink_to(deploy.ROOT / "deploy/orcheo-deploy.py")
    plan = deploy.uninstall_plan(inventory_args())
    assert str(deploy.ENTRY) in {item["path"] for item in plan["resources"]}
    assert str(deploy.ROOT) not in {item["path"] for item in plan["resources"]}
    deploy.ENTRY.unlink()
    deploy.ENTRY.symlink_to(tmp_path / "custom")
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.uninstall_plan(inventory_args())


def inventory_args(state=None):
    return SimpleNamespace(state_dir=state, delete_backups=False, remove_account=False)


@pytest.mark.parametrize("point", ["after-config", "before-switch", "before-init"])
def test_partial_install_can_be_uninstalled(tmp_path, monkeypatch, point):
    inventory_host(tmp_path, monkeypatch)
    release = deploy.RELEASES / "orcheo-release-abcdef0"
    release.mkdir(parents=True)
    revision = "abcdef0" + "0" * 33
    (release / ".orcheo-deploy-revision").write_text(revision)
    monkeypatch.setattr(deploy, "protected_release", lambda path: path == release)
    state = tmp_path / "state"
    deploy.CONFIG.write_text("synthetic configuration")
    if point != "after-config":
        state.mkdir(mode=0o700)
    if point == "before-init":
        deploy.ROOT.symlink_to(release)
    phase = "initializing" if point == "before-init" else "prepared"
    journal = {"state": str(state), "release": str(release), "revision": revision, "phase": phase}
    monkeypatch.setattr(deploy, "install_journal", lambda: journal)
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "uninstall-journal")
    checks = []
    monkeypatch.setattr(deploy, "require_install_uninstall_workspaces", lambda *a: checks.append(a))
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    args = inventory_args(str(state))
    args.confirm = None
    preview = deploy.uninstall(args)
    assert preview["preview"]["installWorkspaceCheck"]["release"] == str(release)
    args.confirm = preview["digest"]
    assert deploy.uninstall(args)["removed"]
    assert checks == [(release, phase, str(state)), (release, phase, str(state))]
    assert not state.exists() and not release.exists() and not deploy.CONFIG.exists()


@pytest.mark.parametrize("operation", ["install", "upgrade"])
def test_uninstall_removes_verified_interrupted_switch_link(tmp_path, monkeypatch, operation):
    inventory_host(tmp_path, monkeypatch)
    release = deploy.RELEASES / "orcheo-release-abcdef0"
    release.mkdir(parents=True)
    revision = "abcdef0" + "0" * 33
    (release / ".orcheo-deploy-revision").write_text(revision)
    state = tmp_path / "state"
    journal = {"state": str(state), "release": str(release), "revision": revision}
    if operation == "install":
        journal["phase"] = "prepared"
        monkeypatch.setattr(deploy, "install_journal", lambda: journal)
        monkeypatch.setattr(deploy, "protected_release", lambda path: path == release)
    else:
        previous = deploy.RELEASES / "orcheo-release-1234567"
        previous.mkdir()
        (previous / ".orcheo-deploy-revision").write_text("1234567" + "0" * 33)
        deploy.ROOT.symlink_to(previous)
        deploy.CONFIG.write_text("synthetic configuration")
        state.mkdir(mode=0o700)
        journal["phase"] = "switching"
        monkeypatch.setattr(deploy, "upgrade_journal", lambda: journal)
        monkeypatch.setattr(deploy, "protected_release", lambda path: path in (release, previous))
    monkeypatch.setattr(deploy, "require_install_uninstall_workspaces", lambda *a: None)
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "uninstall-journal")
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    monkeypatch.setattr(deploy, "run", lambda *a, **kw: None)
    monkeypatch.setattr(deploy, "check_units", lambda *a, **kw: None)
    monkeypatch.setattr(deploy, "check_uninstall_instances", lambda: None)
    def interrupted(*args):
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(deploy.os, "replace", interrupted)
        with pytest.raises(KeyboardInterrupt):
            deploy.switch_release(release)
    pending = deploy.ROOT.parent / ".orcheo-next"
    assert pending.is_symlink() and pending.resolve() == release
    args = inventory_args(str(state))
    args.confirm = None
    preview = deploy.uninstall(args)
    assert str(pending) in {item["path"] for item in preview["preview"]["resources"]}
    args.confirm = preview["digest"]
    assert deploy.uninstall(args)["removed"]
    assert not pending.is_symlink() and not release.exists()


@pytest.mark.parametrize("custom", ["link", "file", "after-preview"])
def test_uninstall_rejects_custom_switch_link(tmp_path, monkeypatch, custom):
    inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "uninstall-journal")
    args = inventory_args()
    args.confirm = None
    if custom == "after-preview":
        args.confirm = deploy.uninstall(args)["digest"]
    pending = deploy.ROOT.parent / ".orcheo-next"
    if custom == "file":
        pending.write_text("custom")
    else:
        pending.symlink_to(tmp_path / "custom")
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall(args)
    assert exc.value.data["step"] == "custom-deployment-link"
    assert pending.exists() or pending.is_symlink()


def test_uninstall_rejects_switch_link_to_unrecorded_release(tmp_path, monkeypatch):
    inventory_host(tmp_path, monkeypatch)
    release = deploy.RELEASES / "orcheo-release-abcdef0"
    release.mkdir(parents=True)
    revision = "abcdef0" + "0" * 33
    (release / ".orcheo-deploy-revision").write_text(revision)
    monkeypatch.setattr(deploy, "protected_release", lambda path: path == release)
    monkeypatch.setattr(deploy, "install_journal", lambda: {
        "state": str(tmp_path / "state"), "release": str(release),
        "revision": revision, "phase": "prepared"})
    pending = deploy.ROOT.parent / ".orcheo-next"
    pending.symlink_to(tmp_path / "custom")
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall(inventory_args(str(tmp_path / "state")))
    assert exc.value.data["step"] == "custom-deployment-link"
    assert pending.is_symlink() and release.exists()


@pytest.mark.parametrize("contents,mode,allowed", [(False, 0o755, True), (False, 0o700, True),
                                                   (True, 0o700, False), (False, 0o777, False)])
def test_prepared_install_preserves_preexisting_root_state(tmp_path, monkeypatch, contents, mode, allowed):
    inventory_host(tmp_path, monkeypatch)
    release = deploy.RELEASES / "orcheo-release-abcdef0"
    release.mkdir(parents=True)
    revision = "abcdef0" + "0" * 33
    (release / ".orcheo-deploy-revision").write_text(revision)
    state = tmp_path / "state"
    state.mkdir(mode=mode)
    state.chmod(mode)
    if contents:
        (state / "other.json").write_text("synthetic")
    monkeypatch.setattr(deploy, "protected_release", lambda path: path == release)
    monkeypatch.setattr(deploy, "install_journal", lambda: {
        "state": str(state), "release": str(release), "revision": revision, "phase": "prepared"})
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "uninstall-journal")
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    args = inventory_args(str(state))
    args.confirm = None
    if not allowed:
        with pytest.raises(Diagnostic) as exc:
            deploy.uninstall(args)
        assert exc.value.data["step"] == "workspace-configuration-required-for-uninstall"
        assert release.exists() and state.exists()
        return
    preview = deploy.uninstall(args)
    assert str(state) not in {item["path"] for item in preview["preview"]["resources"]}
    args.confirm = preview["digest"]
    assert deploy.uninstall(args)["removed"]
    assert state.is_dir() and not release.exists()


def test_partial_install_rejects_other_workspaces_before_removal(tmp_path, monkeypatch):
    inventory_host(tmp_path, monkeypatch)
    release = deploy.RELEASES / "orcheo-release-abcdef0"
    release.mkdir(parents=True)
    revision = "abcdef0" + "0" * 33
    (release / ".orcheo-deploy-revision").write_text(revision)
    monkeypatch.setattr(deploy, "protected_release", lambda path: True)
    state = tmp_path / "missing-state"
    deploy.CONFIG.write_text("synthetic configuration")
    monkeypatch.setattr(deploy, "install_journal", lambda: {
        "state": str(state), "release": str(release), "revision": revision, "phase": "prepared"})
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "uninstall-journal")
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    monkeypatch.setattr(deploy, "service_command", lambda command, **kw: command)
    monkeypatch.setattr(deploy, "run", lambda *a, **kw: b'{"ids":["other"],"stateMatches":true}')
    args = inventory_args(str(state))
    args.confirm = None
    args.confirm = deploy.uninstall(args)["digest"]
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall(args)
    assert exc.value.data["step"] == "shared-workspace-uninstall-requires-manual-coordination"
    assert release.exists() and deploy.CONFIG.exists()


@pytest.mark.parametrize(("phase", "ids", "allowed"), [
    ("prepared", [], True), ("prepared", ["default"], False),
    ("initializing", [], True), ("initializing", ["default"], True),
    ("initializing", ["default", "other"], False), ("initializing", None, False),
])
def test_partial_workspace_check_is_read_only(monkeypatch, tmp_path, phase, ids, allowed):
    import json

    calls = []
    monkeypatch.setattr(deploy, "service_command", lambda command, **kw: command)
    def run(step, command):
        calls.append(command)
        return json.dumps({"ids": ids, "stateMatches": True}).encode()
    monkeypatch.setattr(deploy, "run", run)
    if allowed:
        deploy.require_install_uninstall_workspaces(tmp_path, phase, tmp_path)
    else:
        with pytest.raises(Diagnostic):
            deploy.require_install_uninstall_workspaces(tmp_path, phase, tmp_path)
    code = calls[0][-2]
    assert "SET TRANSACTION READ ONLY" in code and "to_regclass" in code
    assert str(tmp_path / ".venv/bin/python") == str(calls[0][0])


@pytest.mark.parametrize("configured, expected", [("same", True), ("other", False),
                                                   ("relative", False), ("", False)])
def test_service_probe_compares_state_without_returning_configuration(tmp_path, monkeypatch, configured, expected):
    import contextlib
    import io
    import json
    import sys

    class Cursor:
        def fetchone(self):
            return (True,)

        def __iter__(self):
            return iter([("default",)])

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, query):
            return Cursor()

    state = tmp_path / "selected"
    values = {"same": str(state), "other": str(tmp_path / "active"), "relative": "selected", "": ""}
    monkeypatch.setenv("ORCHEO_STATE_DIR", values[configured])
    monkeypatch.setenv("ORCHEO_DSN", "synthetic-dsn-secret")
    monkeypatch.setenv("PGPASSWORD", "synthetic-password-secret")
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=lambda *a, **kw: Connection()))
    monkeypatch.setattr(deploy, "service_command", lambda command, **kw: command)

    def run(step, command):
        monkeypatch.setattr(sys, "argv", ["-c", command[-1]])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exec(command[-2], {})
        result = output.getvalue()
        assert "secret" not in result and str(tmp_path) not in result
        assert json.loads(result)["stateMatches"] is expected
        return result.encode()

    monkeypatch.setattr(deploy, "run", run)
    if expected:
        deploy.require_install_uninstall_workspaces(tmp_path, "installed", state)
    else:
        with pytest.raises(Diagnostic) as exc:
            deploy.require_install_uninstall_workspaces(tmp_path, "installed", state)
        assert exc.value.data["step"] == "state-directory-mismatch"


def owned_server_host(tmp_path, monkeypatch):
    settings = inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "PROFILES", tmp_path / "profiles.toml")
    monkeypatch.setattr(deploy, "protected_server_release", lambda path: True)
    settings["installationId"] = "orcheo-install-" + "a" * 32
    deploy.SETTINGS.write_text("synthetic settings")
    deploy.CONFIG.write_text("synthetic configuration")
    deploy.PROFILES.write_text("# " + settings["installationId"] + "\n[profiles]\n")
    release = deploy.MANAGED_SERVERS / ".releases" / "example" / ("b" * 32)
    release.mkdir(parents=True)
    (release / "server").write_text("synthetic server")
    deploy.mark_managed_server(release, "example", deploy.PROFILES)
    deploy.PROFILES.write_text("# " + settings["installationId"] + "\n" + deploy.profiles_toml({
        "example": {"command": [str(release / "server")], "artifacts": [str(release)]},
    }))
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    settings["state"] = str(state)
    args = inventory_args(str(state))
    args.delete_server_release = [str(release)]
    args.confirm = None
    return settings, release, args


def test_owned_server_release_requires_opt_in_and_is_removed(tmp_path, monkeypatch):
    settings, release, args = owned_server_host(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "require_install_uninstall_workspaces", lambda *a: None)
    default = inventory_args(args.state_dir)
    assert str(release) not in {r["path"] for r in deploy.uninstall_plan(default)["resources"]}
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    preview = deploy.uninstall(args)
    assert preview["preview"]["serverReleaseAttestation"]
    assert str(deploy.PROFILES) in {r["path"] for r in preview["preview"]["resources"]}
    args.confirm = preview["digest"]
    assert deploy.uninstall(args)["removed"]
    assert not release.exists() and not deploy.PROFILES.exists()


@pytest.mark.parametrize("problem", ["unmarked", "wrong-owner", "shared-profile", "other-profile", "unsafe-tree"])
def test_server_release_rejects_ambiguous_ownership(tmp_path, monkeypatch, problem):
    import json

    settings, release, args = owned_server_host(tmp_path, monkeypatch)
    marker = release / ".orcheo-deploy-owner.json"
    if problem == "unmarked":
        marker.unlink()
    elif problem == "wrong-owner":
        marker.write_text(json.dumps({"installationId": "other", "name": "example"}))
    elif problem in ("shared-profile", "other-profile"):
        profiles = {"example": {"command": [str(release / "server")]},
                    "other": {"artifacts": [str(release)] if problem == "shared-profile" else ["/usr/bin"]}}
        deploy.PROFILES.write_text("# " + settings["installationId"] + "\n" + deploy.profiles_toml(profiles))
    else:
        def unsafe(path):
            return False
        monkeypatch.setattr(deploy, "protected_server_release", unsafe)
    with pytest.raises(Diagnostic):
        deploy.uninstall_plan(args)


def test_inventory_preserves_shared_profiles_and_server_releases(tmp_path, monkeypatch):
    settings = inventory_host(tmp_path, monkeypatch)
    deploy.PROFILES.write_text("[profiles]\n")
    legacy = deploy.PROFILES.with_suffix(".json")
    legacy.write_text('{"profiles": {}}')
    release = deploy.MANAGED_SERVERS / ".releases" / "other" / ("a" * 32)
    release.mkdir(parents=True)
    (release / "artifact").write_text("synthetic")
    plan = deploy.uninstall_plan(inventory_args())
    paths = {item["path"] for item in plan["resources"]}
    assert str(deploy.PROFILES) not in paths
    assert str(legacy) not in paths
    assert str(release) not in paths
    assert str(deploy.MANAGED_SERVERS) not in paths
    info = deploy.PROFILES.lstat()
    settings["profileOwned"] = {"device": info.st_dev, "inode": info.st_ino,
                                "ctimeNs": info.st_ctime_ns, "exclusive": True}
    paths = {item["path"] for item in deploy.uninstall_plan(inventory_args())["resources"]}
    assert str(deploy.PROFILES) in paths and str(legacy) not in paths
    deploy.PROFILES.rename(tmp_path / "retained")
    deploy.PROFILES.write_text("[profiles]\n")
    paths = {item["path"] for item in deploy.uninstall_plan(inventory_args())["resources"]}
    assert str(deploy.PROFILES) not in paths


def test_inventory_rejects_moved_state_without_reconciliation(tmp_path, monkeypatch):
    settings = inventory_host(tmp_path, monkeypatch)
    old = tmp_path / "state" / "old"
    active = tmp_path / "state" / "active"
    old.mkdir(parents=True, mode=0o700)
    active.mkdir(mode=0o700)
    settings["state"] = str(old)
    for selected in (None, str(active)):
        with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
            deploy.uninstall_plan(inventory_args(selected))
    assert old.exists() and active.exists()


@pytest.mark.parametrize("existing", ["toml", "json", "none"])
def test_profile_creation_records_only_new_toml(tmp_path, monkeypatch, existing):
    import os

    inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "PROFILES", tmp_path / "profiles.toml")
    monkeypatch.setattr(os, "fchown", lambda *args: None)
    if existing == "toml":
        deploy.PROFILES.write_text("[profiles]\n")
        deploy.PROFILES.chmod(0o640)
    if existing == "json":
        deploy.PROFILES.with_suffix(".json").write_text('{"profiles": {}}')
    owned = deploy.initialize_profiles(os.getgid())
    if existing == "toml":
        assert owned is None
    else:
        info = deploy.PROFILES.lstat()
        if existing == "json":
            assert owned is None
        else:
            assert owned == {"device": info.st_dev, "inode": info.st_ino,
                             "ctimeNs": info.st_ctime_ns, "exclusive": True}
    if existing == "json":
        assert deploy.PROFILES.with_suffix(".json").exists()


def test_inventory_accepts_explicit_active_state(tmp_path, monkeypatch):
    import pwd

    settings = inventory_host(tmp_path, monkeypatch)
    deploy.CONFIG.write_text("synthetic configuration")
    active = tmp_path / "state" / "active"
    active.mkdir(parents=True, mode=0o700)
    settings["state"] = str(active)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=0))
    plan = deploy.uninstall_plan(inventory_args(str(active)))
    assert str(active) in {item["path"] for item in plan["resources"]}
    assert not plan["stateUnrecorded"]


@pytest.mark.parametrize("recorded", [False, True])
def test_inventory_accepts_default_workspace_state_files(tmp_path, monkeypatch, recorded):
    settings = inventory_host(tmp_path, monkeypatch)
    deploy.CONFIG.write_text("synthetic configuration")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    if recorded:
        settings["state"] = str(state)
    for name in ("default.json", "default.lock", "default.worker.lock", "default.worker-active"):
        (state / name).write_text("synthetic")
    (state / "default.exports").mkdir()
    plan = deploy.uninstall_plan(inventory_args(str(state)))
    assert str(state) in {item["path"] for item in plan["resources"]}


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("entry, kind", [
    ("other.json", "file"), ("other.worker.lock", "file"), ("other.exports", "directory"),
    ("unknown", "file"), ("default.json", "symlink"),
    ("default.worker-active", "symlink"), ("default.exports", "symlink"),
    ("default.exports", "file"), ("default.worker.lock", "directory"),
])
def test_inventory_rejects_unsafe_default_or_foreign_state(tmp_path, monkeypatch, recorded, entry, kind):
    settings = inventory_host(tmp_path, monkeypatch)
    deploy.CONFIG.write_text("synthetic configuration")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    if recorded:
        settings["state"] = str(state)
    path = state / entry
    if kind == "symlink":
        target = tmp_path / "target"
        target.mkdir() if entry == "default.exports" else target.write_text("synthetic")
        path.symlink_to(target, target_is_directory=entry == "default.exports")
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_text("synthetic")
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall_plan(inventory_args(str(state)))
    assert exc.value.data["step"] == "multiple-workspaces-require-manual-uninstall"
    assert path.exists() or path.is_symlink()


@pytest.mark.parametrize("change", ["configuration", "backup", "release"])
def test_confirmation_rejects_inventory_changes_until_new_preview(tmp_path, monkeypatch, change):
    inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    monkeypatch.setattr(deploy, "protected_release", lambda path: True)
    calls = []
    monkeypatch.setattr(deploy, "systemctl", lambda *args: calls.append(args))
    deploy.CONFIG.write_text("synthetic original")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    deploy.BACKUPS.mkdir()
    deploy.RELEASES.mkdir()
    args = SimpleNamespace(confirm=None, state_dir=str(state), delete_backups=True, remove_account=False)
    preview = deploy.uninstall(args)
    if change == "configuration":
        deploy.CONFIG.write_text("synthetic changed")
    elif change == "backup":
        (deploy.BACKUPS / "pre-deploy-123.dump").write_text("synthetic backup")
    else:
        release = deploy.RELEASES / "orcheo-release-abcdef0"
        release.mkdir()
        (release / ".orcheo-deploy-revision").write_text("abcdef0" + "0" * 33)
    args.confirm = preview["digest"]
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall(args)
    assert exc.value.data["step"] == "uninstall-preview-changed-run-preview"
    assert not calls and not deploy.UNINSTALL_JOURNAL.exists()
    args.confirm = None
    assert deploy.uninstall(args)["digest"] != preview["digest"]


def test_release_nested_changes_invalidate_preview(tmp_path, monkeypatch):
    inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(deploy, "protected_release", lambda path: True)
    release = deploy.RELEASES / "orcheo-release-abcdef0"
    (release / "nested").mkdir(parents=True)
    (release / ".orcheo-deploy-revision").write_text("abcdef0" + "0" * 33)
    file = release / "nested" / "data"
    file.write_text("synthetic")
    args = inventory_args()
    args.confirm = None
    preview = deploy.uninstall(args)
    file.write_text("changed")
    args.confirm = preview["digest"]
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall(args)
    assert exc.value.data["step"] == "uninstall-preview-changed-run-preview"


def test_inventory_accepts_shallow_state_path(tmp_path, monkeypatch):
    import pwd
    import tempfile

    settings = inventory_host(tmp_path, monkeypatch)
    deploy.CONFIG.write_text("synthetic configuration")
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=0))
    with tempfile.TemporaryDirectory(prefix="orcheo-test-", dir="/tmp") as directory:
        from pathlib import Path
        state = Path(directory)
        assert len(state.parts) == 3
        settings["state"] = str(state)
        plan = deploy.uninstall_plan(inventory_args(str(state)))
        assert str(state) in {item["path"] for item in plan["resources"]}


def test_migrated_profile_remains_shared_even_if_legacy_is_removed(tmp_path, monkeypatch):
    import os

    settings = inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "fchown", lambda *args: None)
    legacy = deploy.PROFILES.with_suffix(".json")
    legacy.write_text('{"profiles": {"shared": {"command": ["synthetic"]}}}')
    settings["profileOwned"] = deploy.initialize_profiles(os.getgid())
    assert settings["profileOwned"] is None
    legacy.unlink()
    info = deploy.PROFILES.lstat()
    # Older records do not distinguish migrations from exclusive creations.
    settings["profileOwned"] = {"device": info.st_dev, "inode": info.st_ino,
                                "ctimeNs": info.st_ctime_ns}
    paths = {item["path"] for item in deploy.uninstall_plan(inventory_args())["resources"]}
    assert str(deploy.PROFILES) not in paths


def test_resume_partially_deleted_directory(tmp_path, monkeypatch):
    resource, _ = setup_removal(tmp_path, monkeypatch)
    (resource / "second").write_text("synthetic")
    remove = deploy.shutil.rmtree

    def interrupt(path):
        (path / "data").unlink()
        raise RuntimeError("interrupted during rmtree")

    monkeypatch.setattr(deploy.shutil, "rmtree", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    assert not resource.exists()
    assert deploy.UNINSTALL_JOURNAL.exists()
    monkeypatch.setattr(deploy.shutil, "rmtree", remove)
    assert confirm_removal()["removed"]
    assert not list(tmp_path.glob(".orcheo-uninstall-*"))


@pytest.mark.parametrize("foreign", [False, True])
def test_resume_state_tomb_checks_workspace_entries(tmp_path, monkeypatch, foreign):
    state, _ = setup_removal(tmp_path, monkeypatch)
    plan = deploy.uninstall_plan(None)
    plan["resources"][0]["kind"] = "state"
    (state / "data").unlink()
    (state / "default.json").write_text("synthetic")
    (state / "default.lock").write_text("synthetic")
    remove = deploy.shutil.rmtree

    def interrupt(tomb):
        (tomb / "default.lock").unlink()
        raise RuntimeError("interrupted during state deletion")

    monkeypatch.setattr(deploy.shutil, "rmtree", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    tomb, = tmp_path.glob(".orcheo-uninstall-*")
    unit = tmp_path / "orcheo-api@.service"
    monkeypatch.setattr(deploy.shutil, "rmtree", remove)
    if foreign:
        (tomb / "other.json").write_text("synthetic other workspace")
        with pytest.raises(Diagnostic) as exc:
            confirm_removal()
        assert exc.value.data["step"] == "multiple-workspaces-require-manual-uninstall"
        assert (tomb / "other.json").exists() and unit.exists()
    else:
        assert confirm_removal()["removed"]
        assert not tomb.exists() and not unit.exists()


def test_resume_profile_creation_uses_durable_intent(tmp_path, monkeypatch):
    import os

    inventory_host(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "fchown", lambda *args: None)
    monkeypatch.setattr(deploy, "PROFILES", tmp_path / "profiles.toml")
    marker = "orcheo-install-" + "a" * 32
    owned = deploy.initialize_profiles(os.getgid(), marker)
    assert owned["exclusive"]
    assert deploy.initialize_profiles(os.getgid(), marker) == owned
    assert deploy.initialize_profiles(os.getgid(), "different-intent") is None


def test_resume_account_creation_uses_durable_intent(monkeypatch):
    import pwd

    accounts = {}
    marker = "orcheo-install-synthetic"
    journal = {"accountIntent": marker, "accountOwned": False}

    def lookup(name):
        if name not in accounts:
            raise KeyError(name)
        return accounts[name]

    def create_account(label, command):
        assert command[command.index("--comment") + 1] == marker
        accounts["orcheo"] = SimpleNamespace(pw_gecos=marker, pw_uid=501)
        raise RuntimeError("interrupted after useradd")

    monkeypatch.setattr(pwd, "getpwnam", lookup)
    monkeypatch.setattr(deploy, "run", create_account)
    with pytest.raises(RuntimeError):
        deploy.install_service_account(journal)
    assert not journal["accountOwned"]
    deploy.install_service_account(journal)
    assert journal["accountOwned"]
    assert journal["accountIdentity"] == {"uid": 501, "marker": marker}
    accounts["orcheo"] = SimpleNamespace(pw_gecos="unrelated")
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.install_service_account(journal)


@pytest.mark.parametrize("change", ["marker", "uid", "legacy"])
def test_account_removal_requires_recorded_identity(tmp_path, monkeypatch, change):
    import pwd

    settings = inventory_host(tmp_path, monkeypatch)
    marker = "orcheo-install-" + "a" * 32
    settings.update(accountOwned=True, accountIdentity={"uid": 501, "marker": marker})
    account = SimpleNamespace(pw_uid=501, pw_gecos=marker, pw_dir=str(deploy.SERVICE_HOME),
                              pw_shell="/usr/sbin/nologin")
    monkeypatch.setattr(pwd, "getpwnam", lambda name: account)
    args = inventory_args()
    args.remove_account = True
    plan = deploy.uninstall_plan(args)
    assert plan["removeAccount"] == settings["accountIdentity"]
    if change == "marker":
        account.pw_gecos = "unrelated"
    elif change == "uid":
        account.pw_uid = 502
    else:
        del settings["accountIdentity"]
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.uninstall_plan(args)


@pytest.mark.parametrize("change", ["marker", "uid"])
def test_account_replacement_after_preview_is_never_deleted(tmp_path, monkeypatch, change):
    import pwd

    _, _ = setup_removal(tmp_path, monkeypatch)
    marker = "orcheo-install-" + "b" * 32
    identity = {"uid": 501, "marker": marker}
    account = SimpleNamespace(pw_uid=501, pw_gecos=marker, pw_dir=str(deploy.SERVICE_HOME),
                              pw_shell="/usr/sbin/nologin")
    monkeypatch.setattr(pwd, "getpwnam", lambda name: account)
    calls = []
    monkeypatch.setattr(deploy, "run", lambda *args: calls.append(args))
    plan = {"resources": [], "removeAccount": identity, "stateUnrecorded": False, "preserved": []}
    deploy.save_journal(deploy.UNINSTALL_JOURNAL, {"version": 4, "phase": "account", "plan": plan})
    if change == "marker":
        account.pw_gecos = "unrelated"
    else:
        account.pw_uid = 502
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        confirm_removal()
    assert not calls and deploy.UNINSTALL_JOURNAL.exists()


def test_shared_state_blocks_preview_and_resume(tmp_path, monkeypatch):
    settings = inventory_host(tmp_path, monkeypatch)
    deploy.CONFIG.write_text("synthetic configuration")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    settings["state"] = str(state)
    (state / "default.json").write_text("synthetic")
    args = inventory_args(str(state))
    plan = deploy.uninstall_plan(args)
    (state / "other.json").write_text("synthetic")
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall_plan(args)
    assert exc.value.data["step"] == "multiple-workspaces-require-manual-uninstall"
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    monkeypatch.setattr(deploy, "uninstall_plan", lambda args: plan)
    calls = []
    monkeypatch.setattr(deploy, "systemctl", lambda *args: calls.append(args))
    with pytest.raises(Diagnostic):
        confirm_removal()
    assert state.exists() and (state / "other.json").exists() and not calls


def test_database_workspace_check_after_services_stop(tmp_path, monkeypatch):
    settings = inventory_host(tmp_path, monkeypatch)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    settings["state"] = str(state)
    deploy.CONFIG.write_text("synthetic configuration")
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    monkeypatch.setattr(deploy, "stop_uninstall_units", lambda plan: None)
    def reject(release, phase, state_path):
        assert release == deploy.ROOT and phase == "installed"
        assert state_path == str(state)
        deploy.failed("shared-workspace-uninstall-requires-manual-coordination")
    monkeypatch.setattr(deploy, "require_install_uninstall_workspaces", reject)
    args = SimpleNamespace(confirm=None, state_dir=str(state), delete_backups=False, remove_account=False)
    preview = deploy.uninstall(args)
    args.confirm = preview["digest"]
    with pytest.raises(Diagnostic):
        deploy.uninstall(args)
    assert state.exists() and deploy.CONFIG.exists()
    assert deploy.UNINSTALL_JOURNAL.exists()


@pytest.mark.parametrize("partial_install", [False, True])
@pytest.mark.parametrize("interruption", ["phase", "resource", "finalizing"])
@pytest.mark.parametrize("mismatch", [False, True])
def test_resume_rechecks_database_and_preserves_recovery_files(tmp_path, monkeypatch, partial_install, interruption, mismatch):
    settings = inventory_host(tmp_path, monkeypatch)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    settings["state"] = str(state)
    deploy.CONFIG.write_text("synthetic configuration")
    release = deploy.RELEASES / "orcheo-release-abcdef0"
    release.mkdir(parents=True)
    revision = "abcdef0" + "0" * 33
    (release / ".orcheo-deploy-revision").write_text(revision)
    deploy.ROOT.symlink_to(release)
    monkeypatch.setattr(deploy, "protected_release", lambda path: path == release)
    if partial_install:
        monkeypatch.setattr(deploy, "install_journal", lambda: {
            "state": str(state), "release": str(release), "revision": revision, "phase": "initializing"})
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    events = []
    monkeypatch.setattr(deploy, "stop_uninstall_units", lambda plan: events.append("stop"))
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    ids = ["default"]
    matches = True
    monkeypatch.setattr(deploy, "service_command", lambda command, **kw: command)
    def query(step, command):
        assert "SET TRANSACTION READ ONLY" in command[-2]
        events.append("query")
        import json
        assert command[-1] == str(state)
        return json.dumps({"ids": ids, "stateMatches": matches}).encode()
    monkeypatch.setattr(deploy, "run", query)
    save = deploy.save_journal
    remove = deploy.remove_uninstall_directory
    def interrupt_save(path, journal):
        save(path, journal)
        if (interruption == "phase" and journal["phase"] == "removing") or (
                interruption == "finalizing" and journal["phase"] == "finalizing"):
            raise RuntimeError("interrupted")
    def interrupt_remove(item, journal, mounts):
        remove(item, journal, mounts)
        if interruption == "resource" and item["kind"] == "state":
            raise RuntimeError("interrupted")
    monkeypatch.setattr(deploy, "save_journal", interrupt_save)
    monkeypatch.setattr(deploy, "remove_uninstall_directory", interrupt_remove)
    args = SimpleNamespace(confirm=None, state_dir=str(state), delete_backups=False, remove_account=False)
    args.confirm = deploy.uninstall(args)["digest"]
    with pytest.raises(RuntimeError):
        deploy.uninstall(args)
    assert deploy.CONFIG.exists() and release.exists() and deploy.ROOT.exists()
    monkeypatch.setattr(deploy, "save_journal", save)
    monkeypatch.setattr(deploy, "remove_uninstall_directory", remove)
    if mismatch:
        matches = False
    else:
        ids.append("other")
    events.clear()
    with pytest.raises(Diagnostic) as exc:
        deploy.uninstall(args)
    assert exc.value.data["step"] == ("state-directory-mismatch" if mismatch else
                                       "shared-workspace-uninstall-requires-manual-coordination")
    assert events == ["stop", "query"]
    assert deploy.CONFIG.exists() and release.exists() and deploy.ROOT.exists()


def test_finalization_after_recorded_config_removal_only_removes_nonstate_resources(tmp_path, monkeypatch):
    settings = inventory_host(tmp_path, monkeypatch)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    settings["state"] = str(state)
    deploy.CONFIG.write_text("synthetic configuration")
    release = deploy.RELEASES / "orcheo-release-abcdef0"
    release.mkdir(parents=True)
    (release / ".orcheo-deploy-revision").write_text("abcdef0" + "0" * 33)
    deploy.ROOT.symlink_to(release)
    monkeypatch.setattr(deploy, "protected_release", lambda path: path == release)
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    monkeypatch.setattr(deploy, "stop_uninstall_units", lambda plan: None)
    monkeypatch.setattr(deploy, "systemctl", lambda *a: None)
    checks = []
    monkeypatch.setattr(deploy, "require_install_uninstall_workspaces", lambda *a: checks.append(a))
    save = deploy.save_journal
    def interrupt(path, journal):
        save(path, journal)
        if str(deploy.CONFIG) in journal.get("completed", []):
            raise RuntimeError("interrupted")
    monkeypatch.setattr(deploy, "save_journal", interrupt)
    args = SimpleNamespace(confirm=None, state_dir=str(state), delete_backups=False, remove_account=False)
    args.confirm = deploy.uninstall(args)["digest"]
    with pytest.raises(RuntimeError):
        deploy.uninstall(args)
    assert not state.exists() and not deploy.CONFIG.exists() and release.exists()
    monkeypatch.setattr(deploy, "save_journal", save)
    checks.clear()
    assert deploy.uninstall(args)["removed"]
    assert not checks and not release.exists()


def setup_state_evidence(tmp_path, monkeypatch):
    state, _ = setup_removal(tmp_path, monkeypatch)
    (state / "data").unlink()
    (state / "default.json").write_text("synthetic state")
    plan = deploy.uninstall_plan(None)
    plan["resources"][0]["kind"] = "state"
    for path in (deploy.CONFIG, tmp_path / "synthetic-keys"):
        path.write_text("synthetic configuration")
        info = path.stat()
        plan["resources"].append({"path": str(path), "kind": "configuration", "device": info.st_dev,
                                  "inode": info.st_ino, "ctimeNs": info.st_ctime_ns})
    return state, tmp_path / "synthetic-keys"


@pytest.mark.parametrize("point", ["stopping", "removing", "renaming", "deleting"])
def test_missing_inventoried_state_or_tomb_blocks_removal(tmp_path, monkeypatch, point):
    state, keys = setup_state_evidence(tmp_path, monkeypatch)
    save = deploy.save_journal

    def interrupt(path, journal):
        save(path, journal)
        if journal.get("deletion", {}).get("phase", journal["phase"]) == point:
            raise RuntimeError("interrupted")

    monkeypatch.setattr(deploy, "save_journal", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    monkeypatch.setattr(deploy, "save_journal", save)
    if point == "deleting":
        source, = tmp_path.glob(".orcheo-uninstall-*")
    else:
        source = state
    moved = tmp_path / "externally-moved"
    source.rename(moved)
    with pytest.raises(Diagnostic) as exc:
        confirm_removal()
    assert exc.value.data["step"] == "uninstall-removal-unverified"
    assert moved.exists() and deploy.CONFIG.exists() and keys.exists()
    assert deploy.UNINSTALL_JOURNAL.exists()


def test_resume_after_state_rename_before_journal_update(tmp_path, monkeypatch):
    from pathlib import Path

    state, keys = setup_state_evidence(tmp_path, monkeypatch)
    rename = Path.rename

    def interrupt(path, target):
        result = rename(path, target)
        if path == state:
            raise RuntimeError("interrupted after rename")
        return result

    monkeypatch.setattr(Path, "rename", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    assert not state.exists() and list(tmp_path.glob(".orcheo-uninstall-*"))
    assert deploy.CONFIG.exists() and keys.exists()
    monkeypatch.setattr(Path, "rename", rename)
    assert confirm_removal()["removed"]
    assert not keys.exists() and not list(tmp_path.glob(".orcheo-uninstall-*"))


def test_missing_sibling_after_unrecorded_rename_blocks_and_can_be_restored(tmp_path, monkeypatch):
    from pathlib import Path

    state, keys = setup_state_evidence(tmp_path, monkeypatch)
    rename = Path.rename

    def interrupt(path, target):
        result = rename(path, target)
        if path == state:
            raise RuntimeError("interrupted after rename")
        return result

    monkeypatch.setattr(Path, "rename", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    monkeypatch.setattr(Path, "rename", rename)
    tomb, = tmp_path.glob(".orcheo-uninstall-*")
    moved = tomb.rename(tmp_path / "externally-moved")
    with pytest.raises(Diagnostic) as exc:
        confirm_removal()
    assert exc.value.data["step"] == "uninstall-removal-unverified"
    assert moved.exists() and deploy.CONFIG.exists() and keys.exists()
    moved.rename(tomb)
    assert confirm_removal()["removed"]


def test_state_deleted_without_completion_record_requires_reconciliation(tmp_path, monkeypatch):
    state, keys = setup_state_evidence(tmp_path, monkeypatch)
    rmtree = deploy.shutil.rmtree

    def interrupt(path):
        rmtree(path)
        raise RuntimeError("interrupted after deletion")

    monkeypatch.setattr(deploy.shutil, "rmtree", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    monkeypatch.setattr(deploy.shutil, "rmtree", rmtree)
    assert not state.exists() and not list(tmp_path.glob(".orcheo-uninstall-*"))
    with pytest.raises(Diagnostic) as exc:
        confirm_removal()
    assert exc.value.data["step"] == "uninstall-removal-unverified"
    assert deploy.CONFIG.exists() and keys.exists()


def test_resume_after_recorded_state_removal(tmp_path, monkeypatch):
    state, keys = setup_state_evidence(tmp_path, monkeypatch)
    save = deploy.save_journal

    def interrupt(path, journal):
        save(path, journal)
        if str(state) in journal.get("completed", []):
            raise RuntimeError("interrupted after completion record")

    monkeypatch.setattr(deploy, "save_journal", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    assert not state.exists() and deploy.CONFIG.exists() and keys.exists()
    monkeypatch.setattr(deploy, "save_journal", save)
    assert confirm_removal()["removed"]
    assert not deploy.CONFIG.exists() and not keys.exists()


def test_reappearing_completed_state_blocks_key_removal(tmp_path, monkeypatch):
    state, keys = setup_state_evidence(tmp_path, monkeypatch)
    save = deploy.save_journal

    def interrupt(path, journal):
        save(path, journal)
        if str(state) in journal.get("completed", []):
            raise RuntimeError("interrupted after completion record")

    monkeypatch.setattr(deploy, "save_journal", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    monkeypatch.setattr(deploy, "save_journal", save)
    state.mkdir()
    (state / "default.json").write_text("synthetic replacement")
    with pytest.raises(Diagnostic) as exc:
        confirm_removal()
    assert exc.value.data["step"] == "uninstall-resource-changed"
    assert state.exists() and deploy.CONFIG.exists() and keys.exists()


def test_config_unlink_without_completion_record_requires_reconciliation(tmp_path, monkeypatch):
    from pathlib import Path

    state, keys = setup_state_evidence(tmp_path, monkeypatch)
    unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == deploy.CONFIG:
            raise RuntimeError("interrupted after unlink")

    monkeypatch.setattr(Path, "unlink", interrupt)
    with pytest.raises(RuntimeError):
        confirm_removal()
    monkeypatch.setattr(Path, "unlink", unlink)
    assert not state.exists() and not deploy.CONFIG.exists() and keys.exists()
    with pytest.raises(Diagnostic) as exc:
        confirm_removal()
    assert exc.value.data["step"] == "uninstall-removal-unverified"
    assert keys.exists()
