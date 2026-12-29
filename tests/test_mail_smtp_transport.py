"""Real SMTP over TLS to a loopback-only synthetic test mailbox."""
import base64
import ipaddress
import socket
import socketserver
import ssl
import threading
from datetime import UTC, datetime, timedelta

import pytest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from orcheo.mail_contracts import Grant
from orcheo.mail_provider import MailProvider


@pytest.mark.parametrize(("oauth", "trusted"), [(False, True), (True, True), (True, False)])
def test_smtp_tls_delivers_only_to_approved_envelope(tmp_path, monkeypatch, oauth, trusted):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem = tmp_path / "smtp.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SSL_CERT_FILE", str(pem if trusted else tmp_path / "unknown-ca.pem"))
    monkeypatch.setenv("TEST_SMTP_USER", "synthetic")
    monkeypatch.setenv("TEST_SMTP_PASSWORD", "synthetic")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(pem)
    messages, recipients, auth = [], [], []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"220 synthetic mailbox\r\n")
            while line := self.rfile.readline(65537):
                command = line.split(b" ", 1)[0].strip().upper()
                if command == b"EHLO":
                    self.wfile.write(b"250-synthetic\r\n250 AUTH PLAIN XOAUTH2\r\n")
                elif command == b"AUTH":
                    auth.append(line)
                    self.wfile.write(b"235 authenticated\r\n")
                elif command == b"RCPT":
                    recipients.append(line)
                    self.wfile.write(b"250 accepted\r\n")
                elif command == b"DATA":
                    self.wfile.write(b"354 continue\r\n")
                    body = bytearray()
                    while (part := self.rfile.readline(65537)) != b".\r\n":
                        if not part or len(body) > 1024 * 1024:
                            return
                        body.extend(part)
                    messages.append(bytes(body))
                    self.wfile.write(b"250 accepted\r\n")
                elif command == b"QUIT":
                    self.wfile.write(b"221 bye\r\n")
                    return
                else:
                    self.wfile.write(b"250 ok\r\n")

    class Server(socketserver.TCPServer):
        def get_request(self):
            sock, address = super().get_request()
            return tls.wrap_socket(sock, server_side=True), address

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        # Production rejects private addresses. This test connects only to its
        # own ephemeral TLS listener.
        monkeypatch.setattr("orcheo.mail_provider.public_socket",
                            lambda host, port, timeout: socket.create_connection(server.server_address, timeout))
        provider = MailProvider({}, b"k" * 32)
        grant = Grant("ws", "box", "https://mail.example.invalid", "v1", ("send_email",),
                      ("visible@example.invalid", "blind@example.invalid"))
        config = {"address": "owner@example.invalid",
                  "smtp": {"host": "127.0.0.1", "port": server.server_address[1], "tls": "ssl",
                           "usernameEnv": "TEST_SMTP_USER", "passwordEnv": "TEST_SMTP_PASSWORD"}}
        if oauth:
            config["smtp"].update(username="owner@example.invalid", accessToken="synthetic-token")
        message, envelope = provider.compose_fields(config, grant, {
            "to": ["visible@example.invalid"], "bcc": ["blind@example.invalid"],
            "subject": "Synthetic", "bodyText": "Test message"})
        if not trusted:
            with pytest.raises(ssl.SSLCertVerificationError):
                provider.send(config, grant, message, envelope)
            thread.join(timeout=5)
            assert not thread.is_alive() and not auth and not messages
            return
        assert provider.send(config, grant, message, envelope)["status"] == "accepted"
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert len(messages) == 1 and len(recipients) == 2
        assert b"Bcc:" not in messages[0] and b"blind@example.invalid" not in messages[0]
        if oauth:
            mechanism, encoded = auth[0].strip().split(b" ")[1:]
            assert mechanism == b"XOAUTH2"
            assert base64.b64decode(encoded) == b"user=owner@example.invalid\x01auth=Bearer synthetic-token\x01\x01"
