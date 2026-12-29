"""Visibility and cancellation boundaries for managed mail schedules."""


def visible(trigger, actor):
    return "mailConnection" not in trigger or trigger.get("owner") == actor


def managed_trigger(conn, workspace, trigger_id):
    if not trigger_id:
        return None
    row = conn.execute(
        "SELECT record FROM triggers WHERE workspace_id=%s AND id=%s "
        "AND record ? 'mailConnection'",
        (workspace, trigger_id),
    ).fetchone()
    return row["record"] if row else None


def visible_reference(workspace_column, trigger_column):
    # Both expressions are fixed, internal SQL identifiers at the call sites.
    return (
        "NOT EXISTS (SELECT 1 FROM triggers mail_trigger WHERE "
        f"mail_trigger.workspace_id={workspace_column} AND mail_trigger.id={trigger_column} "
        "AND mail_trigger.record ? 'mailConnection' "
        "AND mail_trigger.record->>'owner' IS DISTINCT FROM %s)"
    )
