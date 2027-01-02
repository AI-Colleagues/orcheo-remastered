from types import SimpleNamespace

import pytest

from orcheo import deploy
from orcheo.core import Diagnostic


def setup_removal(tmp_path, monkeypatch):
    resource = tmp_path / "owned"
    resource.mkdir()
    (resource / "data").write_text("synthetic")
    info = resource.stat()
    unit = tmp_path / "orcheo-api@.service"
    unit.write_text("synthetic unit")
    unit_info = unit.stat()
    plan = {"resources": [{"path": str(resource), "kind": "state",
                            "device": info.st_dev, "inode": info.st_ino},
                           {"path": str(unit), "kind": "unit", "device": unit_info.st_dev,
                            "inode": unit_info.st_ino}],
            "removeAccount": None, "stateUnrecorded": False, "preserved": ["database"]}
    monkeypatch.setattr(deploy, "UNINSTALL_JOURNAL", tmp_path / "journal")
    monkeypatch.setattr(deploy, "uninstall_plan", lambda args: plan)
    monkeypatch.setattr(deploy, "uninstall_mounts", lambda: set())
    calls = []
    monkeypatch.setattr(deploy, "systemctl", lambda *args: calls.append(args))
    return resource, calls


def test_preview_and_confirm_stop_before_removal(tmp_path, monkeypatch):
    resource, calls = setup_removal(tmp_path, monkeypatch)
    preview = deploy.uninstall(SimpleNamespace(confirm=False))
    assert preview["confirmationRequired"] and resource.exists() and not calls
    result = deploy.uninstall(SimpleNamespace(confirm=True))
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
        deploy.uninstall(SimpleNamespace(confirm=True))
    assert resource.exists() and deploy.UNINSTALL_JOURNAL.exists()
    resource.rename(tmp_path / "original")
    resource.mkdir()
    monkeypatch.setattr(deploy, "systemctl", lambda *args: calls.append(args))
    with pytest.raises(Diagnostic, match="DEPLOY_FAILED"):
        deploy.uninstall(SimpleNamespace(confirm=True))
    assert resource.exists() and deploy.UNINSTALL_JOURNAL.exists()
