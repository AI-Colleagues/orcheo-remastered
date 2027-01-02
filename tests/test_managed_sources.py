"""Checks for managed source staging and host profile updates."""

import os
import shutil
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from orcheo import deploy, mcp, server_registration as registration
from orcheo.core import Diagnostic
from orcheo.profile_store import profiles_toml, read_profiles


def test_toml_profiles_round_trip():
    profiles = {"my-server": {"command": ["/opt/server", "a\nb"], "network": True,
                              "contractTests": {"tool": [{"args": {"x": 1}}]}}}
    assert tomllib.loads(profiles_toml(profiles))["profiles"] == profiles
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        profiles_toml({"bad": {"value": None}})


def test_initialize_profiles_preserves_legacy_values(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.toml"
    legacy = registry.with_suffix(".json")
    legacy.write_text('{"profiles":{"example":{"command":["/opt/server"]}}}')
    original = Path.lstat

    def root_owned(path):
        info = original(path)
        fields = list(info)
        fields[4] = 0
        fields[0] &= ~0o022
        return os.stat_result(fields)

    monkeypatch.setattr(deploy, "PROFILES", registry)
    monkeypatch.setattr(deploy, "root_controlled_directory", lambda _: True)
    monkeypatch.setattr(deploy.os, "fchown", lambda *args: None)
    monkeypatch.setattr(Path, "lstat", root_owned)
    deploy.initialize_profiles(os.getgid())
    assert tomllib.loads(registry.read_text())["profiles"]["example"]["command"] == ["/opt/server"]
    assert legacy.exists()


def test_root_readable_registry_can_have_a_different_group(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.toml"
    registry.write_text("[profiles]\n")
    registry.chmod(0o644)
    original = Path.lstat

    def root_owned(path):
        fields = list(original(path))
        fields[4], fields[5] = 0, 0
        return os.stat_result(fields)

    monkeypatch.setattr(deploy, "PROFILES", registry)
    monkeypatch.setattr(deploy, "root_controlled_directory", lambda _: True)
    monkeypatch.setattr(Path, "lstat", root_owned)
    deploy.initialize_profiles(12345)
    registry.chmod(0o666)
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.initialize_profiles(12345)


def test_install_flag_runs_even_when_launcher_exists(tmp_path, monkeypatch):
    launcher = tmp_path / "launcher"
    launcher.write_text("launcher")
    launcher.chmod(0o700)
    (tmp_path / "orcheo-server.toml").write_text(
        'version = 1\n[server]\ncommand = ["launcher"]\n'
        f'[install]\ncommand = ["{sys.executable}", "-V"]\n'
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(registration.subprocess, "run", run)
    monkeypatch.setattr(registration, "trust_definition", lambda *args: None)
    args = SimpleNamespace(server_command=[str(tmp_path)], development=True, install=True)
    registration.prepare_source(args)
    assert calls[0][0] == [sys.executable, "-V"]
    assert calls[0][1]["cwd"] == tmp_path
    assert args.server_command == [str(launcher)]


def test_replace_profile_preserves_backup_and_other_profiles(tmp_path):
    registry = tmp_path / "profiles.toml"
    registry.write_text('# Host profiles\n[profiles.one]\ncommand = ["old"]\n'
                        '[profiles.two]\ncommand = ["other"]\n')
    previous = {"command": ["old"]}
    backup = registration.replace_profile(registry, "one", previous, {"command": ["new"]})
    assert tomllib.loads(backup.read_text())["profiles"]["one"] == previous
    assert tomllib.loads(registry.read_text())["profiles"] == {
        "one": {"command": ["new"]}, "two": {"command": ["other"]}}
    with pytest.raises(Diagnostic, match="SERVER_REGISTRATION_INVALID"):
        registration.replace_profile(registry, "one", previous, {})


def test_stage_source_uses_private_unique_releases_and_skips_dependencies(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "server").write_text("source")
    (source / "server").chmod(0o777)
    modules = source / "node_modules"
    modules.mkdir()
    (modules / "link").symlink_to("/missing")
    managed = tmp_path / "managed"
    original = Path.stat

    def root_owned(path, *args, **kwargs):
        fields = list(original(path, *args, **kwargs))
        fields[4] = 0
        fields[0] &= ~0o022
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "stat", root_owned)
    monkeypatch.setattr(registration.os, "geteuid", lambda: 0)
    monkeypatch.setattr(registration.os, "chown", lambda *args: None)
    monkeypatch.setattr(registration, "MANAGED_SERVERS", managed)
    monkeypatch.setattr(registration.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=123))
    monkeypatch.setattr(registration, "build_account",
                        lambda: SimpleNamespace(pw_uid=123, pw_gid=123))
    first = registration.stage_managed_source(SimpleNamespace(name="example"), source)
    second = registration.stage_managed_source(SimpleNamespace(name="example"), source)
    assert first != second and first.parent == second.parent
    assert not (first / "node_modules").exists()
    assert original(first).st_mode & 0o777 == 0o700
    assert original(first / "server").st_mode & 0o777 == 0o700


def test_managed_install_drops_privileges_before_sealing(tmp_path, monkeypatch):
    launcher = tmp_path / "server"
    launcher.write_text("launcher")
    launcher.chmod(0o700)
    (tmp_path / "orcheo-server.toml").write_text(
        'version = 1\n[server]\ncommand = ["server"]\n'
        f'[install]\ncommand = ["{sys.executable}", "-V"]\n'
    )
    args = SimpleNamespace(name="example", server_command=[str(tmp_path)], development=False, install=True)

    def stage(args, root):
        args._managed_directory = root
        args._managed_group = 123
        args._build_account = SimpleNamespace(pw_uid=123, pw_gid=456)
        return root

    calls = []
    monkeypatch.setattr(registration, "stage_managed_source", stage)
    monkeypatch.setattr(registration, "trust_definition", lambda *args: None)
    monkeypatch.setattr(registration.os, "chown", lambda *args: None)
    monkeypatch.setattr(registration.subprocess, "run",
                        lambda *a, **kw: calls.append(("run", kw)) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(registration, "seal_release",
                        lambda *a, **kw: calls.append(("seal", kw)))
    monkeypatch.setattr(registration, "seal_managed_source", lambda *a: None)
    monkeypatch.setattr(registration, "mark_managed_server", lambda *a: None)
    registration.prepare_source(args)
    assert calls[0][1]["user"] == 123 and calls[0][1]["group"] == 456
    assert calls[0][1]["extra_groups"] == []
    assert calls[0][1]["env"]["HOME"] != os.environ.get("HOME")
    assert calls[1] == ("seal", {"private": True})


def test_install_cannot_change_reviewed_definition(tmp_path, monkeypatch):
    launcher = tmp_path / "server"
    launcher.write_text("launcher")
    launcher.chmod(0o700)
    definition = tmp_path / "orcheo-server.toml"
    definition.write_text('version = 1\n[server]\ncommand = ["server"]\n')
    args = SimpleNamespace(server_command=[str(tmp_path)], development=False, install=False)

    def stage(args, root):
        args._managed_directory = root
        args._managed_group = 123
        args._build_account = SimpleNamespace(pw_uid=123, pw_gid=123)
        return root

    def seal(*args, **kwargs):
        definition.write_text('version = 1\n[server]\ncommand = ["changed"]\n')

    monkeypatch.setattr(registration, "stage_managed_source", stage)
    monkeypatch.setattr(registration, "trust_definition", lambda *args: None)
    monkeypatch.setattr(registration, "seal_release", seal)
    monkeypatch.setattr(registration, "seal_managed_source", lambda *args: None)
    with pytest.raises(Diagnostic, match="SERVER_REGISTRATION_INVALID"):
        registration.prepare_source(args)


def test_replace_stages_only_while_paused_and_keeps_package_identity(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.toml"
    registry.write_text(profiles_toml({"example": {"package": "example", "schemaOnly": True}}))
    monkeypatch.setenv("ORCHEO_PROFILES", str(registry))
    args = SimpleNamespace(name="example", replace=True, preview=False, development=False,
                           secret_id=None, credential_env=None, network=False,
                           artifact=[], read_only_path=[])
    staged = []

    def prepare(args):
        staged.append(True)
        args._managed_directory = tmp_path / "release"
        args.server_command = [sys.executable]

    monkeypatch.setattr(registration, "prepare_source", prepare)
    monkeypatch.setattr(registration, "trust_definition", lambda *a: None)
    monkeypatch.setattr(registration, "make_profile", lambda _: {"package": "example", "schemaOnly": True})
    monkeypatch.setattr(registration, "discover", lambda *a: {"read": {"fingerprint": "abc"}})
    monkeypatch.setattr(registration, "build_digest", lambda _: "candidate")
    monkeypatch.setattr(registration, "require_profile_workspaces_paused", lambda _: None)
    monkeypatch.setattr(registration, "registered_manifest", lambda *a: {
        "tools": {"read": {"upstreamFingerprint": "abc"}}})
    status = {"permissions": ["administer"], "verified": True, "paused": False, "activeRuns": []}
    api = lambda *a: status
    with pytest.raises(Diagnostic, match="WORKSPACE_PAUSE_REQUIRED"):
        registration.register_server(args, api)
    assert not staged
    status["paused"] = True
    result = registration.register_server(args, api)
    assert result["approvalRequired"] and result["restartServices"]
    assert result["build"] == "candidate" and args._keep_managed_directory
    assert tomllib.loads(Path(result["previousRegistry"]).read_text())["profiles"]["example"]["package"] == "example"


def test_replacement_retains_access_and_rejects_changed_contract(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.toml"
    previous = {"package": "example", "network": True, "timeout": 75,
                "credentialEnv": "API_TOKEN", "artifacts": ["/opt/data"],
                "readOnlyPaths": ["/opt/data", "/etc/ssl/certs"]}
    registry.write_text(profiles_toml({"example": previous}))
    monkeypatch.setenv("ORCHEO_PROFILES", str(registry))
    args = SimpleNamespace(name="example", replace=True, preview=False, development=False,
                           secret_id=None, credential_env=None, network=False,
                           artifact=[], read_only_path=[])
    monkeypatch.setattr(registration, "require_profile_workspaces_paused", lambda _: None)
    def prepare(args):
        args._managed_directory = tmp_path / "release"
        args.server_command = [sys.executable]

    monkeypatch.setattr(registration, "prepare_source", prepare)
    monkeypatch.setattr(registration, "trust_definition", lambda *a: None)
    monkeypatch.setattr(registration, "make_profile", lambda _: {"package": "example"})
    monkeypatch.setattr(registration, "discover", lambda *a: {"read": {"fingerprint": "new"}})
    monkeypatch.setattr(registration, "registered_manifest", lambda *a: {
        "tools": {"read": {"upstreamFingerprint": "old"}}})
    status = {"permissions": ["administer"], "verified": True, "paused": True, "activeRuns": 0}
    with pytest.raises(Diagnostic, match="SERVER_REGISTRATION_INVALID"):
        registration.register_server(args, lambda *a: status)
    assert args.network and args.credential_env == "API_TOKEN"
    assert args.artifact == ["/opt/data"]
    assert args.read_only_path == ["/opt/data", "/etc/ssl/certs"]
    assert read_profiles(registry)["example"] == previous


def release_options(command, **extra):
    return SimpleNamespace(**{"name": "example", "server_command": command, "development": False,
                              "use_definition_verification": False, "test_command_json": None,
                              "review": None, "credential_env": None, "secret_id": None,
                              "network": False, "artifact": [], "read_only_path": [], **extra})


@pytest.mark.parametrize("definition", [True, False], ids=["source-checkout", "installed-executable"])
def test_replacement_does_not_depend_on_the_previous_release(tmp_path, capsys, definition):
    old, new, data = tmp_path / "old", tmp_path / "new", tmp_path / "data"
    data.mkdir()
    for root in (old, new):
        (root / ".venv/bin").mkdir(parents=True)
        (root / ".venv/bin/server").write_text("#!/bin/sh\n")
        (root / ".venv/bin/server").chmod(0o755)
        (root / "lib").mkdir()
        (root / "main.js").write_text("")
        if definition:
            (root / "orcheo-server.toml").write_text(
                'version = 1\n[server]\ncommand = [".venv/bin/server"]\n[build]\nartifacts = ["lib"]\n'
            )

    def command(root):
        return [str(root / ".venv/bin/server"), *([] if definition else [str(root / "main.js")])]

    previous = registration.make_profile(release_options(command(old), read_only_path=[str(data)]))
    shutil.rmtree(old)
    args = release_options(command(new))
    registration.inherit_profile_options(args, previous)
    profile = registration.make_profile(args)
    assert not [p for p in profile["artifacts"] + profile["readOnlyPaths"] if Path(p).is_relative_to(old)]
    # Access granted outside the previous release is still carried over.
    assert str(data) in profile["readOnlyPaths"]
    assert str(old / ".venv/bin/server") in capsys.readouterr().err


def test_empty_registry_without_profiles_header(tmp_path):
    registry = tmp_path / "profiles.toml"
    registry.write_text("")
    assert read_profiles(registry) == {}
    registry.write_text('[profiles.example]\ncommand = ["server"]\n')
    registry.write_bytes(registration.without_profile(registry, "example"))
    assert read_profiles(registry) == {}


def test_root_discovery_uses_service_account(monkeypatch):
    monkeypatch.setattr(mcp.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mcp.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=123))
    monkeypatch.setattr(mcp.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=456))
    assert mcp.discovery_identity() == {"user": 123, "group": 456, "extra_groups": []}
    assert mcp.discovery_identity(development=True) is None
    monkeypatch.setattr(mcp.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=0))
    with pytest.raises(Diagnostic, match="MCP_LAUNCH_FAILED"):
        mcp.discovery_identity()
