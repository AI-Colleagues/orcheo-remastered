"""Synthetic direct mailbox authorization, approval and scheduling tests."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from orcheo import mail_tools
from orcheo.core import Diagnostic
from orcheo.mail_contracts import Grant, Refused, TOOLS
from orcheo.mail_provider import MailProvider
from orcheo.mcp_server import Server, listing


class Memory:
    def __init__(self):
        self.claims = {}

    @contextmanager
    def transaction(self, **kwargs):
        yield self, {}, True

    def execute(self, query, values):
        if query.startswith("INSERT INTO stalwart_claims"):
            scope, fp = values[:4], values[4]
            if scope in self.claims:
                return SimpleNamespace(fetchone=lambda: None)
            self.claims[scope] = [fp, None]
            return SimpleNamespace(fetchone=lambda: {"key": scope[-1]})
        if query.startswith("SELECT fingerprint,result"):
            row = self.claims.get(tuple(values))
            return SimpleNamespace(fetchone=lambda: (
                {"fingerprint": row[0], "result": row[1]} if row else None))
        if query.startswith("UPDATE stalwart_claims"):
            self.claims[tuple(values[1:])][1] = values[0]
            return None
        raise AssertionError(query)


@pytest.fixture
def direct(monkeypatch):
    store = Memory()
    service = SimpleNamespace(workspace="ws_one", storage=store, lock_key=b"k" * 32)
    service.authorize = lambda conn, token, permission: (
        "actor" if permission in token else (_ for _ in ()).throw(Diagnostic("ACCESS_DENIED")))
    service.encrypt = lambda value: value
    service.decrypt = lambda value: value
    record = {"id": "conn", "package": "mail", "directMailbox": {"mailboxId": "ops"}, "policyVersion": "v1"}
    state = SimpleNamespace(calls=[], recipients=["allowed@example.invalid"], fail=False, enabled=True)

    def connection(service, conn, id, operation):
        if id != "conn" or not state.enabled:
            raise Diagnostic("ACCESS_DENIED")
        return record

    class Session:
        def admit_write(self):
            # The PostgreSQL integration test exercises the real pause fence.
            pass

        def provider(self):
            return SimpleNamespace(approval_recipients=lambda *args: list(state.recipients))

        def grant(self):
            return None

        def send_call(self, qualified, args):
            return args

        def call_result(self, args, qualified, **kwargs):
            state.calls.append((args, kwargs))
            if state.fail:
                raise OSError("private provider details")
            return {"status": "accepted"}

        def close(self):
            pass

    monkeypatch.setattr(mail_tools, "connection", connection)
    monkeypatch.setattr(mail_tools, "prepare", lambda *args: (Session(), "mail.send_email"))
    return service, state


def test_exact_approval_replay_revocation_and_unknown(direct):
    service, state = direct
    token = {"read", "execute"}
    body = {"connection": "conn", "arguments": {
        "to": ["allowed@example.invalid"], "subject": "Synthetic", "bodyText": "Example"},
        "requestKey": "request_key_00001"}
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        mail_tools.call(service, {"read"}, "send_email", {**body, "preview": True})
    preview = mail_tools.call(service, token, "send_email", {**body, "preview": True})
    approved = {**body, "approval": preview["approval"]}
    with pytest.raises(Diagnostic, match="MAIL_APPROVAL_INVALID"):
        mail_tools.call(service, token, "send_email", {
            **approved, "arguments": {**body["arguments"], "bodyText": "Changed"}})
    with pytest.raises(Diagnostic, match="MAIL_APPROVAL_INVALID"):
        mail_tools.call(service, token, "send_email", {
            **approved, "approval": {**preview["approval"], "recipients": ["other@example.invalid"]}})
    assert mail_tools.call(service, token, "send_email", approved) == {"status": "accepted"}
    assert mail_tools.call(service, token, "send_email", approved) == {"status": "accepted"}
    assert len(state.calls) == 1
    assert state.calls[0][1]["approved_recipients"] == ["allowed@example.invalid"]
    state.enabled = False
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        mail_tools.call(service, token, "send_email", approved)
    state.enabled = True
    second = {**body, "requestKey": "request_key_00002"}
    second["approval"] = mail_tools.call(service, token, "send_email", {**second, "preview": True})["approval"]
    state.fail = True
    for _ in range(2):
        with pytest.raises(Diagnostic, match="MAIL_WRITE_UNKNOWN") as exc:
            mail_tools.call(service, token, "send_email", second)
        assert "private" not in str(exc.value)
    assert len(state.calls) == 2


def test_recipient_policy_and_dispatch_snapshot():
    grant = Grant("ws", "ops", "https://mail.example.invalid", "v1", tuple(TOOLS),
                  ("allowed@example.invalid", "second@example.invalid"))
    provider = MailProvider({}, b"k" * 32)
    with pytest.raises(Refused):
        provider.approval_recipients(grant, "send_email", {"to": ["other@example.invalid"]})
    provider.approved_recipients = ["allowed@example.invalid"]
    provider.check_approved_recipients(["allowed@example.invalid"])
    with pytest.raises(Refused):
        provider.check_approved_recipients(["second@example.invalid"])


def test_discovery_uses_current_workspace_operations(monkeypatch):
    server = Server()
    monkeypatch.setattr(server, "api", lambda *args, **kwargs: {
        "mailboxes": [{"connection": "conn", "operations": ["get_email", "send_email"]}]})
    visible = {t.name for t in server.mail_visible(listing({"read", "execute", "token"}))}
    assert {"get_email", "send_email", "list_scheduled_emails", "cancel_scheduled_email"} <= visible
    monkeypatch.setattr(server, "api", lambda *args, **kwargs: {
        "mailboxes": [{"connection": "conn", "operations": ["get_email"]}]})
    visible = {t.name for t in server.mail_visible(listing({"read", "token"}))}
    assert "get_email" in visible
    assert "list_scheduled_emails" in visible
    assert "send_email" not in visible and "cancel_scheduled_email" not in visible
    monkeypatch.setattr(server, "api", lambda *args, **kwargs: {
        "mailboxes": [], "scheduled": False})
    visible = {t.name for t in server.mail_visible(listing({"read", "execute", "token"}))}
    assert {"list_scheduled_emails", "cancel_scheduled_email"} <= visible
    assert "send_email" not in visible
    def unavailable(*args, **kwargs):
        raise OSError("unavailable")
    monkeypatch.setattr(server, "api", unavailable)
    visible = {t.name for t in server.mail_visible(listing({"read", "execute", "token"}))}
    assert {"list_scheduled_emails", "cancel_scheduled_email"} <= visible
    assert "get_email" not in visible
    assert not (set(TOOLS) & {t.name for t in server.mail_visible(listing({"token"}))})


def test_derived_recipient_preview_uses_bound_arguments(direct):
    service, state = direct
    args = {"connection": "conn", "arguments": {"messageId": "opaque", "bodyText": "Example"},
            "requestKey": "request_key_00001", "preview": True}
    preview = mail_tools.call(service, {"read", "execute"}, "reply_to_email", args)
    state.recipients = ["second@example.invalid"]
    other = mail_tools.call(service, {"read", "execute"}, "reply_to_email", args)
    assert preview["approval"] != other["approval"]
    with pytest.raises(Diagnostic, match="MAIL_APPROVAL_INVALID"):
        mail_tools.call(service, {"read", "execute"}, "reply_to_email", {
            **args, "preview": False, "approval": {**preview["approval"], "recipients": state.recipients}})


def test_changed_reply_recipient_is_rejected_at_dispatch():
    from email import policy
    from email.message import EmailMessage
    from orcheo.mail_contracts import execute
    from test_mail_provider import Mailbox, SMTP

    mailbox, smtp = Mailbox(), SMTP()
    config = {"address": "owner@example.invalid", "imap": {}, "smtp": {}}
    provider = MailProvider({("ws", "ops"): config}, b"k" * 32)
    grant = Grant("ws", "ops", "https://mail.example.invalid", "v1", tuple(TOOLS),
                  ("allowed@example.invalid", "second@example.invalid"))

    @contextmanager
    def imap(_):
        yield mailbox

    @contextmanager
    def connect_smtp(_):
        yield smtp

    provider.imap, provider.smtp = imap, connect_smtp
    args = {"messageId": provider.message_id(grant, "INBOX", "1", "1"), "bodyText": "Reply"}
    provider.approved_recipients = provider.approval_recipients(grant, "reply_to_email", args)
    assert provider.approved_recipients == ["allowed@example.invalid"]
    changed = EmailMessage()
    changed["From"] = "second@example.invalid"
    changed["To"] = "owner@example.invalid"
    changed.set_content("Changed")
    mailbox.folders["INBOX"]["1"] = (changed.as_bytes(policy=policy.SMTP), "")
    with pytest.raises(Refused):
        execute(provider, grant, "reply_to_email", args)
    assert not smtp.sent


@pytest.mark.parametrize("operation", ["reply_to_email", "send_email_draft", "respond_to_email_invitation"])
def test_workflow_withholds_mailbox_derived_recipients(operation):
    from orcheo.stalwart import DirectSession

    with pytest.raises(Diagnostic, match="DISPATCH_WITHHELD"):
        DirectSession.workflow_recipients({"tool": "mail." + operation, "args": {}}, {})


@pytest.mark.parametrize("operation", ["send_email", "save_email_draft", "forward_email"])
def test_workflow_binds_reviewed_literal_recipients(operation):
    from orcheo.stalwart import DirectSession

    args = {"to": ["one@example.invalid"], "cc": ["two@example.invalid"]}
    definition = {"tool": "mail." + operation, "args": args}
    assert DirectSession.workflow_recipients(definition, args) == ["one@example.invalid", "two@example.invalid"]
    with pytest.raises(Diagnostic, match="DISPATCH_WITHHELD"):
        DirectSession.workflow_recipients(definition, {**args, "to": ["changed@example.invalid"]})
    with pytest.raises(Diagnostic, match="DISPATCH_WITHHELD"):
        DirectSession.workflow_recipients({**definition, "args": {"to": [{"$state": "recipient"}]}}, args)


def test_scheduled_send_binds_approval_and_never_repeats(direct, monkeypatch):
    service, state = direct
    scheduled = []
    monkeypatch.setattr(mail_tools, "validate_schedule", lambda *args: None)

    def create(*args):
        scheduled.append(args)
        return {"id": "schedule_one", "status": "pending"}

    monkeypatch.setattr(mail_tools, "create_schedule", create)
    token = {"read", "execute"}
    body = {"connection": "conn", "arguments": {
        "to": ["allowed@example.invalid"], "subject": "Synthetic", "bodyText": "Example"},
        "requestKey": "schedule_key_0001", "schedule": {"at": "2030-01-01T10:00:00Z"}}
    preview = mail_tools.call(service, token, "send_email", {**body, "preview": True})
    approved = {**body, "approval": preview["approval"]}
    with pytest.raises(Diagnostic, match="MAIL_APPROVAL_INVALID"):
        mail_tools.call(service, token, "send_email", {
            **approved, "schedule": {"at": "2030-01-02T10:00:00Z"}})
    with pytest.raises(Diagnostic, match="MAIL_APPROVAL_INVALID"):
        mail_tools.call(service, token, "send_email", {
            **approved, "arguments": {**body["arguments"], "to": ["other@example.invalid"]}})
    assert mail_tools.call(service, token, "send_email", approved)["id"] == "schedule_one"
    assert mail_tools.call(service, token, "send_email", approved)["id"] == "schedule_one"
    assert len(scheduled) == 1 and not state.calls
