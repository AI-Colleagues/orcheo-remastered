"""Host profile removal keeps unrelated configuration intact."""

import json
import os
import tomllib
from types import SimpleNamespace

import pytest

from orcheo.core import Diagnostic
from orcheo.profile_store import read_profiles
from orcheo.server_registration import configure_add_environment, load_host_environment, without_profile


def test_remove_json_profile(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({"profiles": {"one": {"command": ["one"]}, "two": {"command": ["two"]}}}))
    edited = json.loads(without_profile(path, "one"))
    assert edited == {"profiles": {"two": {"command": ["two"]}}}
    assert "one" in json.loads(path.read_text())["profiles"]


def test_remove_toml_profile_with_nested_tables(tmp_path):
    path = tmp_path / "profiles.toml"
    path.write_text('# Host profiles\n[profiles.one]\ncommand = ["one"]\n'
                    '[[profiles.one.cases]]\nvalue = 1\n'
                    '[profiles.two]\ncommand = ["two"]\n')
    edited = without_profile(path, "one").decode()
    assert "# Host profiles" in edited
    assert tomllib.loads(edited) == {"profiles": {"two": {"command": ["two"]}}}


def test_remove_last_toml_profile_preserves_top_level_settings(tmp_path):
    path = tmp_path / "profiles.toml"
    path.write_text('# Host settings\nsetting = "kept"\n[profiles.one]\ncommand = ["one"]\n')
    path.write_bytes(without_profile(path, "one"))
    assert "# Host settings" in path.read_text()
    assert tomllib.loads(path.read_text()) == {"setting": "kept", "profiles": {}}
    assert read_profiles(path) == {}


def test_refuse_unsafe_toml_edit(tmp_path):
    path = tmp_path / "profiles.toml"
    path.write_text('profiles = { one = { command = ["one"] }, two = { command = ["two"] } }\n')
    with pytest.raises(Diagnostic, match="SERVER_REGISTRATION_INVALID"):
        without_profile(path, "one")


def test_host_environment_loads_postgres_password_without_overriding(tmp_path, monkeypatch):
    path = tmp_path / "service.env"
    path.write_text("PGPASSWORD='file password'\nPGPASSFILE=/tmp/example\n")
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.setenv("PGPASSFILE", "/tmp/existing")
    monkeypatch.setenv("ORCHEO_PROFILES", "/tmp/example-profiles")
    load_host_environment(SimpleNamespace(env_file=str(path), development=False))
    assert os.environ["PGPASSWORD"] == "file password"
    assert os.environ["PGPASSFILE"] == "/tmp/existing"


def test_host_environment_detects_development_checkout(tmp_path, monkeypatch):
    registry = tmp_path / ".orcheo-dev" / "profiles.toml"
    registry.parent.mkdir()
    registry.write_text("[profiles]\n")
    (tmp_path / ".env").write_text("ORCHEO_DSN=postgresql://localhost/dev\nPGPASSWORD=test\n")
    monkeypatch.chdir(tmp_path)
    for key in ("ORCHEO_DSN", "ORCHEO_PROFILES", "PGPASSWORD"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key, raising=False)
    args = SimpleNamespace(env_file=None, development=False)
    load_host_environment(args)
    assert args.development
    assert os.environ["ORCHEO_PROFILES"] == str(registry)
    assert os.environ["PGPASSWORD"] == "test"


def test_host_environment_respects_explicit_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHEO_DSN", "postgresql://host/prod")
    monkeypatch.setenv("ORCHEO_PROFILES", "/etc/example/profiles.toml")
    monkeypatch.setattr("orcheo.server_registration.development_host_directory",
                        lambda: pytest.fail("Unexpected development lookup"))
    args = SimpleNamespace(env_file=None, development=False)
    load_host_environment(args)
    assert not args.development
    assert os.environ["ORCHEO_PROFILES"] == "/etc/example/profiles.toml"


@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:5230", True),
    ("https://orcheo.example.com", False),
])
def test_add_selects_development_only_for_local_checkout(tmp_path, monkeypatch, url, expected):
    for key in ("ORCHEO_DSN", "ORCHEO_PROFILES", "ORCHEO_URL"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    monkeypatch.setattr("orcheo.server_registration.development_host_directory", lambda: tmp_path)

    def configure(root):
        assert root == tmp_path
        monkeypatch.setenv("ORCHEO_PROFILES", str(tmp_path / ".orcheo-dev" / "profiles.toml"))
        monkeypatch.setenv("ORCHEO_URL", url)

    monkeypatch.setattr("orcheo.profile_store.configure_registration_environment", configure)
    args = SimpleNamespace(development=False)
    configure_add_environment(args)
    assert args.development is expected


def test_add_keeps_explicit_host_confined(monkeypatch):
    monkeypatch.setenv("ORCHEO_PROFILES", "/etc/orcheo/profiles.toml")
    monkeypatch.setattr("orcheo.server_registration.development_host_directory",
                        lambda: pytest.fail("Unexpected development lookup"))
    monkeypatch.setattr("orcheo.profile_store.configure_registration_environment", lambda root: None)
    args = SimpleNamespace(development=False)
    configure_add_environment(args)
    assert not args.development
