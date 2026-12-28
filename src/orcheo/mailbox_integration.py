"""Trusted mailbox adapter enrollment and dispatch verification.

The origin allowlist is operator configuration, never workflow input. The
adapter's HTTPS control endpoint authenticates the token and supplies the
binding. A connection record is immutable with respect to mailbox authority.
"""
from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

from .core import Diagnostic
from .mailbox_binding import (
    MailboxAuthority, MailboxPin, ServerMailboxConnection, TrustedAdapterBinding,
    _id, _origin, validate_dispatch, validate_enrollment,
)
from .remote import fetch


def denied():
    raise Diagnostic("MAILBOX_BINDING_INVALID", exit_code=3, reason="mismatch")


def configured():
    try:
        raw = json.loads(os.environ.get("ORCHEO_MAILBOX_ADAPTERS", "{}"))
        if not isinstance(raw, dict):
            denied()
        result = {}
        for origin, workspaces in raw.items():
            origin = _origin(origin)
            if origin in result or not isinstance(workspaces, dict) or not workspaces:
                denied()
            result[origin] = {}
            for workspace, boxes in workspaces.items():
                _id(workspace)
                if not isinstance(boxes, list) or not boxes:
                    denied()
                result[origin][workspace] = {_id(box) for box in boxes}
        return result
    except (ValueError, TypeError):
        denied()


def adapter_origin(url):
    try:
        parts = urlsplit(url)
        if parts.scheme != "https":
            return None
        host = parts.hostname or ""
        if ":" in host:
            host = "[" + host + "]"
        return _origin("https://" + host + (":" + str(parts.port) if parts.port else ""))
    except (ValueError, TypeError):
        denied()


def protected(url):
    origin = adapter_origin(url)
    return origin if origin in configured() else None


def check_challenge(challenge):
    if challenge.get("orcheo_mailbox") == "1":
        denied()


def check_session(record, session):
    # Older generic connections must not bypass mailbox enrollment.
    transport = getattr(session, "session", session)
    if getattr(transport, "server_info", {}).get("name") == "orcheo-mail" and "mailbox" not in record:
        denied()


def verified(url, authorization, workspace):
    origin = protected(url)
    if not origin or not authorization or not authorization.startswith("Bearer "):
        denied()
    parts = urlsplit(url)
    if parts.path != "/mcp" or parts.query or parts.fragment:
        denied()
    try:
        status, data = fetch(
            "GET", origin + "/.well-known/orcheo-mailbox-binding", server=url,
            headers={"Authorization": authorization},
        )
        if status != 200 or not isinstance(data, dict) or set(data) != {
            "workspaceId", "mailboxId", "adapterOrigin", "adapterPolicyVersion"
        }:
            denied()
        authority = MailboxAuthority(data["workspaceId"], data["mailboxId"],
                                     data["adapterOrigin"], data["adapterPolicyVersion"])
        if (authority.workspace_id != workspace or _origin(authority.adapter_origin) != origin
                or authority.mailbox_id not in configured()[origin].get(workspace, set())):
            denied()
        connection = ServerMailboxConnection("enrollment", authority, "enrollment", True, False)
        result = TrustedAdapterBinding(authority, False)
        validate_enrollment(connection, result, previous=None)
        return result
    except (KeyError, TypeError, ValueError):
        denied()


def record_authority(record):
    data = record.get("mailbox")
    if not isinstance(data, dict) or set(data) != {
        "workspaceId", "mailboxId", "adapterOrigin", "adapterPolicyVersion"
    }:
        denied()
    return MailboxAuthority(data["workspaceId"], data["mailboxId"], data["adapterOrigin"],
                            data["adapterPolicyVersion"])


def metadata(authority):
    return {"workspaceId": authority.workspace_id, "mailboxId": authority.mailbox_id,
            "adapterOrigin": _origin(authority.adapter_origin),
            "adapterPolicyVersion": authority.adapter_policy_version}


def enroll(url, authorization, workspace):
    binding = verified(url, authorization, workspace)
    return metadata(binding.authority)


def check_record(record, workspace):
    if record.get("mailboxPending"):
        denied()
    origin = protected(record["url"])
    if not origin and "mailbox" not in record:
        return
    if not origin or record.get("auth") not in ("token", "oauth"):
        denied()
    parts = urlsplit(record["url"])
    authority = record_authority(record)
    if (parts.path != "/mcp" or parts.query or authority.workspace_id != workspace
            or _origin(authority.adapter_origin) != origin
            or authority.mailbox_id not in configured()[origin].get(workspace, set())):
        denied()


def dispatch(record, workspace, authorization):
    check_record(record, workspace)
    if "mailbox" not in record:
        return
    authority = record_authority(record)
    connection = ServerMailboxConnection(record["id"], authority, record["policyVersion"],
                                         record["enabled"], False)
    pin = MailboxPin(record["id"], authority, record["policyVersion"])
    validate_dispatch(pin, connection, verified(record["url"], authorization, workspace))
