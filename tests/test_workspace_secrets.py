"""Workspace secret isolation, lifecycle and offline launch checks."""

from types import SimpleNamespace

import pytest

from orcheo.core import Diagnostic
from orcheo.mcp import build_digest, launch
from orcheo.workspace_secrets import WorkspaceSecrets
from orcheo.worker import contains_credential


def test_resolve_is_scoped_and_rejects_revocation():
    id = "secret_" + "a" * 32
    class Connection:
        def execute(self, query, params):
            assert params[1] == id
            row = {"sealed": "ciphertext", "revoked": False} if params[0] == "one" else None
            return SimpleNamespace(fetchone=lambda: row)
    service = SimpleNamespace(workspace="one", remotes=SimpleNamespace(
        unseal=lambda _: {"workspace": "one", "id": id, "value": "synthetic"}))
    store = WorkspaceSecrets(service)
    assert store.resolve(Connection(), {"secretId": id}) == "synthetic"
    service.workspace = "two"
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        store.resolve(Connection(), {"secretId": id})
    service.workspace = "one"
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_MIGRATION_REQUIRED"):
        store.resolve(Connection(), {"credentialRef": "OLD_ENV"})
    assert contains_credential({"result": ["prefix synthetic suffix"]}, "synthetic")
    assert not contains_credential({"result": "safe"}, "synthetic")
    secrets = {"FIRST": "synthetic-one", "SECOND": "synthetic-two"}
    assert contains_credential({"result": ["prefix synthetic-two suffix"]}, secrets)
    assert contains_credential({"synthetic-one": "safe"}, secrets)
    assert not contains_credential({"result": ["safe"]}, secrets)
    assert not contains_credential("safe", {})
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        contains_credential("safe", {"INVALID": 123})


def test_launch_uses_only_resolved_secret_and_offline_is_credential_free(tmp_path, monkeypatch):
    artifact = tmp_path / "server"
    artifact.write_text("synthetic artifact")
    profile = {"artifacts": [str(artifact)], "command": ["/bin/true"],
               "offlineTestCommand": ["/bin/true"], "credentialEnv": "TEST_DEST",
               "synthetic": True}
    binding = {"package": "inference", "build": build_digest(profile)}
    monkeypatch.setenv("TEST_DEST", "ambient")
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        launch(profile, binding, synthetic=True)
    _, env = launch(profile, {**binding, "_resolvedSecret": "synthetic"}, synthetic=True)
    assert env["TEST_DEST"] == "synthetic"
    _, env = launch(profile, {**binding, "_resolvedSecret": "synthetic"}, testing=True, synthetic=True)
    assert "TEST_DEST" not in env
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_MIGRATION_REQUIRED"):
        launch(profile, {**binding, "credentialRef": "TEST_DEST"}, synthetic=True)

def test_linux_profile_inspection_does_not_require_a_secret(tmp_path, monkeypatch):
    import sys
    import orcheo.mcp as mcp
    from orcheo.doctor import profile_problem

    artifact = tmp_path / "artifact"
    artifact.write_text("synthetic artifact")
    profile = {"package": "inference", "artifacts": [str(artifact)],
               "command": [sys.executable], "credentialEnv": "SYNTHETIC_DEST"}
    monkeypatch.setattr(mcp.os, "uname", lambda: SimpleNamespace(sysname="Linux"))
    assert profile_problem(profile, {}, True)[0] == "pass"
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        launch(profile, {"package": "inference", "build": build_digest(profile)})
