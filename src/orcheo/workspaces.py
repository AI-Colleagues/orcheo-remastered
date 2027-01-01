"""Workspace discovery and creation within a shared deployment."""

import os

from .background import WORKSPACE_ID
from .core import Diagnostic, PermissionDenied
from .service import MCPToken, PERMISSIONS, token_hash


def valid_id(value):
    return isinstance(value, str) and len(value) <= 64 and bool(WORKSPACE_ID.fullmatch(value))


def service_for(workspace, *, development=False):
    if not valid_id(workspace):
        raise Diagnostic("INVALID_INPUT")
    from .cli import local_service

    service = local_service(workspace, development=development)
    service.development = development
    return service


def exists(storage):
    with storage.connect() as conn:
        return bool(conn.execute(
            "SELECT 1 FROM workspaces WHERE workspace_id=%s", (storage.workspace,)
        ).fetchone())


def existing(storage, ids):
    """Which of these workspaces the database holds."""
    with storage.connect() as conn:
        return {row["workspace_id"] for row in conn.execute(
            "SELECT workspace_id FROM workspaces WHERE workspace_id = ANY(%s)", (list(ids),)
        )}


def all_ids(storage):
    with storage.connect() as conn:
        return [row["workspace_id"] for row in conn.execute(
            "SELECT workspace_id FROM workspaces ORDER BY workspace_id"
        )]


def identity(service, token):
    """Resolve a verified console credential to its email or grant hash.

    An OAuth agent must never inherit the person's workspace creation rights.
    """
    if isinstance(token, MCPToken):
        raise PermissionDenied
    with service.storage.connect() as conn:
        caller = service.caller(conn, token)
        hashed = token_hash(token)
        direct = conn.execute(
            "SELECT 1 FROM api_keys WHERE workspace_id=%s AND token_hash=%s AND revoked IS NULL",
            (service.workspace, hashed),
        ).fetchone()
        if direct:
            return caller["actor"], None, hashed
        session = conn.execute(
            "SELECT email,token_hash,client_id FROM auth_sessions "
            "WHERE workspace_id=%s AND access_hash=%s",
            (service.workspace, hashed),
        ).fetchone()
        if not session or session["client_id"]:
            raise PermissionDenied
        return caller["actor"], session["email"], session["token_hash"]


def list_for(service, token):
    if not service.shared_workspaces:
        raise PermissionDenied
    _, email, hashed = identity(service, token)
    can_create = bool(email or "administer" in service.identify(token)["permissions"])
    with service.storage.connect() as conn:
        rows = conn.execute(
            """SELECT g.workspace_id,g.permissions,k.permissions AS key_permissions
               FROM grants g LEFT JOIN api_keys k ON k.workspace_id=g.workspace_id
                 AND k.actor=g.actor AND k.token_hash=%s AND k.revoked IS NULL
               WHERE (%s::text IS NOT NULL AND g.email=%s) OR k.id IS NOT NULL
               ORDER BY g.workspace_id""",
            (hashed, email, email),
        ).fetchall()
    return {
        "workspaces": [{"id": row["workspace_id"], "permissions": service.key_permissions(row)} for row in rows],
        "canCreate": (can_create and os.environ.get("ORCHEO_ALLOW_WORKSPACE_CREATION", "1") == "1"),
    }


def create(service, token, workspace):
    if not service.shared_workspaces or os.environ.get("ORCHEO_ALLOW_WORKSPACE_CREATION", "1") != "1":
        raise PermissionDenied
    if not valid_id(workspace):
        raise Diagnostic("INVALID_WORKSPACE_ID", exit_code=2)
    actor, email, hashed = identity(service, token)
    if not email and not hashed:
        raise PermissionDenied
    target = service_for(workspace, development=service.development)
    with service.storage.connect() as conn:
        caller = service.caller(conn, token)
        if not email and "administer" not in caller["permissions"]:
            raise PermissionDenied
    target.storage.initialize(actor, hashed, list(PERMISSIONS), email=email, migrate=False,
                              key_permissions=caller["permissions"] if hashed else None)
    return {"id": workspace}
