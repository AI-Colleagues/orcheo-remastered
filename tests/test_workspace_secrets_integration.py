"""Workspace secret lifecycle using synthetic peers and disposable PostgreSQL."""

import json
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest
from cryptography.fernet import Fernet
from psycopg.types.json import Jsonb

from orcheo.api import dispatch
from orcheo.compatibility import runtime_check
from orcheo.core import Diagnostic
from orcheo.mcp import launch
from orcheo.service import Service
from orcheo.worker import LiveExecutor, Worker
from test_service import SOURCE, RECIPE, TOKEN, environment, publish, submit, work

pytestmark = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)

VALUE = "synthetic-workspace-value-alpha"
ROTATED = "synthetic-workspace-value-beta"
READER = "synthetic-reader-token-for-workspace-secrets"


def setup(tmp_path):
    original, records, exports = environment(tmp_path)
    profile = original.profiles["sample"]
    profile["credentialEnv"] = "SYNTHETIC_DEST"
    profile["offlineTestCommand"] = profile["testCommand"]
    service = Service(original.storage, Fernet.generate_key(), original.profiles,
                      runtime="test-runtime", credential_key=Fernet.generate_key())
    service.change_grant(TOKEN, "reader", ["read"], READER)
    return service, records, exports


def api(service, method, path, body=None, token=TOKEN):
    return dispatch(service, method, path, body or {}, token)


def bind(service, records, secret_id):
    return [{**records[0], "secretId": secret_id}]


def test_migration_removes_legacy_revoked_secrets(tmp_path):
    service, _, _ = setup(tmp_path)
    secret = api(service, "POST", "/workspace/secrets", {"name": "legacy", "value": VALUE})
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE workspace_secrets SET revoked=true,sealed=NULL "
                     "WHERE workspace_id=%s AND id=%s", (service.workspace, secret["id"]))
    service.storage.migrate()
    with service.storage.transaction() as (conn, _, _):
        assert conn.execute("SELECT 1 FROM workspace_secrets WHERE workspace_id=%s AND id=%s",
                            (service.workspace, secret["id"])).fetchone() is None
    replacement = api(service, "POST", "/workspace/secrets", {"name": "legacy", "value": ROTATED})
    assert replacement["id"] != secret["id"]


def test_multiple_bindings_are_validated_and_applied_together(tmp_path):
    service, records, _ = setup(tmp_path)
    profile = service.profiles["sample"]
    profile.pop("credentialEnv")
    profile["credentialRequirements"] = [
        {"env": name, "description": "", "required": True} for name in ("API_KEY", "API_TOKEN")
    ]
    key = api(service, "POST", "/workspace/secrets", {"name": "key", "value": VALUE})["id"]
    token = api(service, "POST", "/workspace/secrets", {"name": "token", "value": ROTATED})["id"]
    path = "/connections/" + records[0]["id"] + "/secret"
    bindings = {"API_KEY": key, "API_TOKEN": token}
    with service.storage.transaction() as (conn, _, _):
        before = service.connection(conn, records[0]["id"])["policyVersion"]
    def status(token=TOKEN):
        return next(v for v in api(service, "GET", "/connections", token=token)
                    if v["id"] == records[0]["id"])
    assert status()["secretBindingStatus"] == {"required": 2, "bound": 0}
    assert "secretBindingStatus" not in status(READER)
    for body, code in [
        ({"bindings": {}}, "INVALID_CONNECTION_CONFIG"),
        ({"bindings": {"OTHER": key}}, "INVALID_CONNECTION_CONFIG"),
        ({"bindings": bindings, "secretId": key}, "INVALID_CONNECTION_CONFIG"),
        ({"bindings": {"API_KEY": key, "API_TOKEN": "invalid"}}, "WORKSPACE_SECRET_UNAVAILABLE"),
    ]:
        with pytest.raises(Diagnostic, match=code):
            api(service, "POST", path, {**body, "dryRun": True})
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        api(service, "POST", path, {"bindings": bindings, "dryRun": True}, READER)
    preview = api(service, "POST", path, {"bindings": bindings, "dryRun": True})
    with service.storage.transaction() as (conn, _, _):
        record = service.connection(conn, records[0]["id"])
        assert record["policyVersion"] == before and not record.get("secretBindings")
    api(service, "POST", path, {"bindings": bindings, "acceptImpact": preview["impactDigest"]})
    with service.storage.transaction() as (conn, _, _):
        record = service.connection(conn, records[0]["id"])
        assert record["secretBindings"] == bindings and record["policyVersion"] != before
        assert service.workspace_secrets.resolve(conn, record) == {"API_KEY": VALUE, "API_TOKEN": ROTATED}
    assert status()["secretBindingStatus"] == {"required": 2, "bound": 2}
    api(service, "DELETE", "/workspace/secrets/" + token)
    assert status()["secretBindingStatus"] == {"required": 2, "bound": 1}


def test_invalid_local_profiles_are_rejected_and_legacy_rows_remain_listable(tmp_path):
    from orcheo.doctor import Report, check_connections
    from orcheo.compatibility import check_contract

    service, records, _ = setup(tmp_path)
    for profile in (None, 42, False, [], ["sample"], {}, {"name": "sample"}):
        invalid = {**records[1], "profile": profile}
        for dry_run in (True, False):
            with pytest.raises(Diagnostic, match="INVALID_CONNECTION_CONFIG"):
                service.connections_apply(TOKEN, [invalid], dry_run)
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            service.connections_apply(READER, [invalid], True)

        with service.storage.transaction(write=True) as (conn, _, _):
            record = service.connection(conn, records[0]["id"])
            record["profile"] = profile
            conn.execute("UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                         (Jsonb(record), service.workspace, record["id"]))
        for token in (TOKEN, READER):
            views = api(service, "GET", "/connections", token=token)
            view = next(v for v in views if v["id"] == record["id"])
            assert "secretId" not in view and "secretBindable" not in view
        with pytest.raises(Diagnostic, match="INVALID_CONNECTION_CONFIG"):
            service.bind_connection_secret(TOKEN, record["id"], "secret_" + "0" * 32, True)
        with service.storage.transaction() as (conn, _, _):
            report = Report()
            check_connections(report, {"ORCHEO_PROFILES": "synthetic"}, service.profiles,
                              conn, service.workspace)
        check = next(c for c in report.checks if c.get("code") == "SERVER_PROFILE_MISSING")
        assert "profile" not in check.get("detail", {})
        assert service.build_identity(record)["launchDigest"] is None
        assert not check_contract(service, record, {"tool": "sample.get_latest_release"}, {})


def test_doctor_reports_unreadable_workspace_secrets_separately(tmp_path):
    from orcheo.doctor import Report, check_credential_key

    service, _, _ = setup(tmp_path)
    active = api(service, "POST", "/workspace/secrets", {"name": "active", "value": VALUE})["id"]
    revoked = api(service, "POST", "/workspace/secrets", {"name": "revoked", "value": ROTATED})["id"]
    api(service, "DELETE", "/workspace/secrets/" + revoked)
    with service.storage.transaction() as (conn, _, _):
        report = Report()
        check_credential_key(report, {"ORCHEO_CREDENTIAL_KEY": Fernet.generate_key()}, conn, service.workspace)
        check = report.checks[0]
        assert check["code"] == "CREDENTIAL_KEY_MISMATCH"
        assert check["detail"]["connections"] == []
        assert check["detail"]["workspaceSecrets"] == [active]
        assert "rebind" in check["hint"]
        assert VALUE not in json.dumps(check) and ROTATED not in json.dumps(check)
        missing = Report()
        check_credential_key(missing, {}, conn, service.workspace)
        assert missing.checks[0]["detail"]["workspaceSecrets"] == 1


def test_admin_scoping_encryption_and_binding_validation(tmp_path):
    service, records, _ = setup(tmp_path / "one")
    other, other_records, _ = setup(tmp_path / "two")
    for method, path, body in [
        ("GET", "/workspace/secrets", {}),
        ("POST", "/workspace/secrets", {"name": "sample", "value": VALUE}),
        ("PUT", "/workspace/secrets/secret_" + "a" * 32, {"value": ROTATED}),
        ("DELETE", "/workspace/secrets/secret_" + "a" * 32, {}),
    ]:
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            api(service, method, path, body, READER)

    created = api(service, "POST", "/workspace/secrets", {"name": "sample", "value": VALUE})
    sid = created["id"]
    assert set(created) == {"id", "name", "revoked", "created", "updated"}
    assert api(service, "GET", "/workspace/secrets")["secrets"] == [created]
    assert api(other, "GET", "/workspace/secrets")["secrets"] == []
    for method, body in [("PUT", {"value": ROTATED}), ("DELETE", {})]:
        with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
            api(other, method, "/workspace/secrets/" + sid, body)

    for invalid in [123, [], {}, "", "secret_" + "z" * 32, "secret_" + "0" * 32]:
        with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
            service.connections_apply(TOKEN, bind(service, records, invalid), True)
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        other.connections_apply(TOKEN, bind(other, other_records, sid), True)
    with pytest.raises(Diagnostic, match="INVALID_CONNECTION_CONFIG"):
        service.connections_apply(TOKEN, [{**records[1], "secretId": sid}], True)

    changes = bind(service, records, sid)
    dry = service.connections_apply(TOKEN, changes, True)
    service.connections_apply(TOKEN, changes, False, dry["impactDigest"])
    with service.storage.transaction() as (conn, _, _):
        version = service.connection(conn, records[0]["id"])["policyVersion"]
        assert service.workspace_secrets.resolve(conn, {"secretId": sid}) == VALUE
        sealed = conn.execute("SELECT sealed FROM workspace_secrets WHERE workspace_id=%s AND id=%s",
                              (service.workspace, sid)).fetchone()["sealed"]
        assert VALUE not in sealed
        audit = conn.execute("SELECT record FROM audit WHERE workspace_id=%s",
                             (service.workspace,)).fetchall()
        connections = conn.execute("SELECT record FROM connections WHERE workspace_id=%s",
                                   (service.workspace,)).fetchall()
    rotated = api(service, "PUT", "/workspace/secrets/" + sid, {"value": ROTATED})
    assert rotated["id"] == sid
    with service.storage.transaction() as (conn, _, _):
        assert service.workspace_secrets.resolve(conn, {"secretId": sid}) == ROTATED
        assert service.connection(conn, records[0]["id"])["policyVersion"] == version
    removed = api(service, "DELETE", "/workspace/secrets/" + sid)
    assert removed == {"id": sid, "removed": True}
    with service.storage.transaction() as (conn, _, _):
        with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
            service.workspace_secrets.resolve(conn, {"secretId": sid})
        assert conn.execute("SELECT 1 FROM workspace_secrets WHERE workspace_id=%s AND id=%s",
                            (service.workspace, sid)).fetchone() is None
        audit = conn.execute("SELECT record FROM audit WHERE workspace_id=%s",
                             (service.workspace,)).fetchall()
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        service.connections_apply(TOKEN, changes, True)
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        api(service, "PUT", "/workspace/secrets/" + sid, {"value": VALUE})
    assert api(service, "GET", "/workspace/secrets")["secrets"] == []
    replacement = api(service, "POST", "/workspace/secrets", {"name": "sample", "value": VALUE})
    assert replacement["id"] != sid
    with service.storage.transaction() as (conn, _, _):
        with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
            service.workspace_secrets.resolve(conn, {"secretId": sid})
    visible = json.dumps([created, rotated, removed, audit, connections,
                          service.connections(TOKEN), api(service, "GET", "/workspace/secrets")])
    assert VALUE not in visible and ROTATED not in visible
    assert {r["record"]["action"] for r in audit} >= {
        "workspace-secret-create", "workspace-secret-rotate", "workspace-secret-remove"}


def test_migration_pin_refresh_and_offline_compatibility(tmp_path):
    service, records, exports = setup(tmp_path)
    first = publish(service)
    with service.storage.transaction(write=True) as (conn, _, _):
        record = service.connection(conn, records[0]["id"])
        record["credentialRef"] = "LEGACY_ENVIRONMENT_REFERENCE"
        conn.execute("UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                     (Jsonb(record), service.workspace, record["id"]))
    with service.storage.transaction() as (conn, _, _):
        with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_MIGRATION_REQUIRED"):
            service.workspace_secrets.resolve(conn, record)
    sid = api(service, "POST", "/workspace/secrets", {"name": "sample", "value": VALUE})["id"]
    changes = bind(service, records, sid)
    dry = service.connections_apply(TOKEN, changes, True)
    assert first["revision"] in [r["revision"] for r in dry["blocked"]]
    with pytest.raises(Diagnostic, match="IMPACT_ACCEPTANCE_REQUIRED"):
        service.connections_apply(TOKEN, changes, False)
    service.connections_apply(TOKEN, changes, False, dry["impactDigest"])
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)
    stale = runtime_check(service, TOKEN, synthetic=True)
    assert first["revision"] in stale["blocked"]
    candidate = service.resolve(TOKEN, RECIPE, SOURCE, first["revision"], refresh_policies=True)
    assert candidate["planDigest"] != first["planDigest"]
    second = publish(service, base=first["revision"], lock=candidate["lock"])
    assert second["planDigest"] == candidate["planDigest"]
    profile = service.profiles["sample"]
    binding = {**changes[0], "_resolvedSecret": VALUE}
    _, offline_env = launch(profile, binding, testing=True, synthetic=True)
    assert "SYNTHETIC_DEST" not in offline_env
    result = runtime_check(service, TOKEN, synthetic=True)
    assert result["contractTestsPassed"]
    assert result["blocked"] == []
    assert first["revision"] in result["superseded"]
    with service.storage.transaction() as (conn, _, _):
        old = service.revision(conn, RECIPE, first["revision"])
        with pytest.raises(Diagnostic, match="PIN_CONFLICT"):
            service.executable(conn, old)
    service.storage.pause(admin, False)
    run, _, _ = submit(service, second)
    work(service)
    result = service.get_run(TOKEN, run["id"])
    assert result["state"] == "succeeded"
    assert VALUE not in json.dumps(result)
    assert (exports / "attempts").read_text().splitlines() == ["write"]


def test_current_pins_on_historical_revisions_are_still_checked(tmp_path):
    service, records, _ = setup(tmp_path)
    sid = api(service, "POST", "/workspace/secrets", {"name": "sample", "value": VALUE})["id"]
    service.connections_apply(TOKEN, bind(service, records, sid), False)
    first = publish(service)
    second = publish(service, source=SOURCE + "\n# Updated documentation\n", base=first["revision"])
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)
    result = runtime_check(service, TOKEN, synthetic=True)
    assert result["blocked"] == [] and result["superseded"] == []
    assert set(result["checkedRevisions"]) == {first["revision"], second["revision"]}
    service.storage.pause(admin, False)
    submit(service, first)


@pytest.mark.parametrize("revoke", [False, True])
def test_launch_fences_changes_and_replaces_rotated_sessions(tmp_path, monkeypatch, revoke):
    import orcheo.worker as worker_module

    service, records, _ = setup(tmp_path)
    sid = api(service, "POST", "/workspace/secrets", {"name": "sample", "value": VALUE})["id"]
    changes = bind(service, records, sid)
    service.connections_apply(TOKEN, changes, False)
    published = publish(service)
    service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), True)
    assert runtime_check(service, TOKEN, synthetic=True)["contractTestsPassed"]
    service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), False)
    run, _, _ = submit(service, published)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        claimed, record = worker.claim(run["id"])
        executor = LiveExecutor(worker, claimed, record)
        definition = record["lock"]["plan"]["steps"]["fetch"]
        entered, release = Event(), Event()
        real_session = worker_module.StdioSession

        def spawn(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return real_session(*args, **kwargs)

        monkeypatch.setattr(worker_module, "StdioSession", spawn)
        try:
            with ThreadPoolExecutor(2) as pool:
                starting = pool.submit(executor.prepare, definition, {})
                assert entered.wait(5)
                change = pool.submit(api, service, "DELETE" if revoke else "PUT",
                                     "/workspace/secrets/" + sid,
                                     {} if revoke else {"value": ROTATED})
                try:
                    with pytest.raises(TimeoutError):
                        change.result(timeout=0.1)
                finally:
                    release.set()
                old = starting.result(timeout=10)
                change.result(timeout=10)
            assert old.local_credential == VALUE
            if not revoke:
                fresh = executor.prepare(definition, {})
                assert fresh is not old and fresh.local_credential == ROTATED
                assert old.closed
                api(service, "DELETE", "/workspace/secrets/" + sid)
            with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
                executor.prepare(definition, {})
        finally:
            release.set()
            executor.close()



def test_revocation_after_prepare_prevents_dispatch(tmp_path, monkeypatch):
    service, records, exports = setup(tmp_path)
    sid = api(service, "POST", "/workspace/secrets", {"name": "sample", "value": VALUE})["id"]
    service.connections_apply(TOKEN, bind(service, records, sid), False)
    published = publish(service)
    service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), True)
    assert runtime_check(service, TOKEN, synthetic=True)["contractTestsPassed"]
    service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), False)
    run, _, _ = submit(service, published)
    original = LiveExecutor.prepare

    def prepare(executor, definition, args):
        session = original(executor, definition, args)
        if definition["tool"] == "sample.get_latest_release":
            api(service, "DELETE", "/workspace/secrets/" + sid)
        return session

    monkeypatch.setattr(LiveExecutor, "prepare", prepare)
    work(service)
    result = service.get_run(TOKEN, run["id"])
    assert result["state"] == "failed"
    assert not (exports / "attempts").exists()
    assert VALUE not in json.dumps(result)


def test_admin_console_binding_migrates_and_rebinds_reviewed_connection(tmp_path):
    service, records, _ = setup(tmp_path / "one")
    other, _, _ = setup(tmp_path / "two")
    first = publish(service)
    cid = records[0]["id"]
    with service.storage.transaction(write=True) as (conn, _, _):
        record = service.connection(conn, cid)
        record["credentialRef"] = "LEGACY_ENVIRONMENT_REFERENCE"
        conn.execute("UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                     (Jsonb(record), service.workspace, cid))
    sid = api(service, "POST", "/workspace/secrets", {"name": "sample", "value": VALUE})["id"]
    foreign = api(other, "POST", "/workspace/secrets", {"name": "other", "value": ROTATED})["id"]
    path = "/connections/" + cid + "/secret"
    reader = api(service, "GET", "/connections", token=READER)
    assert all("secretId" not in item and "secretBindable" not in item for item in reader)
    view = next(item for item in api(service, "GET", "/connections") if item["id"] == cid)
    assert view["secretBindable"] and view["secretMigrationRequired"] and view["secretId"] is None
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        api(service, "POST", path, {"secretId": sid, "dryRun": True}, READER)
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        api(service, "POST", path, {"secretId": foreign, "dryRun": True})
    with pytest.raises(ValueError):
        api(service, "POST", path, {"secretId": sid, "profile": "other"})
    preview = api(service, "POST", path, {"secretId": sid, "dryRun": True})
    assert first["revision"] in [r["revision"] for r in preview["blocked"]]
    with pytest.raises(Diagnostic, match="IMPACT_ACCEPTANCE_REQUIRED"):
        api(service, "POST", path, {"secretId": sid})
    api(service, "POST", path, {"secretId": sid, "acceptImpact": preview["impactDigest"]})
    view = next(item for item in api(service, "GET", "/connections") if item["id"] == cid)
    assert view["secretId"] == sid and not view["secretMigrationRequired"]
    assert view["policyVersion"] != record["policyVersion"]
    replacement = api(service, "POST", "/workspace/secrets", {"name": "replacement", "value": ROTATED})["id"]
    api(service, "DELETE", "/workspace/secrets/" + sid)
    preview = api(service, "POST", path, {"secretId": replacement, "dryRun": True})
    api(service, "POST", path, {"secretId": replacement, "acceptImpact": preview["impactDigest"]})
    with service.storage.transaction() as (conn, _, _):
        updated = service.connection(conn, cid)
        assert service.workspace_secrets.resolve(conn, updated) == ROTATED
        assert updated["profile"] == record["profile"] and updated["build"] == record["build"]
