"""Read from a loopback-only synthetic IMAP mailbox over real TLS."""
import base64
import ipaddress
import socket
import socketserver
import ssl
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage

import pytest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from orcheo.mail_contracts import Grant
from orcheo.mail_provider import MailProvider


@pytest.mark.parametrize("oauth", [False, True])
def test_imap_tls_mailbox_workflows_and_peek(tmp_path, monkeypatch, oauth):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem = tmp_path / "imap.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    monkeypatch.setenv("TEST_IMAP_USER", "synthetic")
    monkeypatch.setenv("TEST_IMAP_PASSWORD", "synthetic")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(pem)
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "sender@example.invalid"
    message["Subject"] = "Synthetic"
    message["Message-ID"] = "<one@example.invalid>"
    message.set_content("Test body")
    message.add_attachment(b"Text attachment", maintype="text", subtype="plain", filename="test.txt")
    folders = {"INBOX": {"1": [message.as_bytes(), ""]}, "Drafts": {}, "Trash": {}}
    commands, peek_commands, auth = [], [], []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            folder = "INBOX"
            self.wfile.write(b"* OK synthetic IMAP\r\n")
            while line := self.rfile.readline(65537):
                tag, _, command = line.strip().partition(b" ")
                verb = command.split(b" ", 1)[0].upper()
                commands.append(verb)
                if verb == b"CAPABILITY":
                    self.wfile.write(b"* CAPABILITY IMAP4rev1 UIDPLUS MOVE AUTH=XOAUTH2\r\n")
                elif verb in (b"EXAMINE", b"SELECT"):
                    folder = command.split(b" ", 1)[1].strip(b'"').decode()
                    if folder not in folders:
                        self.wfile.write(tag + b" NO missing folder\r\n")
                        continue
                    self.wfile.write(b"* " + str(len(folders[folder])).encode()
                                     + b" EXISTS\r\n* OK [UIDVALIDITY 1] valid\r\n"
                                     + b"* OK [UIDNEXT " + str(max(map(int, folders[folder]), default=0) + 1).encode()
                                     + b"] next\r\n")
                elif verb == b"APPEND":
                    target = command.split(b'"', 2)[1].decode()
                    length = int(command.rsplit(b"{", 1)[1].split(b"}", 1)[0])
                    self.wfile.write(b"+ ready\r\n")
                    data = self.rfile.read(length)
                    self.rfile.readline()
                    uid = str(max(map(int, folders[target]), default=0) + 1)
                    folders[target][uid] = [data, r"\Draft"]
                elif verb == b"UID":
                    fields = command.split(b" ", 3)
                    uid = fields[2].decode() if len(fields) > 2 else ""
                    if b"SEARCH" in command:
                        low, high = map(int, command.rsplit(b" ", 1)[-1].split(b":"))
                        self.wfile.write(b"* SEARCH " + " ".join(
                            uid for uid in folders[folder] if low <= int(uid) <= high).encode() + b"\r\n")
                    elif b"RFC822.SIZE" in command and b"BODY.PEEK" not in command:
                        raw = folders[folder][uid][0]
                        self.wfile.write(b"* 1 FETCH (UID " + uid.encode() + b" RFC822.SIZE " + str(len(raw)).encode() + b")\r\n")
                    elif b"FLAGS" in command and b"FETCH" in command:
                        flags = folders[folder][uid][1].encode()
                        self.wfile.write(b"* 1 FETCH (UID " + uid.encode() + b" FLAGS (" + flags + b"))\r\n")
                    elif b"BODY.PEEK[HEADER]<" in command:
                        for value in uid.split(","):
                            raw = folders[folder][value][0]
                            part = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                            peek_commands.append(command)
                            # UID and size may follow the literal in an IMAP response.
                            self.wfile.write(b"* 1 FETCH (BODY[HEADER]<0> {" + str(len(part)).encode()
                                             + b"}\r\n" + part + b" UID " + value.encode()
                                             + b" RFC822.SIZE " + str(len(raw)).encode() + b")\r\n")
                    elif b"BODY.PEEK" in command:
                        peek_commands.append(command)
                        raw = folders[folder][uid][0]
                        part = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n" if b"HEADER" in command else raw
                        self.wfile.write(b"* 1 FETCH (UID 1 BODY[] {" + str(len(part)).encode()
                                         + b"}\r\n" + part + b")\r\n")
                    elif b"STORE" in command:
                        folders[folder][uid][1] += r"\Answered"
                    elif b"MOVE" in command:
                        target = command.rsplit(b'"', 2)[1].decode()
                        new_uid = str(max(map(int, folders[target]), default=0) + 1)
                        folders[target][new_uid] = folders[folder].pop(uid)
                    elif b"EXPUNGE" in command:
                        del folders[folder][uid]
                    else:
                        raise AssertionError("Unexpected UID command")
                elif verb == b"AUTHENTICATE":
                    assert command == b"AUTHENTICATE XOAUTH2"
                    self.wfile.write(b"+ \r\n")
                    auth.append(base64.b64decode(self.rfile.readline().strip()))
                elif verb == b"LOGOUT":
                    self.wfile.write(b"* BYE closing\r\n" + tag + b" OK logout\r\n")
                    return
                elif verb != b"LOGIN":
                    raise AssertionError("Unexpected IMAP command")
                self.wfile.write(tag + b" OK done\r\n")

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True

        def get_request(self):
            sock, address = super().get_request()
            return tls.wrap_socket(sock, server_side=True), address

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Only the test can bypass the production public-address check.
            monkeypatch.setattr("orcheo.mail_provider.public_socket",
                                lambda host, port, timeout: socket.create_connection(server.server_address, timeout))
            config = {"address": "owner@example.invalid", "draftsFolder": "Drafts", "trashFolder": "Trash",
                      "imap": {"host": "127.0.0.1", "port": server.server_address[1],
                               "usernameEnv": "TEST_IMAP_USER", "passwordEnv": "TEST_IMAP_PASSWORD"}}
            if oauth:
                config["imap"].update(username="owner@example.invalid", accessToken="synthetic-token")
            provider = MailProvider({("ws", "box"): config}, b"k" * 32)
            grant = Grant("ws", "box", "https://mail.example.invalid", "v1",
                          ("search_emails", "get_email", "get_email_thread", "read_email_attachment",
                           "save_email_draft", "send_email_draft", "reply_to_email", "manage_email_messages"),
                          ("sender@example.invalid",))
            sent = []

            class SMTP:
                def send_message(self, message, from_addr, to_addrs):
                    sent.append(list(to_addrs))
                    return {}

            @contextmanager
            def smtp(_):
                yield SMTP()

            provider.smtp = smtp
            search = provider.call("box", "search_emails", {"folder": "INBOX", "limit": 1}, grant)
            mid = search["items"][0]["messageId"]
            read = provider.call("box", "get_email", {"messageId": mid}, grant)
            assert read["bodyText"].strip() == "Test body"
            assert b"EXAMINE" in commands and b"SELECT" not in commands
            assert len(peek_commands) >= 2
            assert provider.call("box", "get_email_thread", {"messageId": mid, "limit": 10}, grant)["messages"]
            attachment = read["attachments"][0]["attachmentId"]
            assert provider.call("box", "read_email_attachment", {"attachmentId": attachment}, grant)["text"] == "Text attachment"
            assert provider.call("box", "reply_to_email", {"messageId": mid, "bodyText": "Reply"}, grant)["status"] == "accepted"
            assert provider.call("box", "save_email_draft", {"to": ["sender@example.invalid"],
                                 "subject": "Draft", "bodyText": "Body"}, grant)["status"] == "saved"
            draft = provider.call("box", "search_emails", {"folder": "Drafts", "limit": 1}, grant)["items"][0]["messageId"]
            assert provider.call("box", "send_email_draft", {"messageId": draft}, grant)["draftRemoved"] is True
            assert provider.call("box", "manage_email_messages", {"messageIds": [mid], "action": "delete"}, grant)["items"][0]["status"] == "changed"
            assert len(sent) == 2 and folders["Trash"] and not folders["Drafts"]
            if oauth:
                assert auth and all(a == b"user=owner@example.invalid\x01auth=Bearer synthetic-token\x01\x01" for a in auth)
                assert b"LOGIN" not in commands
        finally:
            server.shutdown()
            thread.join(timeout=5)
