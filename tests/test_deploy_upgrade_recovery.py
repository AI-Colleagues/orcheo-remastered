"""Exercise upgrade checkpoints without systemd, configuration files or a database."""

import json
from types import SimpleNamespace

import pytest

from orcheo import deploy
from orcheo.core import Diagnostic


@pytest.fixture
def upgrade(tmp_path, monkeypatch):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (new / ".orcheo-deploy-revision").write_text("revision\n")
    root = tmp_path / "current"
    root.symlink_to(old)
    journal_path = tmp_path / "upgrade.json"
    for key, value in {"ROOT": root, "RELEASES": tmp_path, "UPGRADE_JOURNAL": journal_path}.items():
        monkeypatch.setattr(deploy, key, value)
    monkeypatch.setattr(deploy, "protected_release", lambda p: p == new)
    for name in ("check_units", "check_state_filesystem", "wait_for_api", "stop_background_services"):
        monkeypatch.setattr(deploy, name, lambda *a: None)
    events = []
    state = {"legacy": True, "paused": False}

    def switch(release):
        events.append("switch")
        root.unlink()
        root.symlink_to(release)

    def service(*command):
        events.append(command)
        if command == ("workspace", "pause"):
            state["paused"] = True
            return {"data": {"paused": True, "verified": True}}
        if command == ("workspace", "resume"):
            state["paused"] = False
        if command == ("doctor",) and state["legacy"]:
            raise Diagnostic("DEPLOY_FAILED")
        return {"data": {}}

    monkeypatch.setattr(deploy, "switch_release", switch)
    monkeypatch.setattr(deploy, "service_json", service)
    monkeypatch.setattr(deploy, "systemctl", lambda *a: events.append(a))
    monkeypatch.setattr(deploy, "record_installation", lambda *a: None)
    import pwd
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_name=name))
    journal = dict(phase="prepared", source="/synthetic", deployUser="test", release=str(new),
                   previous=str(old), revision="revision", backup="/synthetic/backup")
    deploy.save_journal(journal_path, journal)
    return journal, journal_path, events, state, root, new


def test_failed_doctor_can_resume_after_manual_binding(upgrade):
    journal, path, events, state, root, new = upgrade
    with pytest.raises(Diagnostic):
        deploy.continue_upgrade(journal)
    assert root.resolve() == new
    assert state["paused"]
    assert ("workspace", "resume") not in events
    assert json.loads(path.read_text())["phase"] == "ready"
    state["legacy"] = False  # operator has bound the synthetic credential
    result = deploy.continue_upgrade(json.loads(path.read_text()))
    assert result["changed"] and not state["paused"] and not path.exists()
    assert events.count("switch") == 1
    assert events.count(("migrate",)) == 1
    assert events.index(("workspace", "resume")) > events.index(("doctor",))


def test_resume_after_switch_before_checkpoint(upgrade):
    journal, path, events, state, root, new = upgrade
    root.unlink()
    root.symlink_to(new)
    journal["phase"] = "switching"
    state["legacy"] = False
    deploy.continue_upgrade(journal)
    assert "switch" not in events
    assert ("migrate",) in events and not path.exists()


def test_wrong_release_is_never_resumed(upgrade):
    journal, path, events, state, root, new = upgrade
    journal["phase"] = "ready"
    with pytest.raises(Diagnostic):
        deploy.continue_upgrade(journal)
    assert path.exists() and ("workspace", "resume") not in events
