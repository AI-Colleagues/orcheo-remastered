"""Verify IMAP STARTTLS and certificate checks before sending credentials."""
import imaplib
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

from orcheo.mail_provider import MailProvider


@pytest.mark.parametrize("trusted,advertised", [(True, True), (False, True), (True, False)])
def test_imap_starttls_before_oauth(tmp_path, monkeypatch, trusted, advertised):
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
    monkeypatch.setenv("SSL_CERT_FILE", str(pem if trusted else tmp_path / "unknown-ca.pem"))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(pem)
    commands = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            sock.settimeout(5)
            secure = False

            def line():
                data = bytearray()
                while not data.endswith(b"\n"):
                    part = sock.recv(1)
                    if not part:
                        return bytes(data)
                    data.extend(part)
                return bytes(data)

            sock.sendall(b"* OK synthetic\r\n")
            try:
                while request := line():
                    tag, verb, *_ = request.strip().split(b" ")
                    verb = verb.upper()
                    commands.append((verb, secure))
                    if verb == b"CAPABILITY":
                        caps = b"IMAP4rev1 AUTH=XOAUTH2" if secure else b"IMAP4rev1"
                        if advertised and not secure:
                            caps += b" STARTTLS"
                        sock.sendall(b"* CAPABILITY " + caps + b"\r\n" + tag + b" OK capabilities\r\n")
                    elif verb == b"STARTTLS":
                        sock.sendall(tag + b" OK begin TLS\r\n")
                        try:
                            sock = tls.wrap_socket(sock, server_side=True)
                        except ssl.SSLError:
                            return
                        secure = True
                    elif verb == b"AUTHENTICATE":
                        sock.sendall(b"+ \r\n")
                        line()  # Discard the synthetic credential.
                        sock.sendall(tag + b" OK authenticated\r\n")
                    elif verb == b"LOGOUT":
                        sock.sendall(b"* BYE closing\r\n" + tag + b" OK logout\r\n")
                        return
                    else:
                        raise AssertionError("Unexpected IMAP command")
            finally:
                sock.close()

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        monkeypatch.setattr("orcheo.mail_provider.public_socket",
                            lambda host, port, timeout: socket.create_connection(server.server_address, timeout))
        provider = MailProvider({}, b"k" * 32)
        config = {"host": "127.0.0.1", "port": server.server_address[1], "tls": "starttls",
                  "username": "owner@example.invalid", "accessToken": "synthetic-token"}
        if trusted and advertised:
            with provider.imap(config) as client:
                assert client.state == "AUTH"
        else:
            error = ssl.SSLCertVerificationError if advertised else imaplib.IMAP4.abort
            with pytest.raises(error):
                with provider.imap(config):
                    pytest.fail("Authentication must not proceed")
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert ((b"STARTTLS", False) in commands) is advertised
        assert ((b"AUTHENTICATE", True) in commands) is (trusted and advertised)
        assert (b"AUTHENTICATE", False) not in commands
