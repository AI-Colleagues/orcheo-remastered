"""Exercise the actual provider against an in-memory synthetic mailbox."""
from contextlib import contextmanager
from email import policy
from email.message import EmailMessage

from orcheo.mail_adapter import Grant, TOOLS, execute
from orcheo.mail_provider import MailProvider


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
            return "OK", [" ".join(items).encode()]
        uid = args[0]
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
    def imap(_):
        yield mailbox

    @contextmanager
    def connect_smtp(_):
        yield smtp

    provider.imap, provider.smtp = imap, connect_smtp

    def call(name, **args):
        return execute(provider, grant, name, args)

    assert len(call("list_folders")["folders"]) == 4
    search = call("search_messages", folder="INBOX", limit=10)
    mid = search["items"][0]["messageId"]
    message = call("get_message", messageId=mid)
    assert message["bodyText"].strip() == "Report text"
    attachment = message["attachments"][0]["attachmentId"]
    assert call("read_attachment", attachmentId=attachment)["text"] == "attachment text"
    assert call("download_attachment", attachmentId=attachment)["contentBase64"]
    assert len(call("get_thread", messageId=mid, limit=10)["messages"]) == 1
    assert not smtp.sent
    assert call("mark_messages", messageIds=[mid], read=True)["items"][0]["status"] == "changed"
    assert call("reply_message", messageId=mid, bodyText="Reply")["status"] == "accepted"
    assert len(smtp.sent) == 1
    assert call("save_draft", to=["allowed@example.invalid"], subject="Draft",
                bodyText="Draft body")["status"] == "saved"
    draft = call("search_messages", folder="Drafts", limit=10)["items"][0]["messageId"]
    sent = call("send_draft", messageId=draft)
    assert sent["status"] == "accepted" and sent["draftRemoved"] is True
    assert len(smtp.sent) == 2 and not mailbox.folders["Drafts"]
    assert call("forward_message", messageId=mid, to=["allowed@example.invalid"])["status"] == "accepted"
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
    assert call("event_details", messageId=invite_id)["calendarInvites"][0]["summary"] == "Meeting"
    assert call("respond_invitation", messageId=invite_id, response="accepted")["status"] == "accepted"
    assert len(smtp.sent) == 4
    assert call("manage_messages", messageIds=[mid], action="delete")["items"][0]["status"] == "changed"
    assert any("BODY.PEEK" in str(c) for c in mailbox.commands)


def test_published_mail_recipient_must_be_literal():
    import pytest
    from pathlib import Path
    from orcheo.catalog import Catalog
    from orcheo.compiler import compile_source
    from orcheo.core import Diagnostic
    from orcheo.mail_adapter import catalog
    from orcheo.remote import manifest

    package = manifest("mail_ops", "ops-mail", {t["name"]: t for t in catalog()})
    catalogs = Catalog([package])
    source = (Path(__file__).resolve().parents[1] / "project/examples/mail_report.py").read_text()
    compile_source(source, "mail_report.py", catalogs)
    dynamic = source.replace('to=["reports@example.invalid"]', 'to=[state.summary]')
    with pytest.raises(Diagnostic) as exc:
        compile_source(dynamic, "mail_report.py", catalogs)
    assert exc.value.data["code"] == "LITERAL_ARGUMENT_REQUIRED"
