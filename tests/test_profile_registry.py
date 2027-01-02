"""Profile registry discovery and migration use only synthetic files."""

import json
import os
from pathlib import Path
import tomllib
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from orcheo import cli, deploy, doctor, mcp, profile_store, server_registration
from orcheo.core import Diagnostic


def test_add_with_explicit_service_url_uses_system_registry(tmp_path, monkeypatch):
    system = tmp_path / "system"
    system.mkdir()
    registry = system / "profiles.json"
    registry.write_text('{"profiles":{"production":{}}}')
    dev = tmp_path / ".orcheo-dev" / "profiles.json"
    dev.parent.mkdir()
    dev.write_text('{"profiles":{"development":{}}}')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(profile_store, "SYSTEM_PROFILE_DIRECTORY", system)
    monkeypatch.setattr(server_registration, "development_host_directory",
                        lambda: pytest.fail("Unexpected development lookup"))
    monkeypatch.delenv("ORCHEO_PROFILES", raising=False)
    monkeypatch.setenv("ORCHEO_URL", "https://production.example.test")
    args = SimpleNamespace(development=False)
    server_registration.configure_add_environment(args)
    assert os.environ["ORCHEO_PROFILES"] == str(registry)
    assert not args.development


def test_add_explicit_registry_wins_for_remote_service(tmp_path, monkeypatch):
    registry = tmp_path / "custom.toml"
    monkeypatch.setenv("ORCHEO_PROFILES", str(registry))
    monkeypatch.setenv("ORCHEO_URL", "https://production.example.test")
    monkeypatch.setattr(server_registration, "development_host_directory",
                        lambda: pytest.fail("Unexpected development lookup"))
    args = SimpleNamespace(development=False)
    server_registration.configure_add_environment(args)
    assert os.environ["ORCHEO_PROFILES"] == str(registry)
    assert not args.development


def test_add_rejects_inline_toml_before_side_effects(tmp_path, monkeypatch):
    source, registry = tmp_path / "source.toml", tmp_path / "registry.toml"
    original = 'profiles = { old = { command = ["old"] } }\n'
    source.write_text(original)
    profile_store.migrate_profiles(source, registry)
    monkeypatch.setenv("ORCHEO_PROFILES", str(registry))
    monkeypatch.setattr(server_registration, "prepare_source",
                        lambda *a: pytest.fail("Unexpected source installation"))
    with pytest.raises(Diagnostic, match="SERVER_REGISTRATION_INVALID") as exc:
        server_registration.register_server(SimpleNamespace(name="new", replace=False),
                                          lambda *a: pytest.fail("Unexpected API call"))
    assert "separate [profiles.NAME]" in exc.value.data["reason"]
    assert registry.read_text() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["registry.toml", "source.toml"]


def test_save_profile_extends_table_without_changing_other_settings(tmp_path):
    registry = tmp_path / "registry.toml"
    original = '# Keep comments\nsetting = "kept"\n[profiles.old]\ncommand = ["old"]\n'
    registry.write_text(original)
    server_registration.save_profile(registry, "new", {"command": ["new"]})
    assert registry.read_text().startswith(original)
    assert tomllib.loads(registry.read_text()) == {
        "setting": "kept", "profiles": {"old": {"command": ["old"]}, "new": {"command": ["new"]}}
    }


def test_add_to_empty_toml_registry(tmp_path):
    registry = tmp_path / "profiles.toml"
    registry.write_text("# Empty registry\n")
    assert profile_store.read_profiles(registry) == {}
    server_registration.save_profile(registry, "new", {"command": ["new"]})
    assert profile_store.read_profiles(registry) == {"new": {"command": ["new"]}}
    registry.write_bytes(server_registration.without_profile(registry, "new"))
    assert profile_store.read_profiles(registry) == {}


def test_discovery_prefers_explicit_then_canonical_then_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(profile_store, "SYSTEM_PROFILE_DIRECTORY", tmp_path)
    monkeypatch.delenv("ORCHEO_PROFILES", raising=False)
    assert profile_store.configured_profile_path() is None
    legacy = tmp_path / "profiles.json"
    legacy.write_text('{"profiles":{"legacy":{"command":["legacy"]}}}')
    assert profile_store.configured_profile_path() == str(legacy)
    canonical = tmp_path / "profiles.toml"
    canonical.write_text('[profiles.canonical]\ncommand = ["canonical"]\n')
    assert profile_store.configured_profile_path() == str(canonical)
    override = tmp_path / "custom.json"
    monkeypatch.setenv("ORCHEO_PROFILES", str(override))
    assert profile_store.require_profile_path() == str(override)
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        profile_store.read_profiles(override)


@pytest.mark.parametrize("selection", ["canonical", "legacy", "explicit", "development"])
def test_service_startup_uses_discovered_registry(tmp_path, monkeypatch, selection):
    system = tmp_path / "system"
    system.mkdir()
    canonical = system / "profiles.toml"
    legacy = system / "profiles.json"
    override = tmp_path / "custom.json"
    development = tmp_path / "dev.toml"
    canonical.write_text('[profiles.canonical]\ncommand = ["canonical"]\n')
    legacy.write_text('{"profiles":{"legacy":{"command":["legacy"]}}}')
    override.write_text('{"profiles":{"explicit":{"command":["explicit"]}}}')
    development.write_text('[profiles.development]\ncommand = ["development"]\n')
    monkeypatch.setattr(profile_store, "SYSTEM_PROFILE_DIRECTORY", system)
    monkeypatch.setattr(profile_store, "development_profile_path", lambda: str(development))
    monkeypatch.setattr("orcheo.remotes.configured_clients", lambda env: ())
    monkeypatch.delenv("ORCHEO_PROFILES", raising=False)
    monkeypatch.setenv("ORCHEO_DSN", "synthetic-unused")
    monkeypatch.setenv("ORCHEO_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ORCHEO_PAYLOAD_KEY", Fernet.generate_key().decode())
    if selection == "legacy":
        canonical.unlink()
    if selection == "explicit":
        monkeypatch.setenv("ORCHEO_PROFILES", str(override))
    service = cli.local_service(development=selection in ("explicit", "development"))
    assert isinstance(service.profiles, profile_store.ProfileStore)
    assert dict(service.profiles) == {selection: {"command": [selection]}}


def test_service_startup_rejects_missing_explicit_registry(tmp_path, monkeypatch):
    (tmp_path / "profiles.toml").write_text('[profiles.canonical]\ncommand = ["canonical"]\n')
    monkeypatch.setattr(profile_store, "SYSTEM_PROFILE_DIRECTORY", tmp_path)
    monkeypatch.setenv("ORCHEO_PROFILES", str(tmp_path / "missing.json"))
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        cli.local_service()


@pytest.mark.parametrize("selection", ["development", "system", "explicit"])
def test_discovery_uses_selected_registry(tmp_path, monkeypatch, selection):
    system = tmp_path / "system"
    system.mkdir()
    dev = tmp_path / "dev.toml"
    explicit = tmp_path / "explicit.json"
    (system / "profiles.toml").write_text('[profiles.sample]\npackage = "system"\n')
    dev.write_text('[profiles.sample]\npackage = "development"\n')
    explicit.write_text('{"profiles":{"sample":{"package":"explicit"}}}')
    monkeypatch.setattr(profile_store, "SYSTEM_PROFILE_DIRECTORY", system)
    monkeypatch.setattr(profile_store, "development_profile_path", lambda: str(dev))
    monkeypatch.delenv("ORCHEO_PROFILES", raising=False)
    if selection == "explicit":
        monkeypatch.setenv("ORCHEO_PROFILES", str(explicit))
    seen = []
    monkeypatch.setattr(mcp, "build_digest", lambda profile: "synthetic-build")
    def launch(profile, binding, **kwargs):
        seen.append((profile["package"], kwargs["development"]))
        return [], {}
    monkeypatch.setattr(mcp, "launch", launch)
    monkeypatch.setattr(mcp, "discovery_identity", lambda **kw: None)
    monkeypatch.setattr(mcp, "verify_production_tools", lambda *a, **kw: None)
    class Session:
        schemas = {}
        notifications = []
        def __init__(self, *a, **kw): pass
        def verify(self, *a): pass
        def close(self): pass
    monkeypatch.setattr(mcp, "StdioSession", Session)
    args = cli.parser().parse_args(["servers", "discover", "sample"] +
                                   ([] if selection == "system" else ["--development"]))
    cli.command(args)
    assert seen == [(selection, selection != "system")]


def test_doctor_uses_canonical_registry_and_explicit_override(tmp_path, monkeypatch):
    (tmp_path / "profiles.toml").write_text('[profiles.canonical]\ncommand = ["example"]\n')
    (tmp_path / "profiles.json").write_text('{"profiles":{"legacy":{}}}')
    monkeypatch.setattr(profile_store, "SYSTEM_PROFILE_DIRECTORY", tmp_path)
    report = doctor.Report()
    assert set(doctor.load_profiles(report, {})) == {"canonical"}
    assert report.checks[0]["detail"]["path"] == str(tmp_path / "profiles.toml")
    report = doctor.Report()
    assert set(doctor.load_profiles(report, {"ORCHEO_PROFILES": str(tmp_path / "profiles.json")})) == {"legacy"}
    assert doctor.load_profiles(doctor.Report(), {"ORCHEO_PROFILES": str(tmp_path / "missing")}) is None


def test_development_discovery_prefers_current_checkout(tmp_path, monkeypatch):
    checkout, installation, system = (tmp_path / name for name in ("checkout", "installation", "system"))
    for root in (checkout, installation):
        registry = root / ".orcheo-dev" / "profiles.toml"
        registry.parent.mkdir(parents=True)
        registry.write_text('[profiles.sample]\npackage = "' + root.name + '"\n')
    system.mkdir()
    (system / "profiles.toml").write_text('[profiles.sample]\npackage = "system"\n')
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(profile_store, "__file__", str(installation / "src/orcheo/profile_store.py"))
    monkeypatch.setattr(profile_store, "SYSTEM_PROFILE_DIRECTORY", system)
    monkeypatch.delenv("ORCHEO_PROFILES", raising=False)
    assert profile_store.configured_profile_path(development=True) == str(checkout / ".orcheo-dev/profiles.toml")
    assert profile_store.configured_profile_path() == str(system / "profiles.toml")
    legacy = checkout / ".orcheo-dev/profiles.json"
    (checkout / ".orcheo-dev/profiles.toml").unlink()
    legacy.write_text('{"profiles":{}}')
    assert profile_store.configured_profile_path(development=True) == str(legacy)
    override = tmp_path / "override.json"
    monkeypatch.setenv("ORCHEO_PROFILES", str(override))
    assert profile_store.configured_profile_path(development=True) == str(override)
    monkeypatch.delenv("ORCHEO_PROFILES")
    monkeypatch.chdir(system)
    assert profile_store.configured_profile_path(development=True) == str(installation / ".orcheo-dev/profiles.toml")


@pytest.mark.parametrize("failure", ["stat", "read"])
def test_doctor_reports_registry_permission_hint(tmp_path, monkeypatch, failure):
    registry = tmp_path / "profiles.toml"
    registry.write_text("[profiles]\n")
    monkeypatch.setattr(profile_store, "SYSTEM_PROFILE_DIRECTORY", tmp_path)
    operation = "stat" if failure == "stat" else "read_bytes"
    original = getattr(Path, operation)

    def denied(path, *args, **kwargs):
        if path == registry:
            raise PermissionError
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, operation, denied)
    report = doctor.Report()
    assert doctor.load_profiles(report, {}) is None
    assert report.checks[0]["code"] == "INVALID_CONFIG"
    assert "access" in report.checks[0]["hint"]


@pytest.mark.parametrize("suffix", [".json", ".toml"])
def test_profile_store_reads_both_formats(tmp_path, suffix):
    source = tmp_path / ("profiles" + suffix)
    profiles = {"one": {"command": ["/bin/example"], "timeout": 12}}
    if suffix == ".json":
        source.write_text(json.dumps({"profiles": profiles}))
    else:
        source.write_text(profile_store.profiles_toml(profiles))
    store = profile_store.ProfileStore(source, profile_store.read_profiles(source))
    assert store.get("one") == profiles["one"]
    assert store.get("missing") is None


def test_migration_preserves_profiles_and_settings(tmp_path):
    source, destination = tmp_path / "profiles.json", tmp_path / "profiles.toml"
    config = {"profiles": {"one": {"command": ["server", "a\nb"], "cases": [{"x": True}]}},
              "other": {"setting": "value"}}
    original = json.dumps(config).encode()
    source.write_bytes(original)
    profile_store.migrate_profiles(source, destination)
    assert source.read_bytes() == original
    assert tomllib.loads(destination.read_text()) == config
    assert destination.stat().st_mode & 0o777 == 0o600
    with pytest.raises(Diagnostic) as exc:
        profile_store.migrate_profiles(source, destination)
    assert "already exists" in exc.value.data["hint"]
    assert tomllib.loads(destination.read_text()) == config


def test_migration_copies_toml_verbatim(tmp_path):
    source, destination = tmp_path / "source.toml", tmp_path / "copy.toml"
    original = '# Keep comments\n[profiles.one]\ncommand = ["server"]\n'
    source.write_text(original)
    profile_store.migrate_profiles(source, destination)
    assert destination.read_text() == original


@pytest.mark.parametrize("original", [b"", b" \n# Empty registry\n"])
def test_migration_copies_empty_toml_registry(tmp_path, original):
    source, destination = tmp_path / "source.toml", tmp_path / "copy.toml"
    source.write_bytes(original)
    assert profile_store.read_profiles(source) == {}
    profile_store.migrate_profiles(source, destination)
    assert source.read_bytes() == destination.read_bytes() == original
    assert profile_store.read_profiles(destination) == {}
    assert destination.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("content", ["other = 1\n", "profiles = []\n", "[profiles\n"])
def test_migration_rejects_invalid_toml_registry(tmp_path, content):
    source, destination = tmp_path / "source.toml", tmp_path / "copy.toml"
    source.write_text(content)
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        profile_store.read_profiles(source)
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        profile_store.migrate_profiles(source, destination)
    assert source.read_text() == content
    assert not destination.exists()


@pytest.mark.parametrize("suffix, content", [
    (".toml", "[profiles]\ninvalid = 42\n"),
    (".toml", '[profiles]\nvalid = {}\ninvalid = ["example"]\n'),
    (".json", '{"profiles":{"valid":{},"invalid":false}}'),
    (".json", '{"profiles":{"invalid":null}}'),
])
def test_registry_validates_each_profile_before_read_or_migration(tmp_path, suffix, content):
    source, destination = tmp_path / ("source" + suffix), tmp_path / "copy.toml"
    source.write_text(content)
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        profile_store.read_profiles(source)
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        profile_store.migrate_profiles(source, destination)
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        profile_store.ProfileStore(source, {}).get("invalid")
    report = doctor.Report()
    assert doctor.load_profiles(report, {"ORCHEO_PROFILES": str(source)}) is None
    assert report.checks[0]["code"] == "INVALID_CONFIG"
    assert source.read_text() == content
    assert not destination.exists()


def test_empty_profile_tables_are_valid(tmp_path):
    source, destination = tmp_path / "source.toml", tmp_path / "copy.toml"
    source.write_text("[profiles.empty]\n")
    assert profile_store.read_profiles(source) == {"empty": {}}
    profile_store.migrate_profiles(source, destination)
    assert profile_store.read_profiles(destination) == {"empty": {}}


@pytest.mark.parametrize("content", [
    '{"profiles":{"one":{"value":null}}}',
    '{"profiles":{},"profiles":{}}',
    '{"profiles":[]}',
    '{',
])
def test_invalid_migration_does_not_publish(tmp_path, content):
    source, destination = tmp_path / "source.json", tmp_path / "copy.toml"
    source.write_text(content)
    with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
        profile_store.migrate_profiles(source, destination)
    assert source.read_text() == content
    assert not destination.exists()


def test_migration_rejects_non_registry_and_symlink(tmp_path):
    source = tmp_path / "source.json"
    source.write_text('{"profiles":{}}')
    link = tmp_path / "link.json"
    link.symlink_to(source)
    for candidate in (tmp_path / "settings.env", link):
        with pytest.raises(Diagnostic, match="INVALID_CONFIG"):
            profile_store.migrate_profiles(candidate, tmp_path / "copy.toml")
    assert not (tmp_path / "copy.toml").exists()


def test_read_and_write_permission_errors_are_actionable(tmp_path, monkeypatch):
    path = tmp_path / "profiles.toml"
    path.write_text("[profiles]\\n")

    def denied(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(Diagnostic) as exc:
        profile_store.read_profiles(path)
    assert "read access" in exc.value.data["hint"]
    monkeypatch.setattr("builtins.open", denied)
    with pytest.raises(Diagnostic) as exc:
        server_registration.save_profile(path, "one", {})
    assert "write access" in exc.value.data["reason"]


def test_add_rejects_unwritable_registry_directory_before_side_effects(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.toml"
    registry.write_text("[profiles]\n")
    # A writable existing lock does not establish that the parent is writable.
    lock = tmp_path / "profiles.toml.lock"
    lock.touch()
    monkeypatch.setenv("ORCHEO_PROFILES", str(registry))

    def denied(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(server_registration.tempfile, "TemporaryFile", denied)
    monkeypatch.setattr(server_registration, "prepare_source",
                        lambda *a: pytest.fail("Unexpected source installation"))
    with pytest.raises(Diagnostic, match="SERVER_REGISTRATION_INVALID") as exc:
        server_registration.register_server(SimpleNamespace(name="new", replace=False),
                                           lambda *a: pytest.fail("Unexpected API call"))
    assert "write access to ORCHEO_PROFILES and its directory" in exc.value.data["reason"]
    assert registry.read_text() == "[profiles]\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["profiles.toml", "profiles.toml.lock"]


@pytest.mark.parametrize("failure", ["directory", "ownership", "replace", None])
def test_remove_prepares_registry_before_removing_connection(tmp_path, monkeypatch, failure):
    from unittest.mock import MagicMock

    registry = tmp_path / "profiles.toml"
    original = '[profiles.sample]\ncommand = ["synthetic"]\n'
    registry.write_text(original)
    (tmp_path / "profiles.toml.lock").touch()
    monkeypatch.setenv("ORCHEO_PROFILES", str(registry))
    monkeypatch.setenv("ORCHEO_TOKEN", "synthetic-token")
    service = MagicMock()
    connection = service.storage.connect.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = [{"workspace_id": "demo", "id": "conn_one"}]
    connection.execute.return_value.fetchone.return_value = None
    service.remotes.remove.return_value = {"impactDigest": "synthetic"}
    monkeypatch.setattr(cli, "local_service", lambda *a, **kw: service)

    def denied(*args, **kwargs):
        raise PermissionError

    if failure == "directory":
        monkeypatch.setattr(server_registration.tempfile, "NamedTemporaryFile", denied)
    elif failure == "ownership":
        original_fstat = os.fstat

        def different_owner(fd):
            info = original_fstat(fd)
            fields = list(info)
            fields[4] += 1
            return os.stat_result(fields)

        monkeypatch.setattr(server_registration.os, "fstat", different_owner)
        monkeypatch.setattr(server_registration.os, "fchown", denied)
    elif failure == "replace":
        monkeypatch.setattr(server_registration.os, "replace", denied)
    args = SimpleNamespace(name="sample", workspace="demo", connection_id=None,
                           keep_profile=False, development=True, dry_run=False,
                           yes=True, accept_impact=None)
    if failure is None:
        result = server_registration.remove_server(args)
        assert result["removed"] and result["restartServices"]
        assert profile_store.read_profiles(registry) == {}
        assert service.remotes.remove.call_count == 2
        return
    code = "SERVER_REGISTRATION_INCOMPLETE" if failure == "replace" else "SERVER_REGISTRATION_INVALID"
    with pytest.raises(Diagnostic, match=code) as exc:
        server_registration.remove_server(args)
    detail = "hint" if failure == "replace" else "reason"
    assert "write access to ORCHEO_PROFILES and its directory" in exc.value.data[detail]
    assert service.remotes.remove.call_count == (2 if failure == "replace" else 1)
    service.remotes.remove.assert_any_call("synthetic-token", "conn_one", dry_run=True, host_local=True)
    assert registry.read_text() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["profiles.toml", "profiles.toml.lock"]


def test_add_reports_recovery_directory_permission_failure(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.toml"
    registry.write_text("[profiles]\n")
    monkeypatch.setenv("ORCHEO_PROFILES", str(registry))
    monkeypatch.setattr(server_registration, "prepare_source", lambda _: None)
    monkeypatch.setattr(server_registration, "trust_definition", lambda *a: None)
    monkeypatch.setattr(server_registration.server_definition, "locate", lambda _: None)
    monkeypatch.setattr(server_registration, "absolute_command", lambda command: command)
    monkeypatch.setattr(server_registration, "make_profile", lambda _: {
        "schemaOnly": True, "command": ["synthetic"], "readOnlyPaths": []})
    monkeypatch.setattr(server_registration, "discover", lambda *a: {
        "read": {"schema": {"type": "object"}, "output": {}, "fingerprint": "synthetic"}})
    monkeypatch.setattr(server_registration, "build_digest", lambda _: "synthetic")
    monkeypatch.setattr(server_registration, "worker_unit", lambda *a: None)
    monkeypatch.setattr(server_registration, "ask", lambda _: "y")

    def denied(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(server_registration.tempfile, "mkdtemp", denied)
    status = {"permissions": ["administer"], "verified": True, "paused": False,
              "sharedWorkspaces": False, "workspace": "synthetic"}

    def api(method, route, *args, **kwargs):
        assert method == "GET"
        return {"/workspace": status, "/packages": {"manifests": []},
                "/connections/new-id": {"id": "synthetic-id"}}[route]

    args = SimpleNamespace(name="new", replace=False, preview=False, development=False,
                           server_command=["synthetic"], review=None,
                           use_definition_verification=False, secret_id=None, network=False,
                           worker_unit=None)
    with pytest.raises(Diagnostic, match="SERVER_REGISTRATION_INVALID") as exc:
        server_registration.register_server(args, api)
    assert "write access to ORCHEO_PROFILES and its directory" in exc.value.data["reason"]
    assert registry.read_text() == "[profiles]\n"


def test_migration_permission_failure_does_not_publish(tmp_path, monkeypatch):
    source, destination = tmp_path / "source.json", tmp_path / "copy.toml"
    source.write_text('{"profiles":{}}')

    def denied(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(profile_store.os, "link", denied)
    with pytest.raises(Diagnostic) as exc:
        profile_store.migrate_profiles(source, destination)
    assert "write access" in exc.value.data["hint"]
    assert not destination.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["source.json"]


def test_installer_fresh_and_existing_registry(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.toml"
    monkeypatch.setattr(deploy, "PROFILES", registry)
    monkeypatch.setattr(deploy, "root_controlled_directory", lambda _: True)
    monkeypatch.setattr(deploy.os, "fchown", lambda *args: None)
    original_lstat = Path.lstat

    def root_owned(path):
        fields = list(original_lstat(path))
        fields[4] = 0
        fields[5] = os.getgid()
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "lstat", root_owned)
    deploy.initialize_profiles(os.getgid())
    assert tomllib.loads(registry.read_text()) == {"profiles": {}}
    registry.write_text('[profiles.kept]\ncommand = ["kept"]\n')
    registry.with_suffix(".json").write_text('{"profiles":{"other":{}}}')
    deploy.initialize_profiles(os.getgid())
    assert profile_store.read_profiles(registry)["kept"]["command"] == ["kept"]


def test_installer_preserves_legacy_registry_settings(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.toml"
    legacy = registry.with_suffix(".json")
    config = {"profiles": {"one": {"command": ["one"]}}, "other": "kept"}
    legacy.write_text(json.dumps(config))
    monkeypatch.setattr(deploy, "PROFILES", registry)
    monkeypatch.setattr(deploy, "root_controlled_directory", lambda _: True)
    monkeypatch.setattr(deploy.os, "fchown", lambda *args: None)
    original_lstat = Path.lstat

    def root_owned(path):
        fields = list(original_lstat(path))
        fields[4] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "lstat", root_owned)
    deploy.initialize_profiles(os.getgid())
    assert tomllib.loads(registry.read_text()) == config
    assert json.loads(legacy.read_text()) == config
