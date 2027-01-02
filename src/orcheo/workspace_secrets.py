"""Encrypted workspace secrets for curated local MCP connections."""

import re

from .core import Diagnostic, new_id

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_secrets (
    workspace_id text REFERENCES workspaces, id text, name text NOT NULL,
    sealed text, revoked boolean NOT NULL DEFAULT false,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id,id), UNIQUE(workspace_id,name)
);
"""


class WorkspaceSecrets:
    def __init__(self, service):
        self.service = service

    def metadata(self, row):
        return {"id": row["id"], "name": row["name"], "revoked": row["revoked"],
                "created": row["created"].isoformat(), "updated": row["updated"].isoformat()}

    def list(self, token):
        with self.service.storage.transaction(snapshot=True) as (conn, _, _):
            self.service.authorize(conn, token, "administer")
            rows = conn.execute(
                "SELECT id,name,revoked,created,updated FROM workspace_secrets "
                "WHERE workspace_id=%s AND NOT revoked ORDER BY name", (self.service.workspace,))
            return [self.metadata(row) for row in rows]

    def change(self, token, *, id=None, name=None, value=None):
        if (not isinstance(value, str) or not value or len(value) > 65536
                           or "\x00" in value):
            raise Diagnostic("INVALID_WORKSPACE_SECRET")
        if id is None and (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", name)):
            raise Diagnostic("INVALID_WORKSPACE_SECRET")
        with self.service.storage.transaction(write=True) as (conn, _, _):
            actor = self.service.authorize(conn, token, "administer")
            workspace = self.service.workspace
            if id is None:
                if conn.execute("SELECT 1 FROM workspace_secrets WHERE workspace_id=%s AND name=%s",
                                (workspace, name)).fetchone():
                    raise Diagnostic("WORKSPACE_SECRET_NAME_IN_USE", exit_code=3)
                id = "secret_" + new_id()
                action = "workspace-secret-create"
            else:
                row = conn.execute("SELECT revoked FROM workspace_secrets WHERE workspace_id=%s AND id=%s",
                                   (workspace, id)).fetchone()
                if not row or row["revoked"]:
                    raise Diagnostic("WORKSPACE_SECRET_UNAVAILABLE", exit_code=3)
                action = "workspace-secret-rotate"
            sealed = self.service.remotes.seal(
                {"workspace": workspace, "id": id, "value": value})
            if name is not None:
                row = conn.execute(
                    "INSERT INTO workspace_secrets(workspace_id,id,name,sealed) VALUES (%s,%s,%s,%s) "
                    "RETURNING id,name,revoked,created,updated", (workspace, id, name, sealed)).fetchone()
            else:
                row = conn.execute(
                    "UPDATE workspace_secrets SET sealed=%s,revoked=%s,updated=clock_timestamp() "
                    "WHERE workspace_id=%s AND id=%s RETURNING id,name,revoked,created,updated",
                    (sealed, False, workspace, id)).fetchone()
            self.service.storage.audit(conn, actor, action, secretId=id)
            return self.metadata(row)

    def remove(self, token, id):
        """Delete the secret record. Existing bindings fail closed by ID."""
        with self.service.storage.transaction(write=True) as (conn, _, _):
            actor = self.service.authorize(conn, token, "administer")
            row = conn.execute(
                "DELETE FROM workspace_secrets WHERE workspace_id=%s AND id=%s RETURNING id",
                (self.service.workspace, id),
            ).fetchone()
            if not row:
                raise Diagnostic("WORKSPACE_SECRET_UNAVAILABLE", exit_code=3)
            self.service.storage.audit(conn, actor, "workspace-secret-remove", secretId=id)
            return {"id": id, "removed": True}

    def validate(self, conn, id):
        if not isinstance(id, str) or not re.fullmatch(r"secret_[0-9a-f]{32}", id):
            raise Diagnostic("WORKSPACE_SECRET_UNAVAILABLE", exit_code=3)
        row = conn.execute(
            "SELECT sealed,revoked FROM workspace_secrets WHERE workspace_id=%s AND id=%s",
            (self.service.workspace, id)).fetchone()
        if not row or row["revoked"] or not row["sealed"]:
            raise Diagnostic("WORKSPACE_SECRET_UNAVAILABLE", exit_code=3)
        return row["sealed"]

    def validate_bindings(self, conn, binding, profile, *, allow_pending=False):
        """Validate references without returning secret values."""
        requirements = profile.get("credentialRequirements")
        if requirements is not None:
            bindings = binding.get("secretBindings", {})
            names = {item["env"] for item in requirements}
            if not isinstance(bindings, dict) or set(bindings) - names or binding.get("secretId"):
                raise Diagnostic("INVALID_CONNECTION_CONFIG")
            for item in requirements:
                id = bindings.get(item["env"])
                if id is None and item["required"] and not allow_pending:
                    raise Diagnostic("WORKSPACE_SECRET_UNBOUND", exit_code=3)
                if id is not None:
                    self.validate(conn, id)
        elif profile.get("credentialEnv"):
            if binding.get("secretId") is None and not allow_pending:
                raise Diagnostic("WORKSPACE_SECRET_UNBOUND", exit_code=3)
            if binding.get("secretId") is not None:
                self.validate(conn, binding.get("secretId"))

    def unseal_value(self, conn, id):
        value = self.service.remotes.unseal(self.validate(conn, id))
        if value.get("workspace") != self.service.workspace or value.get("id") != id:
            raise Diagnostic("WORKSPACE_SECRET_UNAVAILABLE", exit_code=3)
        return value["value"]

    def resolve(self, conn, binding):
        if binding.get("credentialRef"):
            raise Diagnostic("WORKSPACE_SECRET_MIGRATION_REQUIRED", exit_code=3)
        name = binding.get("profile")
        profile = self.service.profiles.get(name, {}) if isinstance(name, str) else {}
        if "credentialRequirements" in profile:
            self.validate_bindings(conn, binding, profile)
            return {env: self.unseal_value(conn, id)
                    for env, id in binding.get("secretBindings", {}).items() if id is not None}
        if profile.get("credentialEnv"):
            self.validate_bindings(conn, binding, profile)
        id = binding.get("secretId")
        return self.unseal_value(conn, id) if id else None
