"""Only confirmed mailbox metadata is exposed to the Connections console."""

import json
from types import SimpleNamespace

from orcheo import stalwart
from orcheo.core import digest
from orcheo.remotes import Remotes, safe_remote, stalwart_display


def base_record():
    return {
        "id": "conn_one", "kind": "remote", "package": "stalwart",
        "url": "https://mail.example.invalid", "auth": "oauth", "policyVersion": "v1",
        "enabled": True, "disabledTools": [],
    }


def test_new_enrollment_exposes_only_confirmed_address(monkeypatch):
    monkeypatch.setenv("ORCHEO_STALWART_POLICIES", "{}")
    record = base_record()
    policy = stalwart.enrollment_profile("ws_one", record["url"])
    record.update({
        "directMailbox": {"workspaceId": "ws_one", "mailboxId": "mbx_one",
                          "policy": digest(policy), "enrollment": "a" * 32},
        "stalwartEnrollment": {"issuer": record["url"]},
    })
    assert stalwart_display(record, "ws_one") == {"email": None, "pending": True}
    record.update(stalwartSubject="private-subject", stalwartEnrollment={
        "issuer": record["url"], "address": "owner@example.invalid"})
    assert stalwart_display(record, "ws_one") == {"email": "owner@example.invalid", "pending": False}
    assert "private-subject" not in json.dumps(safe_remote(record))
    assert "stalwartEnrollment" not in safe_remote(record)
    assert stalwart_display(record, "ws_other") == {"email": None, "pending": False}


def test_legacy_profile_requires_confirmed_subject_and_valid_policy(monkeypatch):
    profile = {
        "issuer": "https://mail.example.invalid", "address": "Owner@Example.invalid",
        "clientId": "legacy", "clientSecretEnv": "SYNTHETIC_CLIENT_SECRET",
        "policy": "v1", "imap": {"host": "imap.example.invalid", "port": 993},
        "smtp": {"host": "smtp.example.invalid", "port": 587, "tls": "starttls"},
        "operations": ["get_email"], "recipients": [],
    }
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", json.dumps({"ws_one": {"ops": profile}}))
    record = {**base_record(), "directMailbox": stalwart.binding("ws_one", "ops")}
    assert stalwart_display(record, "ws_one") == {"email": None, "pending": True}
    record["stalwartSubject"] = "private-subject"
    assert stalwart_display(record, "ws_one") == {"email": profile["address"], "pending": False}
    monkeypatch.setenv("ORCHEO_STALWART_MAILBOXES", "{}")
    assert stalwart_display(record, "ws_one") == {"email": None, "pending": False}


def test_pending_adapter_state_does_not_expose_private_fields():
    record = {**base_record(), "mailboxPending": True, "stalwartSubject": "private-subject"}
    assert stalwart_display(record, "ws_one") is None
    view = safe_remote(record)
    assert view["mailboxPending"] is True
    assert "private-subject" not in json.dumps(view)


def test_unconfirmed_legacy_grant_is_not_shown_as_active():
    record = {**base_record(), "directMailbox": {"workspaceId": "ws_one", "mailboxId": "ops"}}
    remotes = SimpleNamespace(workspace="ws_one", latest=lambda *_: None, alias=lambda *_: "stalwart")
    view = Remotes.view(remotes, None, record, statuses={"conn_one": "active"})
    assert view["signIn"] == "required"
    assert view["stalwartMailbox"] == {"email": None, "pending": True}
