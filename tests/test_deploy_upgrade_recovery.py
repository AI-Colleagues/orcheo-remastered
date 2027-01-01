"""Exercise upgrade checkpoints without systemd, configuration files or a database."""

import json
import os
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
    for name in ("check_units", "check_state_filesystem", "wait_for_api", "stop_background_services",
                 "require_single_workspace"):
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


def another_workspace(release):
    raise Diagnostic("DEPLOY_FAILED")


def test_a_workspace_created_after_the_switch_does_not_strand_the_upgrade(upgrade, monkeypatch):
    journal, path, events, state, root, new = upgrade
    with pytest.raises(Diagnostic):
        deploy.continue_upgrade(journal)
    assert root.resolve() == new
    monkeypatch.setattr(deploy, "require_single_workspace", another_workspace)
    state["legacy"] = False
    deploy.continue_upgrade(json.loads(path.read_text()))
    assert not path.exists() and not state["paused"]


def test_another_workspace_stops_the_upgrade_before_the_switch(upgrade, monkeypatch):
    journal, path, events, state, root, new = upgrade
    monkeypatch.setattr(deploy, "require_single_workspace", another_workspace)
    with pytest.raises(Diagnostic):
        deploy.continue_upgrade(journal)
    assert "switch" not in events and root.resolve() != new and path.exists()


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_upgrade_resume_after_real_policy_refresh(upgrade, tmp_path, monkeypatch):
    from orcheo import cli
    from orcheo.compatibility import runtime_check
    from test_service import RECIPE, SOURCE, TOKEN, publish, submit
    from test_workspace_secrets_integration import api, bind, setup, VALUE

    journal, path, events, state, _, _ = upgrade
    service, records, _ = setup(tmp_path / "workspace")
    first = publish(service)
    sid = api(service, "POST", "/workspace/secrets", {"name": "sample", "value": VALUE})["id"]
    changes = bind(service, records, sid)
    dry = service.connections_apply(TOKEN, changes, True)
    service.connections_apply(TOKEN, changes, False, dry["impactDigest"])
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)
    monkeypatch.setattr(cli, "api", lambda *a, **k: runtime_check(service, TOKEN, synthetic=True))
    original_service_json = deploy.service_json
    checks = []
    messages = []
    monkeypatch.setattr(deploy, "progress", messages.append)

    def service_json(*command):
        if command == ("runtime", "check"):
            data, _, code = cli.command(cli.parser().parse_args(command))
            checks.append((data, code))
            if code:
                raise Diagnostic("DEPLOY_FAILED")
            return {"data": data}
        return original_service_json(*command)

    monkeypatch.setattr(deploy, "service_json", service_json)
    state["legacy"] = False
    with pytest.raises(Diagnostic):
        deploy.continue_upgrade(journal)
    assert path.exists() and ("workspace", "resume") not in events
    candidate = service.resolve(TOKEN, RECIPE, SOURCE, first["revision"], refresh_policies=True)
    second = publish(service, base=first["revision"], lock=candidate["lock"])
    result = deploy.continue_upgrade(json.loads(path.read_text()))
    assert result["changed"] and not path.exists()
    assert checks[0][1] == 3 and first["revision"] in checks[0][0]["blocked"]
    assert checks[1][1] == 0 and first["revision"] in checks[1][0]["superseded"]
    assert any(first["revision"] in message for message in messages)
    assert any("Re-point" in message for message in messages)
    service.storage.pause(admin, False)
    with pytest.raises(Diagnostic, match="PIN_CONFLICT"):
        submit(service, first)
    submit(service, second)
