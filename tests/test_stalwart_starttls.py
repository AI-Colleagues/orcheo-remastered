"""Exercise both SMTP TLS modes against a loopback test server."""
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


@pytest.mark.parametrize("trusted", [True, False])
@pytest.mark.parametrize("mode", ["starttls", "ssl"])
def test_smtp_tls_before_oauth(tmp_path, monkeypatch, trusted, mode):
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
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(pem)
    commands = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            secure = False
            if mode == "ssl":
                try:
                    sock = tls.wrap_socket(sock, server_side=True)
                except ssl.SSLError:
                    return
                secure = True

            def line():
                data = bytearray()
                while not data.endswith(b"\n"):
                    part = sock.recv(1)
                    if not part:
                        return bytes(data)
                    data.extend(part)
                return bytes(data)

            sock.sendall(b"220 synthetic\r\n")
            try:
                while command := line():
                    verb = command.split(b" ", 1)[0].strip().upper()
                    commands.append((verb, secure))
                    if verb == b"EHLO":
                        sock.sendall(b"250-synthetic\r\n" + (b"250 AUTH XOAUTH2\r\n" if secure else b"250 STARTTLS\r\n"))
                    elif verb == b"STARTTLS":
                        sock.sendall(b"220 begin TLS\r\n")
                        try:
                            sock = tls.wrap_socket(sock, server_side=True)
                        except ssl.SSLError:
                            return
                        secure = True
                    elif verb == b"AUTH":
                        sock.sendall(b"235 authenticated\r\n")
                    else:
                        sock.sendall(b"250 ok\r\n")
            finally:
                sock.close()

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        monkeypatch.setattr("orcheo.mail_provider.public_socket",
                            lambda host, port, timeout: socket.create_connection(server.server_address, timeout))
        provider = MailProvider({}, b"k" * 32)
        config = {"smtp": {"host": "127.0.0.1", "port": server.server_address[1], "tls": mode,
                           "username": "owner@example.invalid", "accessToken": "synthetic-token"}}
        if trusted:
            with provider.smtp(config):
                pass
        else:
            with pytest.raises(ssl.SSLCertVerificationError):
                with provider.smtp(config):
                    pass
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert ((b"STARTTLS", False) in commands) is (mode == "starttls")
        assert ((b"AUTH", True) in commands) is trusted
        assert (b"AUTH", False) not in commands
