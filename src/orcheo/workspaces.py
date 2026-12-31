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
            "SELECT 1 FROM grants WHERE workspace_id=%s AND token_hash=%s",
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
    with service.storage.connect() as conn:
        rows = conn.execute(
            "SELECT workspace_id,actor,permissions FROM grants "
            "WHERE (%s::text IS NOT NULL AND email=%s) "
            "OR (%s::text IS NOT NULL AND token_hash=%s) ORDER BY workspace_id",
            (email, email, hashed, hashed),
        ).fetchall()
    return {
        "workspaces": [{"id": row["workspace_id"], "permissions": row["permissions"]} for row in rows],
        "canCreate": os.environ.get("ORCHEO_ALLOW_WORKSPACE_CREATION", "1") == "1",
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
    target.storage.initialize(actor, hashed, list(PERMISSIONS), email=email, migrate=False)
    return {"id": workspace}
