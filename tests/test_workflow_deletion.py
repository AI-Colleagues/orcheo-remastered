"""Workflow deletion removes records and fences all ways to start work."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from psycopg.types.json import Jsonb

from orcheo.api import dispatch
from orcheo import mail_tools
from orcheo.compiler import approval
from orcheo.core import Diagnostic
from orcheo.mcp_server import TOOLS, listing
from test_service import RECIPE, SOURCE, TOKEN, compatibility, environment, publish, submit
from test_triggers import schedule

needs_database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)


def test_delete_tool_is_destructive_and_requires_publish():
    tool = TOOLS["delete_workflow"]
    assert tool.permission == "publish"
    assert tool.hints["destructiveHint"]
    assert tool not in listing({"read", "execute"})
    assert tool in listing({"publish"})

    class Server:
        def api(self, method, path):
            return method, path

    assert tool.handler(Server(), {"recipe": "notes"}, None) == ("DELETE", "/workflows/notes")


@needs_database
def test_delete_removes_history_and_blocks_old_work(tmp_path):
    service, _, _ = environment(tmp_path)
    first = publish(service)
    compatibility(service)
    publish(service, SOURCE + "\n# second revision\n", first["revision"], first["lock"])
    reviewed = approval(service.workspace, RECIPE, first["revision"], first["planDigest"])
    trigger = schedule(service, first, reviewed)
    with pytest.raises(Diagnostic, match="WORKFLOW_DELETE_CONFIRMATION"):
        service.delete_workflow(TOKEN, RECIPE)
    preview = service.preview_workflow_deletion(TOKEN, RECIPE)
    assert preview["triggerCount"] == 1
    service.triggers.update(TOKEN, trigger["id"], {"paused": True})
    with pytest.raises(Diagnostic, match="WORKFLOW_DELETE_CHANGED"):
        service.delete_workflow(TOKEN, RECIPE, preview["confirmation"])
    preview = service.preview_workflow_deletion(TOKEN, RECIPE)
    run, key, _ = submit(service, first)
    with pytest.raises(Diagnostic, match="WORKFLOW_RUNS_ACTIVE"):
        service.delete_workflow(TOKEN, RECIPE)
    service.cancel(TOKEN, run["id"])
    with pytest.raises(Diagnostic, match="WORKFLOW_DELETE_CHANGED"):
        service.delete_workflow(TOKEN, RECIPE, preview["confirmation"])
    preview = service.preview_workflow_deletion(TOKEN, RECIPE)
    assert (preview["revisionCount"], preview["runCount"]) == (2, 1)
    service.change_grant(TOKEN, "reader", ["read"], "reader-token-deletion-test-secret")
    reader = "reader-token-deletion-test-secret"
    for path in (f"/workflows/{RECIPE}", f"/recipes/{RECIPE}"):
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            dispatch(service, "DELETE", path, {}, reader)
    result = dispatch(service, "DELETE", f"/workflows/{RECIPE}",
                      {"confirmation": preview["confirmation"]}, TOKEN)
    assert result == {"recipe": RECIPE, "deleted": True}
    assert dispatch(service, "GET", "/workflows", {}, reader) == []
    assert dispatch(service, "GET", "/recipes?include_deleted=1", {}, reader) == []
    with pytest.raises(Diagnostic, match="WORKFLOW_NOT_FOUND"):
        service.workflow_status(reader, RECIPE)
    assert service.history(reader, RECIPE) == []
    with pytest.raises(Diagnostic, match="REVISION_NOT_FOUND"):
        service.get_revision(reader, RECIPE, first["revision"])
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        service.get_run(reader, run["id"])
    with pytest.raises(Diagnostic, match="REVISION_NOT_FOUND"):
        submit(service, first)
    assert service.resolve(TOKEN, RECIPE, SOURCE, "new")["lock"]["base"] == "new"
    with pytest.raises(Diagnostic, match="STALE_BASE"):
        publish(service, SOURCE, first["revision"], first["lock"])
    with pytest.raises(Diagnostic, match="TRIGGER_NOT_FOUND"):
        service.triggers.update(TOKEN, trigger["id"], {"paused": False})
    with pytest.raises(Diagnostic, match="WORKFLOW_NOT_FOUND"):
        schedule(service, first, reviewed)
    assert service.triggers.list(TOKEN)["triggers"] == []
    assert any(row["action"] == "workflow-delete" for row in service.list_audit(TOKEN)["events"])
    with service.storage.transaction() as (conn, _, _):
        for table, column in (("recipes", "id"), ("revisions", "recipe"), ("runs", "recipe"),
                              ("events", "recipe")):
            assert conn.execute(
                f"SELECT 1 FROM {table} WHERE workspace_id=%s AND {column}=%s",
                (service.workspace, RECIPE),
            ).fetchone() is None
    replacement = publish(service)
    with pytest.raises(Diagnostic, match="REQUEST_KEY_CONFLICT"):
        submit(service, replacement, key=key)


@needs_database
def test_deleted_name_can_be_reused_without_reactivating_old_revisions(tmp_path):
    service, _, _ = environment(tmp_path)
    old = publish(service)
    compatibility(service)
    service.delete_workflow(TOKEN, RECIPE)
    replacement = publish(service)
    assert replacement["revision"] != old["revision"]
    assert service.workflow_status(TOKEN, RECIPE)["deletedAt"] is None
    with pytest.raises(Diagnostic, match="REVISION_NOT_FOUND"):
        service.get_revision(TOKEN, RECIPE, old["revision"])
    with pytest.raises(Diagnostic, match="REVISION_NOT_FOUND"):
        submit(service, old)
    reviewed = approval(service.workspace, RECIPE, old["revision"], old["planDigest"])
    with pytest.raises(Diagnostic, match="REVISION_NOT_FOUND"):
        schedule(service, old, reviewed)
    with pytest.raises(Diagnostic, match="STALE_BASE"):
        service.resolve(TOKEN, RECIPE, SOURCE, old["revision"])
    assert submit(service, replacement)[0]["state"] == "queued"


@needs_database
def test_migration_purges_legacy_deleted_workflow(tmp_path):
    service, _, _ = environment(tmp_path)
    first = publish(service)
    compatibility(service)
    run, key, _ = submit(service, first)
    service.cancel(TOKEN, run["id"])
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE recipes SET deleted_at=clock_timestamp() WHERE workspace_id=%s AND id=%s",
                     (service.workspace, RECIPE))
    service.storage.migrate()
    with pytest.raises(Diagnostic, match="WORKFLOW_NOT_FOUND"):
        service.workflow_status(TOKEN, RECIPE)
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        service.get_run(TOKEN, run["id"])
    replacement = publish(service)
    with pytest.raises(Diagnostic, match="REQUEST_KEY_CONFLICT"):
        submit(service, replacement, key=key)


@needs_database
def test_delete_fences_private_mail_without_exposing_blockers(tmp_path, monkeypatch):
    service, _, _ = environment(tmp_path)
    first = publish(service)
    compatibility(service)
    other = "other-publisher-deletion-test-secret"
    service.change_grant(TOKEN, "other", ["read", "publish", "execute"], other)
    reviewed = approval(service.workspace, RECIPE, first["revision"], first["planDigest"])
    private = schedule(service, first, reviewed)
    # Mark a synthetic trigger as creator-scoped mail without contacting a provider.
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE triggers SET record=record || %s WHERE workspace_id=%s AND id=%s",
                     (Jsonb({"mailConnection": "synthetic-mail"}), service.workspace, private["id"]))
    assert service.triggers.list(other)["triggers"] == []
    with pytest.raises(Diagnostic) as hidden:
        service.delete_workflow(other, RECIPE)
    assert hidden.value.data == {"code": "WORKFLOW_IN_USE"}
    with pytest.raises(Diagnostic) as owner:
        service.delete_workflow(TOKEN, RECIPE)
    assert owner.value.data == {"code": "WORKFLOW_IN_USE"}

    public = schedule(service, first, reviewed)
    with pytest.raises(Diagnostic) as mixed:
        service.delete_workflow(other, RECIPE)
    assert mixed.value.data == {"code": "WORKFLOW_IN_USE"}
    service.triggers.delete(TOKEN, public["id"])
    # The synthetic trigger has no mailbox connection. Exercise the signed
    # cancellation protocol without a provider or a live mailbox.
    monkeypatch.setattr(mail_tools, "matching_send", lambda *args: True)

    run, _, _ = submit(service, first)
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE runs SET record=record || %s WHERE workspace_id=%s AND id=%s",
                     (Jsonb({"trigger": private["id"]}), service.workspace, run["id"]))
    assert run["id"] not in {r["id"] for r in service.list_runs(other)["runs"]}
    with pytest.raises(Diagnostic) as hidden_run:
        service.delete_workflow(other, RECIPE)
    assert hidden_run.value.data == {"code": "WORKFLOW_IN_USE"}
    with pytest.raises(Diagnostic) as owner_run:
        service.delete_workflow(TOKEN, RECIPE)
    assert owner_run.value.data == {"code": "WORKFLOW_IN_USE"}
    public_run, _, _ = submit(service, first)
    with pytest.raises(Diagnostic) as mixed_run:
        service.delete_workflow(other, RECIPE)
    assert mixed_run.value.data == {"code": "WORKFLOW_IN_USE"}
    service.cancel(TOKEN, public_run["id"])
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE triggers SET record=record || %s WHERE workspace_id=%s AND id=%s",
                     (Jsonb({"lastRun": run["id"]}), service.workspace, private["id"]))
    with pytest.raises(Diagnostic, match="TRIGGER_NOT_FOUND"):
        mail_tools.cancel_scheduled(service, other, private["id"], preview=True)
    # A running send cannot be recalled or removed, even with signed intent.
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE runs SET record=record || %s WHERE workspace_id=%s AND id=%s",
                     (Jsonb({"state": "running"}), service.workspace, run["id"]))
    removal = mail_tools.cancel_scheduled(service, TOKEN, private["id"], preview=True, remove=True)
    result = mail_tools.cancel_scheduled(service, TOKEN, private["id"],
                                         approval=removal["approval"], remove=True)
    assert result["status"] == "dispatched_or_unknown" and "removed" not in result
    with service.storage.transaction(write=True) as (conn, _, _):
        conn.execute("UPDATE runs SET record=record || %s WHERE workspace_id=%s AND id=%s",
                     (Jsonb({"state": "queued"}), service.workspace, run["id"]))
    cancel = mail_tools.cancel_scheduled(service, TOKEN, private["id"], preview=True)
    assert mail_tools.cancel_scheduled(service, TOKEN, private["id"], approval=cancel["approval"])["status"] == "cancelled"
    preview = service.preview_workflow_deletion(TOKEN, RECIPE)
    assert preview["triggerCount"] == 1
    active, _, _ = submit(service, first)
    with pytest.raises(Diagnostic, match="WORKFLOW_RUNS_ACTIVE"):
        service.delete_workflow(TOKEN, RECIPE, preview["confirmation"])
    service.cancel(TOKEN, active["id"])
    with pytest.raises(Diagnostic, match="WORKFLOW_IN_USE"):
        service.delete_workflow(other, RECIPE)
    with pytest.raises(Diagnostic, match="WORKFLOW_DELETE_CHANGED"):
        service.delete_workflow(TOKEN, RECIPE, preview["confirmation"])
    preview = service.preview_workflow_deletion(TOKEN, RECIPE)
    assert service.delete_workflow(TOKEN, RECIPE, preview["confirmation"])["deleted"]
    assert service.triggers.list(TOKEN)["triggers"] == []
    assert mail_tools.list_scheduled(service, TOKEN)["scheduled"] == []
    assert run["id"] not in {r["id"] for r in service.list_runs(other)["runs"]}
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        service.get_run(other, run["id"])
    with pytest.raises(Diagnostic, match="TRIGGER_NOT_FOUND"):
        service.triggers.get(TOKEN, private["id"])
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        service.get_run(TOKEN, run["id"])


@needs_database
def test_delete_requires_execute_and_rolls_back_all_changes(tmp_path, monkeypatch):
    service, _, _ = environment(tmp_path)
    first = publish(service)
    compatibility(service)
    reviewed = approval(service.workspace, RECIPE, first["revision"], first["planDigest"])
    triggers = [schedule(service, first, reviewed) for _ in range(2)]
    publisher = "publish-only-deletion-test-secret"
    service.change_grant(TOKEN, "publisher", ["publish"], publisher)
    for action in (service.preview_workflow_deletion, service.delete_workflow):
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            action(publisher, RECIPE)
    preview = service.preview_workflow_deletion(TOKEN, RECIPE)
    original = service.triggers.delete_record
    calls = []

    def fail_after_delete(conn, actor, trigger_id):
        original(conn, actor, trigger_id)
        calls.append(trigger_id)
        if len(calls) == 2:
            raise RuntimeError("synthetic failure")

    monkeypatch.setattr(service.triggers, "delete_record", fail_after_delete)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        service.delete_workflow(TOKEN, RECIPE, preview["confirmation"])
    assert service.workflow_status(TOKEN, RECIPE)["deletedAt"] is None
    assert {t["id"] for t in service.triggers.list(TOKEN)["triggers"]} == {t["id"] for t in triggers}
    assert not any(e["action"] in ("trigger-delete", "workflow-delete")
                   for e in service.list_audit(TOKEN)["events"])


@needs_database
@pytest.mark.parametrize("operation", ["submit", "trigger"])
def test_delete_serializes_with_new_work(tmp_path, operation):
    service, _, _ = environment(tmp_path)
    first = publish(service)
    compatibility(service)
    reviewed = approval(service.workspace, RECIPE, first["revision"], first["planDigest"])
    barrier = Barrier(2)

    def attempt(action):
        barrier.wait(timeout=10)
        try:
            action()
            return "ok"
        except Diagnostic as exc:
            return exc.data["code"]

    start = (lambda: submit(service, first)) if operation == "submit" else (
        lambda: schedule(service, first, reviewed)
    )
    with ThreadPoolExecutor(2) as pool:
        deletion = pool.submit(attempt, lambda: service.delete_workflow(TOKEN, RECIPE))
        creation = pool.submit(attempt, start)
        results = deletion.result(), creation.result()
    blocked = "WORKFLOW_RUNS_ACTIVE" if operation == "submit" else "WORKFLOW_DELETE_CONFIRMATION"
    assert results in (("ok", "REVISION_NOT_FOUND" if operation == "submit" else "WORKFLOW_NOT_FOUND"), (blocked, "ok"))
