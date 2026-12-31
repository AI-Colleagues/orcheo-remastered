"""Synthetic coverage for legacy package resolution alongside built-ins."""

import pytest

from orcheo import bundled
from orcheo.catalog import Catalog
from orcheo.core import Diagnostic, digest
from orcheo.service import Service


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class LegacyStore:
    def __init__(self, manifest):
        self.manifest = manifest

    def execute(self, query, params=()):
        if "SELECT manifest FROM packages WHERE manifest" in query:
            return Rows([{"manifest": self.manifest}])
        if "SELECT package,version FROM recommendations" in query:
            return Rows([{"package": self.manifest["package"],
                          "version": self.manifest["version"]}])
        if "SELECT manifest FROM packages WHERE package" in query:
            return Rows([{"manifest": self.manifest}] if params[1] == self.manifest["version"] else [])
        return Rows([])


@pytest.mark.parametrize("package", ["filesystem", "inference"])
@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_legacy_recommendation_and_builtin_contract_are_separate(monkeypatch, package, version):
    fingerprint = "a" * 64
    manifest = {"package": package, "version": version, "tools": {
        "legacy_only": {"effect": "write", "upstreamFingerprint": fingerprint}
    }}
    binding = {"id": "legacy", "package": package, "profile": "local",
               "policyVersion": "1", "allowedTools": [package + ".legacy_only"],
               "contracts": {package + ".legacy_only": fingerprint}}
    service = Service.__new__(Service)
    service.workspace = "synthetic"
    monkeypatch.setattr(service, "aliases", lambda conn: {"legacy": "legacy",
                        "builtin": bundled.connection_id(package)})
    monkeypatch.setattr(service, "connection", lambda conn, id:
                        binding if id == "legacy" else bundled.connection_for(package))
    store = LegacyStore(manifest)
    catalog = service.catalog(store, remote=False)
    pin = service.pin_for(store, catalog, {"tool": package + ".legacy_only", "connection": "legacy"})
    assert pin["version"] == version
    assert pin["manifestDigest"] == digest(manifest)
    assert catalog.resolve(package + ".legacy_only", version, pin["manifestDigest"])[0] == manifest
    builtin = bundled.connection_for(package)
    tool = builtin["allowedTools"][0]
    pin = service.pin_for(store, catalog, {"tool": tool, "connection": "builtin"})
    assert pin["version"] == bundled.version(package)
    assert pin["manifestDigest"] != digest(manifest)


def test_builtin_connection_rejects_mismatched_package(monkeypatch):
    service = Service.__new__(Service)
    monkeypatch.setattr(service, "aliases", lambda conn: {"files": "builtin_filesystem"})
    monkeypatch.setattr(service, "connection", lambda conn, id: bundled.connection_for("filesystem"))
    with pytest.raises(Diagnostic, match="TOOL_NOT_PERMITTED"):
        service.pin_for(None, None, {"tool": "other.tool", "connection": "files"})


def test_contract_checks_exclude_shipped_manifest_for_local_connection():
    from orcheo.compatibility import binding_contracts

    manifest = {"package": "filesystem", "version": "1.0.0", "tools": {
        "write_file": {"effect": "write", "upstreamFingerprint": "a" * 64}
    }}
    service = Service.__new__(Service)
    service.workspace = "synthetic"
    catalog = service.catalog(LegacyStore(manifest), remote=False)
    matches = binding_contracts(catalog, "filesystem.write_file", "a" * 64)
    assert [item[0] for item in matches] == [manifest]


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_discovery_keeps_builtin_and_exposes_legacy_variants(version):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from orcheo.api import _packages

    legacy = {"package": "inference", "version": version, "tools": {
        "legacy_only": {"summary": "Legacy tool", "effect": "write",
                        "upstreamFingerprint": "a" * 64},
        "classify": {"summary": "Historical classification", "effect": "write",
                     "upstreamFingerprint": "b" * 64},
    }}
    service = Service.__new__(Service)
    service.workspace = "synthetic"
    catalog = service.catalog(LegacyStore(legacy), remote=False)
    assert catalog.show("inference.classify")["version"] == bundled.version("inference")
    assert catalog.search("inference.classify")[0]["tool"] == "inference.classify"
    assert catalog.local_recommended["inference"] == version
    fake = SimpleNamespace(
        storage=SimpleNamespace(transaction=lambda: nullcontext((None, None, None))),
        authorize=lambda *args: None,
        catalog=lambda conn: catalog,
    )
    result = _packages(SimpleNamespace(service=fake, token="synthetic"))
    assert legacy in result["manifests"]
    restored = Catalog(result["manifests"], result["recommended"])
    assert restored.show("inference.classify")["manifestDigest"] == catalog.show(
        "inference.classify"
    )["manifestDigest"]
    assert restored.resolve("inference.legacy_only", version, digest(legacy))[0] == legacy

    # Exercise the same entry points used by MCP and the CLI, after exporting
    # and reloading the workspace snapshot.
    from orcheo import cli, mcp_server

    server = SimpleNamespace(catalog=lambda: restored)
    matches = mcp_server.search_nodes(server, {"query": "inference legacy_only"}, None)["matches"]
    assert len(matches) == 1
    selector = matches[0]["manifestDigest"]
    assert selector == digest(legacy)
    shown = mcp_server.show_node(server, {"tool": "inference.legacy_only", "manifest_digest": selector}, None)
    assert shown["version"] == version and shown["manifestDigest"] == selector
    assert mcp_server.show_node(server, {"tool": "inference.classify"}, None)["version"] == "1.0.0"
    both = mcp_server.search_nodes(server, {"query": "inference.classify"}, None)["matches"]
    assert {m["manifestDigest"] for m in both} == {
        digest(legacy), restored.show("inference.classify")["manifestDigest"]
    }
    assert mcp_server.show_node(server, {"tool": "inference.classify", "manifest_digest": selector}, None)["summary"] == "Historical classification"
    args = cli.parser().parse_args(["nodes", "show", "inference.legacy_only", "--manifest-digest", selector])
    from unittest.mock import patch
    with patch.object(cli, "workspace_catalog", return_value=restored):
        assert cli.command(args)[0] == shown
    with pytest.raises(Diagnostic, match="UNKNOWN_TOOL"):
        restored.show("filesystem.legacy_only", manifest_digest=selector)
    with pytest.raises(Diagnostic, match="UNKNOWN_TOOL"):
        restored.show("inference.legacy_only", "9.0.0", selector)


def test_doctor_reports_preserved_local_collision(monkeypatch):
    from orcheo import doctor

    legacy = {"package": "inference", "version": "1.0.0", "tools": {}}

    class Store:
        def execute(self, query, params=()):
            if "SELECT package, version, manifest FROM packages" in query:
                return Rows([legacy | {"manifest": legacy}])
            return Rows([])

    monkeypatch.setattr(doctor, "remote_statuses", lambda *args: {})
    report = doctor.Report()
    doctor.check_connections(report, {}, None, Store(), "synthetic")
    warning = next(c for c in report.checks if c.get("code") == "PACKAGE_NAME_IN_USE")
    assert warning["status"] == "warn"
    assert "retain this registered contract" in warning["hint"]
    assert "If migrating" in warning["hint"]


@pytest.mark.parametrize("package,tool", [("filesystem", "write_file"), ("inference", "classify")])
@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_search_exposes_legacy_filesystem_and_inference(package, tool, version):
    legacy = {"package": package, "version": version, "tools": {
        tool: {"summary": "Historical contract", "effect": "write"},
        "legacy_only": {"summary": "Historical tool", "effect": "write"},
    }}
    service = Service.__new__(Service)
    service.workspace = "synthetic"
    catalog = service.catalog(LegacyStore(legacy), remote=False)
    matches = catalog.search(f"{package}.{tool}")
    assert matches[0]["manifestDigest"] == catalog.show(f"{package}.{tool}")["manifestDigest"]
    assert digest(legacy) in {match["manifestDigest"] for match in matches}
    assert catalog.search(f"{package}.legacy_only")[0]["manifestDigest"] == digest(legacy)


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_browser_search_follows_recommended_alias_owner(version):
    legacy = {"package": "browser", "version": version, "tools": {
        "legacy_only": {"summary": "Historical tool", "effect": "write"},
    }}
    service = Service.__new__(Service)
    service.workspace = "synthetic"
    catalog = service.catalog(LegacyStore(legacy), remote=False)
    remote = {"package": "browser", "version": "remote-1", "kind": "remote", "tools": {
        "get_issue": {"summary": "Remote issue", "effect": "read"},
    }}
    catalog.register(remote)
    catalog.recommended["browser"] = remote["version"]
    assert [match["tool"] for match in catalog.search("browser")] == ["browser.get_issue"]
    assert catalog.resolve("browser.legacy_only", version, digest(legacy))[0] == legacy


@pytest.mark.parametrize("name,tool", [("inference", "classify"), ("filesystem", "write_file"),
                                      ("browser", "read_pages")])
@pytest.mark.parametrize("remote_package", ["same", "other"])
def test_remote_reserved_alias_hides_builtin_until_renamed(name, tool, remote_package):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from orcheo.api import _packages
    from orcheo.remotes import Remotes

    package = name if remote_package == "same" else "other"
    remote = {"package": package, "version": "remote-123", "kind": "remote", "tools": {
        "get_issue": {"summary": "Get issue", "effect": "read"}
    }}
    legacy = {"package": name, "version": "1.0.0", "tools": {
        "legacy_only": {"summary": "Legacy tool", "effect": "write"}
    }}

    class Store:
        alias = name

        def execute(self, query, params=()):
            if "SELECT manifest FROM packages WHERE manifest" in query:
                return Rows([{"manifest": legacy}])
            if "SELECT alias,connection_id FROM aliases" in query:
                return Rows([{"alias": self.alias, "connection_id": "remote-1"}])
            if "FROM remote_snapshots s JOIN connections c" in query:
                return Rows([{"connection_id": "remote-1", "manifest": remote, "removed": None}])
            return Rows([])

    service = Service.__new__(Service)
    service.workspace = "synthetic"
    service.storage = SimpleNamespace(transaction=lambda: nullcontext((None, None, None)))
    service.authorize = lambda *args: None
    service.remotes = Remotes(service)
    store = Store()
    catalog = service.catalog(store)
    assert name in catalog.hidden_builtin_packages
    assert not catalog.search(f"{name}.{tool}")
    builtin_digest = digest(Catalog().resolve(f"{name}.{tool}")[0])
    assert catalog.resolve(f"{name}.{tool}", manifest_digest=builtin_digest)[0]
    assert catalog.resolve(f"{name}.legacy_only", manifest_digest=digest(legacy))[0] == legacy
    assert not catalog.search(f"{name}.legacy_only")
    service.catalog = lambda conn: catalog
    exported = _packages(SimpleNamespace(service=service, token="synthetic"))
    restored = Catalog.from_snapshot(exported)
    assert not restored.search(f"{name}.{tool}")

    store.alias = "renamed"
    service.catalog = Service.catalog.__get__(service)
    restored = service.catalog(store)
    assert name not in restored.hidden_builtin_packages
    assert restored.search(f"{name}.{tool}")[0]["manifestDigest"] == builtin_digest
    if name != "browser":
        assert restored.search(f"{name}.legacy_only")[0]["manifestDigest"] == digest(legacy)


def test_snapshot_selector_uses_local_alias_contract():
    catalog = Catalog()
    builtin = catalog.resolve("filesystem.write_file")[0]
    legacy = {**builtin, "tools": {**builtin["tools"],
              "legacy_only": builtin["tools"]["write_file"]}}
    catalog.add_variant(legacy)
    catalog.local_variants = {"filesystem": {"1.0.0": digest(legacy)}}
    catalog.bindings = {"filesystem": {"kind": "local", "package": "filesystem", "version": "1.0.0"}}
    assert catalog.resolve_selector({"tool": "filesystem.legacy_only"})[0] == legacy
    assert not catalog.search("filesystem.write_file") or all(
        m["manifestDigest"] == digest(legacy) for m in catalog.search("filesystem.write_file"))
    catalog.bindings = {"filesystem": {"kind": "builtin", "package": "filesystem", "version": "1.0.0"},
                        "old": {"kind": "local", "package": "filesystem", "version": "1.0.0"}}
    assert catalog.resolve_selector({"tool": "filesystem.legacy_only", "connection": "old"})[0] == legacy
    assert catalog.resolve_selector({"tool": "filesystem.write_file"})[0] == builtin
