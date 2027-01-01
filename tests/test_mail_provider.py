"""Exercise the actual provider against an in-memory synthetic mailbox."""
from contextlib import contextmanager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
import imaplib
import io
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from orcheo.core import Diagnostic
from legacy_mail_adapter import create_app
from orcheo.mail_contracts import Grant, Refused, TOOLS, execute
from orcheo.mail_provider import (HEADER_BATCH, MAX_HEADER, MAX_MESSAGE, SEARCH_BYTES,
                                  SEARCH_COMMANDS, SEARCH_SECONDS, DeadlineReader, MailProvider, PinnedIMAP)
from orcheo.remote import decode


class Mailbox:
    capabilities = ("UIDPLUS", "MOVE")

    def __init__(self):
        message = EmailMessage()
        message["From"] = "allowed@example.invalid"
        message["To"] = "owner@example.invalid"
        message["Subject"] = "Synthetic report"
        message["Message-ID"] = "<one@example.invalid>"
        message.set_content("Report text")
        message.add_attachment(b"attachment text", maintype="text", subtype="plain", filename="report.txt")
        self.folders = {"INBOX": {"1": (message.as_bytes(policy=policy.SMTP), "")},
                        "Drafts": {}, "Sent": {}, "Trash": {}}
        self.folder = "INBOX"
        self.commands = []

    def select(self, folder, readonly):
        self.folder = folder.strip('"')
        self.commands.append(("select", self.folder, readonly))
        return ("OK", [b"1"]) if self.folder in self.folders else ("NO", [])

    def response(self, name):
        if name == "UIDNEXT":
            return name, [str(max(map(int, self.folders[self.folder]), default=0) + 1).encode()]
        return name, [b"1"]

    def list(self):
        return "OK", [f'(\\HasNoChildren) "/" "{f}"'.encode() for f in self.folders]

    def append(self, folder, flags, date, data):
        items = self.folders[folder.strip('"')]
        uid = str(max(map(int, items), default=0) + 1)
        items[uid] = (data, flags)
        return "OK", []

    def uid(self, command, *args):
        self.commands.append((command, *args))
        items = self.folders[self.folder]
        if command == "SEARCH":
            low, high = map(int, args[-1].split(":"))
            return "OK", [" ".join(uid for uid in items if low <= int(uid) <= high).encode()]
        uid = args[0]
        if command == "FETCH" and "BODY.PEEK[HEADER]<" in args[1]:
            data = []
            for value in uid.split(","):
                if value not in items:
                    continue
                raw, _ = items[value]
                header = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                header = header[:MAX_HEADER]
                prefix = (f"1 (UID {value} RFC822.SIZE {len(raw)} "
                          f"BODY[HEADER]<0> {{{len(header)}}}").encode()
                data.extend([(prefix, header), b")"])
            return "OK", data
        if command == "FETCH" and "BODY.PEEK[]<" in args[1]:
            if uid not in items:
                return "NO", []
            raw, _ = items[uid]
            literal = raw[:MAX_MESSAGE]
            prefix = (f"1 (UID {uid} RFC822.SIZE {len(raw)} "
                      f"BODY[]<0> {{{len(literal)}}}").encode()
            return "OK", [(prefix, literal), b")"]
        if uid not in items:
            return "NO", []
        raw, flags = items[uid]
        if command == "FETCH":
            query = args[1]
            if query == "(RFC822.SIZE)":
                return "OK", [f"1 (RFC822.SIZE {len(raw)})".encode()]
            if query == "(FLAGS)":
                return "OK", [flags.encode()]
            if query == "(BODY.PEEK[HEADER])":
                raw = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            return "OK", [(b"1 (BODY[])", raw)]
        if command == "STORE":
            items[uid] = (raw, flags + args[2])
            return "OK", []
        if command == "EXPUNGE":
            del items[uid]
            return "OK", []
        if command in ("MOVE", "COPY"):
            target = self.folders[args[1].strip('"')]
            new_uid = str(max(map(int, target), default=0) + 1)
            target[new_uid] = (raw, flags)
            if command == "MOVE":
                del items[uid]
            return "OK", []
        raise AssertionError(command)


class SMTP:
    def __init__(self):
        self.sent = []

    def send_message(self, message, from_addr, to_addrs):
        self.sent.append((message.as_bytes(policy=policy.SMTP), from_addr, list(to_addrs)))
        return {}


def test_read_draft_reply_send_and_organize():
    mailbox, smtp = Mailbox(), SMTP()
    config = {"address": "owner@example.invalid", "imap": {}, "smtp": {},
              "draftsFolder": "Drafts", "sentFolder": "Sent", "trashFolder": "Trash"}
    provider = MailProvider({("ws", "box"): config}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS),
                  ("allowed@example.invalid",))

    @contextmanager
    def imap(_, **kwargs):
        yield mailbox

    @contextmanager
    def connect_smtp(_):
        yield smtp

    provider.imap, provider.smtp = imap, connect_smtp

    def call(name, **args):
        return execute(provider, grant, name, args)

    assert len(call("list_email_folders")["folders"]) == 4
    search = call("search_emails", folder="INBOX", limit=10)
    mid = search["items"][0]["messageId"]
    message = call("get_email", messageId=mid)
    assert message["bodyText"].strip() == "Report text"
    attachment = message["attachments"][0]["attachmentId"]
    assert call("read_email_attachment", attachmentId=attachment)["text"] == "attachment text"
    assert call("download_email_attachment", attachmentId=attachment)["contentBase64"]
    assert len(call("get_email_thread", messageId=mid, limit=10)["messages"]) == 1
    assert not smtp.sent
    assert call("mark_emails_read", messageIds=[mid])["items"][0]["status"] == "changed"
    assert call("mark_emails_unread", messageIds=[mid])["items"][0]["status"] == "changed"
    assert call("reply_to_email", messageId=mid, bodyText="Reply")["status"] == "accepted"
    assert len(smtp.sent) == 1
    assert call("save_email_draft", to=["allowed@example.invalid"], subject="Draft",
                bodyText="Draft body")["status"] == "saved"
    draft = call("search_emails", folder="Drafts", limit=10)["items"][0]["messageId"]
    sent = call("send_email_draft", messageId=draft)
    assert sent["status"] == "accepted" and sent["draftRemoved"] is True
    assert len(smtp.sent) == 2 and not mailbox.folders["Drafts"]
    assert call("forward_email", messageId=mid, to=["allowed@example.invalid"])["status"] == "accepted"
    assert len(smtp.sent) == 3
    invitation = EmailMessage()
    invitation["From"] = "allowed@example.invalid"
    invitation.set_content("Invitation")
    invitation.add_alternative(
        "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:one@example.invalid\r\n"
        "ORGANIZER:mailto:allowed@example.invalid\r\nSUMMARY:Meeting\r\nEND:VEVENT\r\nEND:VCALENDAR",
        subtype="calendar",
    )
    mailbox.folders["INBOX"]["2"] = (invitation.as_bytes(policy=policy.SMTP), "")
    invite_id = provider.message_id(grant, "INBOX", "1", "2")
    assert call("get_email_event_details", messageId=invite_id)["calendarInvites"][0]["summary"] == "Meeting"
    assert call("respond_to_email_invitation", messageId=invite_id, response="accepted")["status"] == "accepted"
    assert len(smtp.sent) == 4
    assert call("manage_email_messages", messageIds=[mid], action="delete")["items"][0]["status"] == "changed"
    assert any("BODY.PEEK" in str(c) for c in mailbox.commands)


def test_published_mail_recipient_must_be_literal():
    import pytest
    from pathlib import Path
    from orcheo.catalog import Catalog
    from orcheo.compiler import compile_source
    from orcheo.core import Diagnostic
    from orcheo.mail_contracts import catalog
    from orcheo.remote import manifest

    package = manifest("mail_ops", "ops-mail", {t["name"]: t for t in catalog()})
    catalogs = Catalog([package])
    source = (Path(__file__).resolve().parents[1] / "project/examples/mail_report.py").read_text()
    compile_source(source, "mail_report.py", catalogs)
    dynamic = source.replace('to=["reports@example.invalid"]', 'to=[state.summary]')
    with pytest.raises(Diagnostic) as exc:
        compile_source(dynamic, "mail_report.py", catalogs)
    assert exc.value.data["code"] == "LITERAL_ARGUMENT_REQUIRED"


def test_mail_recipient_default_is_pinned_to_the_reviewed_plan():
    from pathlib import Path

    from orcheo.catalog import Catalog
    from orcheo.compiler import compile_source, effective_inputs
    from orcheo.core import Diagnostic
    from orcheo.mail_contracts import catalog
    from orcheo.remote import manifest
    from orcheo.stalwart import DirectSession

    package = manifest("mail_ops", "ops-mail", {t["name"]: t for t in catalog()})
    catalogs = Catalog([package])
    source = (Path(__file__).resolve().parents[1] / "project/examples/mail_report.py").read_text()
    source = source.replace('to=["reports@example.invalid"]', 'to=[state.recipient]')
    source = source.replace('inputs={', 'inputs={"recipient": str, ')
    with pytest.raises(Diagnostic, match="LITERAL_ARGUMENT_REQUIRED"):
        compile_source(source, catalog=catalogs)
    first = compile_source(source, catalog=catalogs, defaults={"recipient": "first@example.invalid"})
    second = compile_source(source, catalog=catalogs, defaults={"recipient": "second@example.invalid"})
    args = first.plan["steps"]["notify"]["args"]
    assert args["to"] == ["first@example.invalid"]
    assert first.digest != second.digest
    effective_inputs(first.plan, {"summary": "Report"})
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        effective_inputs(first.plan, {"summary": "Report", "recipient": "second@example.invalid"})
    assert DirectSession.workflow_recipients(first.plan["steps"]["notify"], args) == ["first@example.invalid"]


@pytest.mark.parametrize("command,action", [("STORE", "flag"), ("MOVE", "delete"),
                                            ("EXPUNGE", "delete")])
def test_uncertain_mutations_are_mcp_errors(mail_grants, command, action):
    mailbox = Mailbox()
    if command == "EXPUNGE":
        mailbox.capabilities = ("UIDPLUS",)
    original_uid = mailbox.uid

    def disconnect(operation, *args):
        result = original_uid(operation, *args)
        if operation == command:
            raise imaplib.IMAP4.abort("private provider detail")
        return result

    mailbox.uid = disconnect
    provider = MailProvider({("ws", "box"): {"imap": {}, "trashFolder": "Trash"}}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())

    @contextmanager
    def imap(_):
        yield mailbox

    provider.imap = imap
    grants = mail_grants()
    token = "a" * 40
    grants.issue(token, grant)
    ids = [provider.message_id(grant, "INBOX", "1", uid) for uid in ("1", "2")]
    with TestClient(create_app(grants, provider)) as client:
        response = client.post("/mcp", headers={"Authorization": "Bearer " + token}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "manage_email_messages", "arguments": {"messageIds": ids, "action": action}},
        })
    assert response.status_code == 200 and "private provider detail" not in response.text
    reply = response.json()["result"]
    assert reply["isError"] is True
    assert [item["status"] for item in reply["structuredContent"]["items"]] == [
        "failed_or_unknown", "not_attempted"]
    with pytest.raises(Diagnostic) as exc:
        decode(reply)
    assert exc.value.data["code"] == "MCP_TOOL_ERROR"


def test_send_draft_preserves_html_and_attachments():
    mailbox, smtp = Mailbox(), SMTP()
    config = {"address": "owner@example.invalid", "imap": {}, "draftsFolder": "Drafts"}
    provider = MailProvider({("ws", "box"): config}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS),
                  ("allowed@example.invalid",))

    @contextmanager
    def imap(_):
        yield mailbox

    @contextmanager
    def connect_smtp(_):
        yield smtp

    provider.imap, provider.smtp = imap, connect_smtp
    execute(provider, grant, "save_email_draft", {
        "to": ["allowed@example.invalid"], "subject": "Draft", "bodyText": "Plain",
        "bodyHtml": "<p>Formatted only</p>", "attachments": [{"filename": "a.txt",
        "contentType": "text/plain", "contentBase64": "YXR0YWNoZWQ="}],
    })
    draft = provider.message_id(grant, "Drafts", "1", "1")
    execute(provider, grant, "send_email_draft", {"messageId": draft})
    message = BytesParser(policy=policy.default).parsebytes(smtp.sent[0][0])
    assert message.get_body(("plain",)).get_content().strip() == "Plain"
    assert message.get_body(("html",)).get_content().strip() == "<p>Formatted only</p>"
    assert next(message.iter_attachments()).get_payload(decode=True) == b"attached"


def test_thread_from_reply_includes_ancestors_and_siblings():
    mailbox = Mailbox()
    provider = MailProvider({("ws", "box"): {"imap": {}, "sentFolder": "Sent"}}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())

    def add(folder, uid, mid, refs=None, reply=None):
        message = EmailMessage()
        message["Message-ID"] = f"<{mid}@example.invalid>"
        if refs:
            message["References"] = " ".join(f"<{ref}@example.invalid>" for ref in refs)
        if reply:
            message["In-Reply-To"] = f"<{reply}@example.invalid>"
        message.set_content("Synthetic")
        mailbox.folders[folder][uid] = (message.as_bytes(policy=policy.SMTP), "")

    add("INBOX", "2", "reply", reply="one")
    add("Sent", "1", "sibling", refs=["one"])
    add("Sent", "2", "unrelated")

    @contextmanager
    def imap(_):
        yield mailbox

    provider.imap = imap
    reply = provider.message_id(grant, "INBOX", "1", "2")
    messages = execute(provider, grant, "get_email_thread", {"messageId": reply, "limit": 10})["messages"]
    assert {m["internetMessageId"] for m in messages} == {
        "<one@example.invalid>", "<reply@example.invalid>", "<sibling@example.invalid>"}


@pytest.mark.parametrize("operation", ["get_email_thread", "find_email_contacts"])
def test_scan_batches_headers_and_bounds_command_count(operation):
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    mailbox.folders["INBOX"] = {str(i): raw for i in range(1, 201)}
    mailbox.folders["Sent"] = {str(i): raw for i in range(1, 201)}
    provider = MailProvider({("ws", "box"): {"imap": {}, "sentFolder": "Sent"}}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())

    @contextmanager
    def imap(_):
        yield mailbox

    provider.imap = imap
    if operation == "get_email_thread":
        args = {"messageId": provider.message_id(grant, "INBOX", "1", "1"), "limit": 1}
    else:
        args = {"query": "allowed", "limit": 1}
    result = execute(provider, grant, operation, args)
    assert len(result["messages" if operation == "get_email_thread" else "contacts"]) == 1
    if operation == "find_email_contacts":
        assert result["contacts"][0]["messages"] == 400
    fetches = [c for c in mailbox.commands if c[0] == "FETCH"]
    assert len(fetches) == 400 // HEADER_BATCH + (2 if operation == "get_email_thread" else 0)
    batches = [c for c in fetches if "BODY.PEEK[HEADER]<" in c[2]]
    assert len(batches) == 400 // HEADER_BATCH
    assert all(len(c[1].split(",")) <= HEADER_BATCH for c in batches)
    assert all(c[2] == f"(UID RFC822.SIZE BODY.PEEK[HEADER]<0.{MAX_HEADER}>)" for c in batches)
    assert all(c[2] for c in mailbox.commands if c[0] == "select")
    assert not any(c[0] in ("STORE", "EXPUNGE", "MOVE") for c in mailbox.commands)


@pytest.mark.parametrize("fault", ["status", "missing", "duplicate", "foreign", "size",
                                   "length", "oversize", "trailer", "metadata", "truncated"])
def test_batched_headers_reject_invalid_responses(fault):
    raw = b"Subject: synthetic\r\n\r\n"
    size = len(raw)
    uid = b"1"
    declared = len(raw)
    trailer = b")"
    if fault == "foreign":
        uid = b"2"
    if fault == "size":
        size = MAX_MESSAGE + 1
    if fault == "length":
        declared += 1
    if fault == "oversize":
        raw = b"x" * (MAX_HEADER + 1)
        size = declared = len(raw)
    if fault == "truncated":
        raw = b"x" * MAX_HEADER
        size = declared = len(raw)
    if fault == "trailer":
        trailer = b"broken"
    prefix = b"1 (UID " + uid + b" RFC822.SIZE " + str(size).encode() + b" "
    if fault == "metadata":
        prefix = b"1 (UID 1 UID 1 "
    prefix += b"BODY[HEADER]<0> {" + str(declared).encode() + b"}"
    data = [(prefix, raw), trailer]
    if fault == "missing":
        data = []
    if fault == "duplicate":
        data *= 2

    class Client:
        def uid(self, *_):
            return ("NO" if fault == "status" else "OK"), data

    client = Client()
    with pytest.raises(Refused):
        MailProvider({}, b"k" * 32).fetch_headers(client, [b"1"])
    assert client.literal_limit == MAX_MESSAGE


def test_imap_literal_limit_applies_before_reading(monkeypatch):
    client = PinnedIMAP.__new__(PinnedIMAP)
    client.literal_limit = MAX_HEADER
    client.literal_budget = 10
    closed = []
    monkeypatch.setattr(client, "shutdown", lambda: closed.append(True))
    monkeypatch.setattr(imaplib.IMAP4, "read", lambda _, size: b"x" * size)
    assert client.read(6) == b"xxxxxx"
    assert client.literal_budget == 4
    with pytest.raises(imaplib.IMAP4.abort):
        client.read(5)
    assert closed == [True]


def test_batched_headers_preserve_order_and_large_supported_headers():
    mailbox = Mailbox()
    mailbox.folders["INBOX"]["2"] = (
        b"X-Padding: " + b"x" * 100000 + b"\r\nSubject: second\r\n\r\nbody", "")
    original_uid = mailbox.uid

    def reversed_responses(*args):
        status, data = original_uid(*args)
        if args[0] == "FETCH":
            data = [part for pair in reversed(list(zip(data[::2], data[1::2]))) for part in pair]
        return status, data

    mailbox.uid = reversed_responses
    messages = MailProvider({}, b"k" * 32).fetch_headers(mailbox, [b"2", b"1"])
    assert [uid for uid, _ in messages] == [b"2", b"1"]
    assert messages[0][1]["Subject"] == "second"


@pytest.mark.parametrize("recurrence", ["RECURRENCE-ID;VALUE=DATE:20261228",
                                       "RECURRENCE-ID;TZID=Europe/Amsterdam:20261228T120000"])
def test_invitation_reply_preserves_instance_and_sequence(recurrence):
    mailbox, smtp = Mailbox(), SMTP()
    provider = MailProvider({("ws", "box"): {"imap": {}, "address": "owner@example.invalid"}}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS),
                  ("allowed@example.invalid",))
    message = EmailMessage()
    message.set_content("Invitation")
    message.add_alternative(
        "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:one@example.invalid\r\n"
        "SEQUENCE:7\r\n" + recurrence + "\r\nORGANIZER:mailto:allowed@example.invalid\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n", subtype="calendar")
    mailbox.folders["INBOX"]["2"] = (message.as_bytes(policy=policy.SMTP), "")

    @contextmanager
    def imap(_):
        yield mailbox

    @contextmanager
    def connect_smtp(_):
        yield smtp

    provider.imap, provider.smtp = imap, connect_smtp
    mid = provider.message_id(grant, "INBOX", "1", "2")
    execute(provider, grant, "respond_to_email_invitation", {"messageId": mid, "response": "accepted"})
    reply = BytesParser(policy=policy.default).parsebytes(smtp.sent[0][0])
    calendar = next(p for p in reply.walk() if p.get_content_type() == "text/calendar").get_content()
    assert "SEQUENCE:7" in calendar and recurrence in calendar

    bad = message.as_bytes(policy=policy.SMTP).replace(b"SEQUENCE:7", b"SEQUENCE:invalid")
    mailbox.folders["INBOX"]["2"] = (bad, "")
    with pytest.raises(Refused):
        execute(provider, grant, "respond_to_email_invitation", {"messageId": mid, "response": "accepted"})
    assert len(smtp.sent) == 1


def test_search_paginates_sparse_uids_and_handles_expunges():
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    mailbox.folders["INBOX"] = {uid: raw for uid in ("1", "4001", "10005", "20006")}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    original_uid = mailbox.uid

    def expunge(operation, *args):
        if operation == "FETCH" and "10005" in args[0].split(","):
            mailbox.folders["INBOX"].pop("10005", None)
        return original_uid(operation, *args)

    mailbox.uid = expunge
    found, cursor, pages = [], None, 0
    while True:
        args = {"folder": "INBOX", "limit": 2}
        if cursor:
            args["cursor"] = cursor
        result = provider.search(mailbox, grant, args)
        found.extend(provider.unseal(grant, item["messageId"], "message")[2] for item in result["items"])
        cursor = result["nextCursor"]
        pages += 1
        assert pages < 10
        if not cursor:
            break
    assert found == ["20006", "4001", "1"]
    assert pages >= 2
    for command, *args in mailbox.commands:
        if command == "SEARCH":
            low, high = map(int, args[-1].split(":"))
            assert 0 < high - low + 1 <= 1000


def test_search_batches_headers_and_resumes_without_duplicates():
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    mailbox.folders["INBOX"] = {str(i): raw for i in range(1, 201)}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 50}
    page = provider.search(mailbox, grant, args)
    commands = [c for c in mailbox.commands if c[0] in ("SEARCH", "FETCH")]
    assert len(commands) == 1 + 7
    assert all(len(c[1].split(",")) <= HEADER_BATCH for c in commands if c[0] == "FETCH")
    seen = [provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"]]
    while page["nextCursor"]:
        page = provider.search(mailbox, grant, {**args, "cursor": page["nextCursor"]})
        seen.extend(provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"])
    assert seen == [str(i) for i in range(200, 0, -1)]


def test_attachment_search_has_bounded_commands_and_resumes():
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    plain = b"Subject: plain\r\n\r\nSynthetic body", ""
    mailbox.folders["INBOX"] = {str(i): raw for i in range(2, 201)}
    mailbox.folders["INBOX"]["1"] = plain
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 1, "hasAttachment": False}
    seen = []
    for _ in range(20):
        mailbox.commands.clear()
        page = provider.search(mailbox, grant, args)
        commands = [c for c in mailbox.commands if c[0] in ("SEARCH", "FETCH")]
        assert len(commands) <= SEARCH_COMMANDS
        assert all("BODY.PEEK[]" in c[2] for c in commands if c[0] == "FETCH")
        seen.extend(provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"])
        if not page["nextCursor"]:
            break
        assert page["nextCursor"] != args.get("cursor")
        args["cursor"] = page["nextCursor"]
    else:
        pytest.fail("search cursor did not terminate")
    assert seen == ["1"]


def test_attachment_search_byte_budget_resumes_before_unfetched_uid():
    mailbox = Mailbox()
    raw = b"Subject: large\r\n\r\n" + b"x" * (MAX_MESSAGE - 100)
    mailbox.folders["INBOX"] = {str(i): (raw, "") for i in range(1, 5)}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 50, "hasAttachment": False}
    page = provider.search(mailbox, grant, args)
    fetches = [c for c in mailbox.commands if c[0] == "FETCH"]
    assert len(fetches) == 1
    assert len(fetches) * len(raw) <= SEARCH_BYTES
    assert page["nextCursor"]
    ids = [provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"]]
    while page["nextCursor"]:
        page = provider.search(mailbox, grant, {**args, "cursor": page["nextCursor"]})
        ids.extend(provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"])
    assert ids == ["4", "3", "2", "1"]


@pytest.mark.parametrize("failure", ["no", "malformed"])
def test_attachment_search_retries_failed_fetch_without_losing_results(failure):
    mailbox = Mailbox()
    raw = b"Subject: synthetic\r\n\r\nBody", ""
    mailbox.folders["INBOX"] = {str(i): raw for i in range(1, 4)}
    original_uid = mailbox.uid
    failed = False

    def fail_once(command, *args):
        nonlocal failed
        if command == "FETCH" and args[0] == "2" and not failed:
            failed = True
            if failure == "no":
                return "NO", []
            return "OK", [b"malformed"]
        return original_uid(command, *args)

    mailbox.uid = fail_once
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 50, "hasAttachment": False}
    first = provider.search(mailbox, grant, args)
    assert [provider.unseal(grant, item["messageId"], "message")[2] for item in first["items"]] == ["3"]
    assert "skippedCount" not in first
    assert provider.unseal(grant, first["nextCursor"], "cursor")[2] == "3"
    resumed = provider.search(mailbox, grant, {**args, "cursor": first["nextCursor"]})
    assert [provider.unseal(grant, item["messageId"], "message")[2] for item in resumed["items"]] == ["2", "1"]
    assert resumed["nextCursor"] is None and "skippedCount" not in resumed


def test_attachment_search_refuses_failed_first_fetch_and_skips_validated_oversize():
    mailbox = Mailbox()
    mailbox.folders["INBOX"] = {"1": (b"Subject: large\r\n\r\n" + b"x" * MAX_MESSAGE, "")}
    original_uid = mailbox.uid
    mailbox.uid = lambda command, *args: ("NO", []) if command == "FETCH" else original_uid(command, *args)
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 50, "hasAttachment": False}
    with pytest.raises(Refused):
        provider.search(mailbox, grant, args)
    mailbox.uid = original_uid
    assert provider.search(mailbox, grant, args) == {"items": [], "nextCursor": None, "skippedCount": 1}


@pytest.mark.parametrize("full", [False, True])
def test_search_rejects_hostile_folded_headers_without_losing_uid(monkeypatch, full):
    import orcheo.mail_search_parse as parser

    hostile = b"Subject: " + b"=?utf-8?q?a?=\r\n " * 100_000 + b"\r\n\r\nbody"
    # The guard must run before the email package decodes any encoded words.
    with monkeypatch.context() as patch:
        patch.setattr(parser, "BytesParser", lambda **kw: pytest.fail("hostile header reached parser"))
        with pytest.raises(ValueError):
            parser.parse_section(hostile, full)

    mailbox = Mailbox()
    normal = b"Subject: normal\r\n\r\nbody", ""
    mailbox.folders["INBOX"] = {"3": normal, "2": (hostile, ""), "1": normal}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 10}
    if full:
        args["hasAttachment"] = False
    # Header-only fetches have their own size limit; use a folded header that
    # fits that limit while still exceeding the encoded-word limit.
    if not full:
        mailbox.folders["INBOX"]["2"] = (b"Subject: " + b"=?utf-8?q?a?=\r\n " * 1000 + b"\r\n\r\n", "")
    page = provider.search(mailbox, grant, args)
    assert [provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"]] == ["3"]
    assert provider.unseal(grant, page["nextCursor"], "cursor")[2] == "3"
    with pytest.raises(Refused):
        provider.search(mailbox, grant, {**args, "cursor": page["nextCursor"]})
    mailbox.folders["INBOX"]["2"] = normal
    resumed = provider.search(mailbox, grant, {**args, "cursor": page["nextCursor"]})
    assert [provider.unseal(grant, item["messageId"], "message")[2] for item in resumed["items"]] == ["2", "1"]
    assert resumed["nextCursor"] is None


def test_search_parser_timeout_keeps_unfinished_uid(monkeypatch):
    import subprocess
    import orcheo.mail_provider as module

    mailbox = Mailbox()
    raw = b"Subject: normal\r\n\r\nbody", ""
    mailbox.folders["INBOX"] = {str(i): raw for i in range(1, 4)}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    run = module.subprocess.run
    calls = []

    def timeout_second(*args, **kwargs):
        calls.append(kwargs["timeout"])
        if len(calls) == 2:
            raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        return run(*args, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", timeout_second)
    args = {"folder": "INBOX", "limit": 10, "hasAttachment": False}
    page = provider.search(mailbox, grant, args)
    assert all(0 < timeout <= SEARCH_SECONDS for timeout in calls)
    assert [provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"]] == ["3"]
    assert provider.unseal(grant, page["nextCursor"], "cursor")[2] == "3"
    resumed = provider.search(mailbox, grant, {**args, "cursor": page["nextCursor"]})
    assert [provider.unseal(grant, item["messageId"], "message")[2] for item in resumed["items"]] == ["2", "1"]


def test_search_rejects_excessive_mime_structure_before_parsing(monkeypatch):
    import orcheo.mail_search_parse as parser

    monkeypatch.setattr(parser, "BytesParser", lambda **kw: pytest.fail("complex MIME reached parser"))
    raw = b"Content-Type: message/rfc822\r\n\r\n" * 129 + b"Subject: nested\r\n\r\nbody"
    with pytest.raises(ValueError):
        parser.parse_section(raw, True)


def test_search_skips_a_uid_expunged_before_fetch():
    mailbox = Mailbox()
    original_uid = mailbox.uid

    def expunge(command, *args):
        if command == "FETCH":
            return "OK", [None]
        return original_uid(command, *args)

    mailbox.uid = expunge
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    result = provider.search(mailbox, grant, {"folder": "INBOX", "limit": 1})
    assert result == {"items": [], "nextCursor": None, "skippedCount": 1}


def test_slow_select_fails_without_repeating_cursor(monkeypatch):
    import orcheo.mail_provider as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    mailbox.folders["INBOX"] = {str(i): raw for i in range(1, 21)}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 1}
    first = provider.search(mailbox, grant, args)
    args["cursor"] = first["nextCursor"]
    assert args["cursor"]
    select = mailbox.select
    timeouts = []
    mailbox.sock = SimpleNamespace(gettimeout=lambda: 30, settimeout=timeouts.append)

    def slow_select(*a, **kw):
        assert timeouts[-1] <= SEARCH_SECONDS
        clock.now += SEARCH_SECONDS + 1
        return select(*a, **kw)

    mailbox.select = slow_select
    for _ in range(2):
        mailbox.commands.clear()
        with pytest.raises(TimeoutError):
            provider.search(mailbox, grant, args)
        assert [c[0] for c in mailbox.commands] == ["select"]
        assert timeouts[-1] == 30
    mailbox.select = select
    resumed = provider.search(mailbox, grant, args)
    assert resumed["items"] and resumed["nextCursor"] != args["cursor"]


def test_slow_drip_read_obeys_absolute_deadline(monkeypatch):
    import orcheo.mail_provider as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    timeouts = []
    client = PinnedIMAP.__new__(PinnedIMAP)
    client.sock = SimpleNamespace(settimeout=timeouts.append)
    client.search_deadline = SEARCH_SECONDS

    class Drip(io.RawIOBase):
        def readinto(self, buffer):
            clock.now += 4
            buffer[0] = ord("x")
            return 1

    with io.BufferedReader(DeadlineReader(client, Drip())) as stream:
        with pytest.raises(TimeoutError):
            stream.readline()
    assert timeouts == [10, 6, 6, 2, 2]


def test_search_returns_progress_when_budget_expires_between_commands(monkeypatch):
    import orcheo.mail_provider as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    mailbox.folders["INBOX"] = {str(i): raw for i in range(1, 4)}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    summary = provider.summary

    def slow_summary(*a):
        result = summary(*a)
        clock.now = SEARCH_SECONDS + 1
        return result

    monkeypatch.setattr(provider, "summary", slow_summary)
    page = provider.search(mailbox, grant, {"folder": "INBOX", "limit": 1})
    assert page["items"] and page["nextCursor"]
    monkeypatch.setattr(provider, "summary", summary)
    resumed = provider.search(mailbox, grant, {"folder": "INBOX", "limit": 3, "cursor": page["nextCursor"]})
    ids = [provider.unseal(grant, item["messageId"], "message")[2]
           for item in page["items"] + resumed["items"]]
    assert ids == ["3", "2", "1"]


def test_search_without_fetch_progress_fails_instead_of_repeating_cursor(monkeypatch):
    import orcheo.mail_provider as module

    ticks = iter([0, 0, 0, 0, 0, 10])
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    mailbox = Mailbox()
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    with pytest.raises(TimeoutError):
        provider.search(mailbox, grant, {"folder": "INBOX", "limit": 1})
    assert [c[0] for c in mailbox.commands] == ["select", "SEARCH"]


@pytest.mark.parametrize("timeout", ["socket", "after_fetch"])
@pytest.mark.parametrize("first_fetch", [False, True])
def test_search_fetch_timeout_preserves_only_completed_progress(monkeypatch, timeout, first_fetch):
    import orcheo.mail_provider as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    mailbox.folders["INBOX"] = {str(i): raw for i in range(1, 4)}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    original_uid = mailbox.uid
    failed_uid = "3" if first_fetch else "2"

    def slow_fetch(command, *args):
        if command == "FETCH" and args[0] == failed_uid:
            if timeout == "socket":
                raise TimeoutError("synthetic socket timeout")
            result = original_uid(command, *args)
            clock.now += SEARCH_SECONDS + 1
            return result
        return original_uid(command, *args)

    mailbox.uid = slow_fetch
    args = {"folder": "INBOX", "limit": 10, "hasAttachment": True}
    if first_fetch:
        with pytest.raises(TimeoutError):
            provider.search(mailbox, grant, args)
        return
    page = provider.search(mailbox, grant, args)
    ids = [provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"]]
    assert ids == ["3"]
    assert provider.unseal(grant, page["nextCursor"], "cursor")[2] == "3"
    mailbox.uid = original_uid
    resumed = provider.search(mailbox, grant, {**args, "cursor": page["nextCursor"]})
    ids.extend(provider.unseal(grant, item["messageId"], "message")[2] for item in resumed["items"])
    assert ids == ["3", "2", "1"]
    assert resumed["nextCursor"] is None


@pytest.mark.parametrize("timeout", ["socket", "after_search"])
def test_search_window_timeout_preserves_completed_progress(monkeypatch, timeout):
    import orcheo.mail_provider as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    mailbox.folders["INBOX"] = {"1": raw, "1001": raw}
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    original_uid = mailbox.uid

    def slow_search(command, *args):
        if command == "SEARCH" and args[-1] == "1:1":
            if timeout == "socket":
                raise TimeoutError("synthetic socket timeout")
            result = original_uid(command, *args)
            clock.now += SEARCH_SECONDS + 1
            return result
        return original_uid(command, *args)

    mailbox.uid = slow_search
    args = {"folder": "INBOX", "limit": 10}
    page = provider.search(mailbox, grant, args)
    assert [provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"]] == ["1001"]
    mailbox.uid = original_uid
    resumed = provider.search(mailbox, grant, {**args, "cursor": page["nextCursor"]})
    assert [provider.unseal(grant, item["messageId"], "message")[2] for item in resumed["items"]] == ["1"]
    assert resumed["nextCursor"] is None


@pytest.mark.parametrize("failure", ["literal", "abort", "socket"])
@pytest.mark.parametrize("first_fetch", [False, True])
def test_search_discards_failed_fetch_connection_and_resumes(failure, first_fetch):
    mailbox = Mailbox()
    raw = b"Subject: synthetic\r\n\r\nBody", ""
    mailbox.folders["INBOX"] = {str(i): raw for i in range(1, 4)}
    original_uid = mailbox.uid
    closed = []
    mailbox.abort = imaplib.IMAP4.abort
    mailbox.shutdown = lambda: closed.append(True)
    failed_uid = "3" if first_fetch else "2"

    def fail_fetch(command, *args):
        assert not closed, "a failed connection must not be reused"
        if command == "FETCH" and args[0] == failed_uid:
            if failure == "literal":
                # Exercise the actual literal limit before reading any bytes.
                PinnedIMAP.read(mailbox, mailbox.literal_limit + 1)
            if failure == "abort":
                raise imaplib.IMAP4.abort("synthetic EOF")
            raise ConnectionResetError("synthetic reset")
        return original_uid(command, *args)

    mailbox.uid = fail_fetch
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 10, "hasAttachment": False}
    if first_fetch:
        with pytest.raises((imaplib.IMAP4.abort, OSError)):
            provider.search(mailbox, grant, args)
    else:
        page = provider.search(mailbox, grant, args)
        assert [provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"]] == ["3"]
        assert provider.unseal(grant, page["nextCursor"], "cursor")[2] == "3"
        fresh = Mailbox()
        fresh.folders = mailbox.folders
        resumed = provider.search(fresh, grant, {**args, "cursor": page["nextCursor"]})
        assert [provider.unseal(grant, item["messageId"], "message")[2] for item in resumed["items"]] == ["2", "1"]
        assert resumed["nextCursor"] is None
    assert closed
    with pytest.raises(Refused):
        provider.search(mailbox, grant, args)


@pytest.mark.parametrize("failure", ["abort", "socket"])
@pytest.mark.parametrize("first_window", [False, True])
def test_search_discards_failed_window_connection_and_resumes(failure, first_window):
    mailbox = Mailbox()
    raw = mailbox.folders["INBOX"]["1"]
    mailbox.folders["INBOX"] = {"1": raw, "1001": raw}
    original_uid = mailbox.uid
    closed = []
    mailbox.shutdown = lambda: closed.append(True)
    failed_window = "2:1001" if first_window else "1:1"

    def fail_search(command, *args):
        assert not closed, "a failed connection must not be reused"
        if command == "SEARCH" and args[-1] == failed_window:
            if failure == "abort":
                raise imaplib.IMAP4.abort("synthetic malformed response")
            raise ConnectionResetError("synthetic reset")
        return original_uid(command, *args)

    mailbox.uid = fail_search
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 10}
    if first_window:
        with pytest.raises((imaplib.IMAP4.abort, OSError)):
            provider.search(mailbox, grant, args)
    else:
        page = provider.search(mailbox, grant, args)
        assert [provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"]] == ["1001"]
        assert provider.unseal(grant, page["nextCursor"], "cursor")[2] == "2"
        fresh = Mailbox()
        fresh.folders = mailbox.folders
        resumed = provider.search(fresh, grant, {**args, "cursor": page["nextCursor"]})
        assert [provider.unseal(grant, item["messageId"], "message")[2] for item in resumed["items"]] == ["1"]
        assert resumed["nextCursor"] is None
        assert ("SEARCH", None, "ALL", "UID", "1:1") in fresh.commands
    assert closed
    with pytest.raises(Refused):
        provider.search(mailbox, grant, args)


@pytest.mark.parametrize("slow", [False, True])
def test_search_closes_connection_without_waiting_for_logout(monkeypatch, slow):
    import orcheo.mail_provider as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setenv("SYNTHETIC_USER", "synthetic")
    monkeypatch.setenv("SYNTHETIC_PASSWORD", "synthetic")
    client = Mailbox()
    closed = []
    client.login = lambda *a: ("OK", [])
    client.shutdown = lambda: closed.append(True)
    client.logout = lambda: pytest.fail("search must not wait for LOGOUT")
    if slow:
        select = client.select
        def delayed(*a, **kw):
            clock.now += SEARCH_SECONDS + 1
            return select(*a, **kw)
        client.select = delayed
    monkeypatch.setattr(module, "PinnedIMAP", lambda *a, **kw: client)
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    def run():
        with provider.imap({"host": "example.invalid", "usernameEnv": "SYNTHETIC_USER",
                            "passwordEnv": "SYNTHETIC_PASSWORD"}, search=True) as connection:
            return provider.search(connection, grant, {"folder": "INBOX", "limit": 1})
    if slow:
        with pytest.raises(TimeoutError):
            run()
    else:
        assert run()["items"]
    assert closed == [True]


@pytest.mark.parametrize("login_seconds,select_seconds,expected", [(25, 8, "login"), (8, 4, "select"), (3, 4, "ok")])
def test_search_connection_and_selection_share_deadline(monkeypatch, login_seconds, select_seconds, expected):
    import orcheo.mail_provider as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setenv("SYNTHETIC_USER", "synthetic")
    monkeypatch.setenv("SYNTHETIC_PASSWORD", "synthetic")
    client = Mailbox()
    stages, timeouts = [], []
    client.sock = SimpleNamespace(gettimeout=lambda: 30, settimeout=timeouts.append)
    prepare_deadline = PinnedIMAP.prepare_deadline
    client.shutdown = lambda: stages.append("shutdown")
    client.logout = lambda: pytest.fail("search must not wait for LOGOUT")
    select = client.select

    def advance(stage, seconds):
        stages.append(stage)
        client.prepare_deadline()
        remaining = timeouts[-1]
        clock.now += min(seconds, remaining)
        client.prepare_deadline()

    def login(*args):
        advance("login", login_seconds)
        return "OK", []

    def slow_select(*args, **kwargs):
        advance("select", select_seconds)
        return select(*args, **kwargs)

    def connect(*args, deadline, **kwargs):
        assert deadline == SEARCH_SECONDS
        client.search_deadline = deadline
        return client

    client.login, client.select = login, slow_select
    monkeypatch.setattr(module, "PinnedIMAP", connect)
    # Keep the fake's deadline enforcement using the real method after patching.
    client.prepare_deadline = lambda: prepare_deadline(client)
    provider = MailProvider({("ws", "box"): {"imap": {"host": "example.invalid", "usernameEnv": "SYNTHETIC_USER",
                                                       "passwordEnv": "SYNTHETIC_PASSWORD"}}}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    if expected == "ok":
        assert provider.call("box", "search_emails", {"folder": "INBOX", "limit": 1}, grant)["items"]
    else:
        with pytest.raises(TimeoutError):
            provider.call("box", "search_emails", {"folder": "INBOX", "limit": 1}, grant)
    assert stages == (["login", "shutdown"] if expected == "login" else ["login", "select", "shutdown"])
    assert clock.now <= SEARCH_SECONDS


@pytest.mark.parametrize("stage", ["dns", "connect", "tls", "success"])
def test_connection_stages_share_one_deadline(monkeypatch, stage):
    import orcheo.mail_provider as module

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    calls = []

    def advance(name):
        calls.append(name)
        clock.now += 11 if name == stage else 3

    def resolve(*args, **kwargs):
        advance("dns")
        return [(2, 1, 6, "", ("8.8.8.8", 993))]

    class Socket:
        def settimeout(self, value):
            calls.append(("timeout", value))

        def connect(self, endpoint):
            advance("connect")

        def close(self):
            calls.append("close")

    sock = Socket()

    def wrap(value, **kwargs):
        assert value is sock
        advance("tls")
        return sock

    monkeypatch.setattr(module.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(module.socket, "socket", lambda *a: sock)
    client = PinnedIMAP.__new__(PinnedIMAP)
    client.host, client.port = "example.invalid", 993
    client.search_deadline = 10
    client.ssl_context = SimpleNamespace(wrap_socket=wrap)
    if stage == "success":
        assert client._create_socket(30) is sock
        assert calls == ["dns", ("timeout", 7), "connect", ("timeout", 4), ("timeout", 4), "tls"]
    else:
        with pytest.raises((Refused, TimeoutError)):
            client._create_socket(30)
        assert stage in calls
        if stage == "dns":
            assert "connect" not in calls
        elif stage == "connect":
            assert "tls" not in calls and "close" in calls
        else:
            assert "close" in calls


def test_stalled_resolver_wait_is_bounded(monkeypatch):
    import orcheo.mail_provider as module

    waits = []

    class EmptyQueue:
        def __init__(self, **kwargs):
            pass

        def get(self, timeout):
            waits.append(timeout)
            raise module.queue.Empty

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: 0))
    monkeypatch.setattr(module, "_RESOLVER_SLOTS", SimpleNamespace(acquire=lambda **kw: True))
    monkeypatch.setattr(module, "queue", SimpleNamespace(Queue=EmptyQueue, Empty=module.queue.Empty))
    monkeypatch.setattr(module.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: None))
    with pytest.raises(TimeoutError):
        module.resolve_addresses("example.invalid", 993, 10)
    assert waits == [10]


@pytest.mark.parametrize("phase", ["select", "search"])
@pytest.mark.parametrize("flood", ["literals", "lines"])
def test_unsolicited_responses_are_bounded_while_parsing(monkeypatch, phase, flood):
    import re
    import orcheo.mail_provider as module

    if flood == "literals":
        literal = b"x" * 4_000_000
        wire = (b"* 1 FETCH (BODY[] {4000000}\r\n" + literal + b")\r\n") * 3
    else:
        monkeypatch.setattr(module, "SEARCH_RESPONSES", 4)
        wire = b"* 1 EXISTS\r\n" * 100
    client = PinnedIMAP.__new__(PinnedIMAP)
    client._mode_ascii()
    client.file = io.BytesIO(wire)
    client.sock = SimpleNamespace(gettimeout=lambda: 30, settimeout=lambda _: None,
                                  shutdown=lambda _: None, close=lambda: None)
    closed_at = []

    def shutdown():
        closed_at.append(client.file.tell())
        PinnedIMAP.shutdown(client)

    client.shutdown = shutdown
    client.debug = 0
    client._cmd_log, client._cmd_log_idx, client._cmd_log_len = {}, 0, 10
    client.tagre = re.compile(b"never matches")
    client.untagged_responses = {}

    def flood_responses():
        while True:
            client._get_response()

    if phase == "select":
        client.select = lambda *a, **kw: flood_responses()
    else:
        client.select = lambda *a, **kw: ("OK", [])
        client.response = lambda name: (name, [b"11" if name == "UIDNEXT" else b"1"])
        client.uid = lambda *a: flood_responses()
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    with pytest.raises(imaplib.IMAP4.abort, match="response exceeds limit"):
        provider.search(client, grant, {"folder": "INBOX", "limit": 1})
    assert closed_at and closed_at[0] < len(wire)
    assert len(client.untagged_responses.get("FETCH" if flood == "literals" else "EXISTS", [])) <= 4


def test_page_reserves_wire_overhead_before_fetching_next_message():
    mailbox = Mailbox()
    raw = b"Subject: large\r\n\r\n" + b"x" * (MAX_MESSAGE - 100)
    mailbox.folders["INBOX"] = {str(i): (raw, "") for i in range(1, 4)}
    original_uid = mailbox.uid

    def counted_uid(command, *args):
        result = original_uid(command, *args)
        if command == "SEARCH":
            mailbox.inbound_bytes -= 100
        elif command == "FETCH":
            mailbox.inbound_bytes -= len(raw) + 100
        return result

    mailbox.uid = counted_uid
    provider = MailProvider({}, b"k" * 32)
    grant = Grant("ws", "box", "https://mail.example.invalid", "v1", tuple(TOOLS), ())
    args = {"folder": "INBOX", "limit": 50, "hasAttachment": False}
    seen = []
    for _ in range(3):
        page = provider.search(mailbox, grant, args)
        seen.extend(provider.unseal(grant, item["messageId"], "message")[2] for item in page["items"])
        assert len(page["items"]) == 1
        if not page["nextCursor"]:
            break
        assert page["nextCursor"] != args.get("cursor")
        args["cursor"] = page["nextCursor"]
    assert seen == ["3", "2", "1"]


def test_failed_login_closes_socket_if_logout_cannot_run(monkeypatch):
    import orcheo.mail_provider as module

    closed = []

    def fail(*args):
        raise TimeoutError()

    client = SimpleNamespace(login=fail, logout=fail, shutdown=lambda: closed.append(True))
    monkeypatch.setattr(module, "PinnedIMAP", lambda *a, **kw: client)
    monkeypatch.setenv("SYNTHETIC_USER", "synthetic")
    monkeypatch.setenv("SYNTHETIC_PASSWORD", "synthetic")
    with pytest.raises(TimeoutError):
        with MailProvider({}, b"k" * 32).imap({
            "host": "example.invalid", "usernameEnv": "SYNTHETIC_USER",
            "passwordEnv": "SYNTHETIC_PASSWORD",
        }):
            pytest.fail("login should fail")
    assert closed == [True]


def test_public_socket_tries_each_checked_address_with_one_deadline(monkeypatch):
    import orcheo.mail_provider as module

    clock = [0.0]
    sockets = []
    addresses = [(2, 1, 6, "", ("8.8.8.8", 993)), (2, 1, 6, "", ("1.1.1.1", 993))]

    class FakeSocket:
        def __init__(self, *args):
            self.closed = False
            self.timeouts = []
            sockets.append(self)

        def settimeout(self, value):
            self.timeouts.append(value)

        def connect(self, address):
            if address == addresses[0][4]:
                clock[0] += 4
                raise TimeoutError()
            self.address = address

        def close(self):
            self.closed = True

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(module, "socket", SimpleNamespace(socket=FakeSocket))
    monkeypatch.setattr(module, "resolve_addresses", lambda *args: addresses)
    connected = module.public_socket("mail.example.invalid", 993, 10)
    assert sockets[0].closed and sockets[0].timeouts == [5]
    assert connected is sockets[1] and connected.address == addresses[1][4]
    assert connected.timeouts == [6, 6] and not connected.closed
