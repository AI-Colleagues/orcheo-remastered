"""Synthetic Stalwart discovery, policy binding and transport checks."""
import socket
import ssl

import pytest

from orcheo import stalwart, stalwart_autoconfig as discovery
from orcheo.core import Diagnostic, digest
from orcheo.mail_provider import MailProvider, PinnedIMAP, public_socket


XML = b"""<clientConfig version="1.1"><emailProvider>
  <incomingServer type="imap"><hostname>imap.example.invalid</hostname><port>993</port>
    <socketType>SSL</socketType><username>%EMAILADDRESS%</username>
    <authentication>password-cleartext</authentication></incomingServer>
  <incomingServer type="imap"><hostname>imap.example.invalid</hostname><port>143</port>
    <socketType>STARTTLS</socketType></incomingServer>
  <outgoingServer type="smtp"><hostname>smtp.example.invalid</hostname><port>587</port>
    <socketType>STARTTLS</socketType></outgoingServer>
  <outgoingServer type="smtp"><hostname>smtp.example.invalid</hostname><port>465</port>
    <socketType>SSL</socketType></outgoingServer>
</emailProvider></clientConfig>"""
MAILBOX = "owner@example.invalid"
ISSUER = "https://issuer.example.invalid"


def answers(host, port, deadline):
    return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", port))]


def test_issuer_discovery_and_secure_modes(monkeypatch):
    calls = []

    def fetch(host, path, mailbox):
        calls.append((host, path, mailbox))
        return XML

    monkeypatch.setattr(discovery, "fetch_xml", fetch)
    monkeypatch.setattr(discovery, "resolve_addresses", answers)
    result = discovery.discover(MAILBOX, {}, issuer=ISSUER)
    assert result == {
        "imap": {"host": "imap.example.invalid", "port": 993, "tls": "ssl"},
        "smtp": {"host": "smtp.example.invalid", "port": 587, "tls": "starttls"},
    }
    assert calls == [("issuer.example.invalid", "/mail/config-v1.1.xml", MAILBOX)]


def test_discovery_uses_issuer_port_and_selects_overridden_mode(monkeypatch):
    calls = []

    def fetch(authority, path, mailbox):
        calls.append((authority, path, mailbox))
        return XML

    monkeypatch.setattr(discovery, "fetch_xml", fetch)
    monkeypatch.setattr(discovery, "resolve_addresses", answers)
    result = discovery.discover(MAILBOX, {"smtp": {"tls": "ssl"}},
                                issuer="https://issuer.example.invalid:8443")
    assert calls == [("issuer.example.invalid:8443", "/mail/config-v1.1.xml", MAILBOX)]
    assert result["smtp"] == {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"}
    monkeypatch.setattr(discovery, "fetch_xml", lambda *a: XML.replace(
        b"<outgoingServer type=\"smtp\"><hostname>smtp.example.invalid</hostname><port>587</port>\n"
        b"    <socketType>STARTTLS</socketType></outgoingServer>", b""))
    assert discovery.discover(MAILBOX, {}, issuer=ISSUER)["smtp"]["tls"] == "ssl"


@pytest.mark.parametrize("body", [
    b"not xml", b'<!DOCTYPE clientConfig [<!ENTITY x "x">]><clientConfig/>',
    XML.replace(b"SSL", b"plain").replace(b"STARTTLS", b"plain"),
    XML.replace(b"imap.example.invalid", b"user@evil.invalid"),
    XML.replace(b"<port>993</port>", b"<port>99999</port>"),
    XML.replace(b"%EMAILADDRESS%", b"other@example.invalid"),
    XML.replace(b"</emailProvider>", b"""<incomingServer type="imap">
        <hostname>other.example.invalid</hostname><port>993</port><socketType>SSL</socketType>
        </incomingServer></emailProvider>"""),
])
def test_invalid_or_ambiguous_documents_fail_without_details(monkeypatch, body):
    monkeypatch.setattr(discovery, "fetch_xml", lambda *a: body)
    monkeypatch.setattr(discovery, "resolve_addresses", answers)
    with pytest.raises(Diagnostic, match="STALWART_DISCOVERY_FAILED") as exc:
        discovery.discover(MAILBOX, {}, issuer=ISSUER)
    assert MAILBOX not in str(exc.value)


def test_network_failure_and_mixed_dns_are_closed(monkeypatch):
    def unavailable(*args):
        raise OSError("sensitive provider detail")

    monkeypatch.setattr(discovery, "fetch_xml", unavailable)
    with pytest.raises(Diagnostic, match="STALWART_DISCOVERY_FAILED") as exc:
        discovery.discover(MAILBOX, {}, issuer=ISSUER)
    assert "sensitive" not in str(exc.value)
    monkeypatch.setattr(discovery, "fetch_xml", lambda *a: XML)
    monkeypatch.setattr(discovery, "resolve_addresses", lambda host, port, deadline: [
        *answers(host, port, deadline),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port)),
    ])
    with pytest.raises(Diagnostic, match="STALWART_DISCOVERY_FAILED"):
        discovery.discover(MAILBOX, {}, issuer=ISSUER, allow_private=True)


def test_manual_hosts_and_partial_overrides(monkeypatch):
    monkeypatch.setattr(discovery, "resolve_addresses", answers)
    monkeypatch.setattr(discovery, "fetch_xml", lambda *a: XML)
    result = discovery.discover(MAILBOX, {"imap": {"host": "manual.example.invalid"},
                                         "smtp": {"port": 465, "tls": "ssl"}}, issuer=ISSUER)
    assert result["imap"] == {"host": "manual.example.invalid", "port": 993, "tls": "ssl"}
    assert result["smtp"] == {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"}
    monkeypatch.setattr(discovery, "fetch_xml", lambda *a: pytest.fail("manual hosts need no discovery"))
    monkeypatch.setattr(discovery, "resolve_addresses", lambda host, port, deadline: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))])
    overrides = {"imap": {"host": "private.example.invalid", "port": 143, "tls": "starttls"},
                 "smtp": {"host": "private.example.invalid", "port": 465, "tls": "ssl"}}
    with pytest.raises(Diagnostic, match="STALWART_DISCOVERY_FAILED"):
        discovery.discover(MAILBOX, overrides, issuer=ISSUER)
    assert discovery.discover(MAILBOX, overrides, issuer=ISSUER, allow_private=True) == overrides
    with pytest.raises(Diagnostic, match="STALWART_DISCOVERY_FAILED"):
        discovery.discover(MAILBOX, {"imap": {"host": "https://bad.invalid"},
                                    "smtp": overrides["smtp"]}, issuer=ISSUER, allow_private=True)


def test_https_request_has_verified_tls_and_no_credentials(monkeypatch):
    seen = {}

    class Response:
        status = 200

        def read(self, size):
            assert size == discovery.MAX_XML + 1
            return XML

    class Connection:
        def __init__(self, host, port, *, timeout, context):
            seen.update(host=host, port=port, context=context)

        def request(self, method, path, *, headers):
            seen.update(method=method, path=path, headers=headers)

        def getresponse(self):
            return Response()

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(discovery, "DiscoveryHTTPS", Connection)
    assert discovery.fetch_xml("issuer.example.invalid:8443", "/mail/config-v1.1.xml", MAILBOX) == XML
    assert (seen["host"], seen["port"]) == ("issuer.example.invalid", 8443)
    assert seen["context"].check_hostname and seen["context"].verify_mode == ssl.CERT_REQUIRED
    assert seen["method"] == "GET" and seen["path"].endswith("emailaddress=owner%40example.invalid")
    assert set(seen["headers"]) == {"Accept", "Connection"}
    assert seen["closed"]
    monkeypatch.setattr(Response, "status", 302)
    assert discovery.fetch_xml("autoconfig.example.invalid", "/mail/config-v1.1.xml", MAILBOX) is None


def test_https_wall_deadline_aborts_slow_response(monkeypatch):
    state = {}

    class Timer:
        def __init__(self, seconds, callback):
            state["expire"] = callback

        def start(self):
            pass

        def cancel(self):
            state["cancelled"] = True

    class Transport:
        def shutdown(self, how):
            assert how == socket.SHUT_RDWR
            state["aborted"] = True

    class Connection:
        def __init__(self, *args, **kwargs):
            self._transport = Transport()

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return self

        status = 200

        def read(self, size):
            state["expire"]()
            return XML

        def close(self):
            state["closed"] = True

    monkeypatch.setattr(discovery.threading, "Timer", Timer)
    monkeypatch.setattr(discovery, "DiscoveryHTTPS", Connection)
    with pytest.raises(ValueError):
        discovery.fetch_xml("autoconfig.example.invalid", "/mail/config-v1.1.xml", MAILBOX)
    assert state["aborted"] and state["cancelled"] and state["closed"]


def test_discovery_tls_uses_original_hostname(monkeypatch):
    import threading

    state = {}

    class Raw:
        def close(self):
            state["closed"] = True

    class Wrapped(Raw):
        def do_handshake(self):
            state["handshake"] = True

    class Context:
        def wrap_socket(self, raw, *, server_hostname, do_handshake_on_connect):
            state.update(name=server_hostname, immediate=do_handshake_on_connect)
            return Wrapped()

    monkeypatch.setattr(discovery, "public_socket", lambda *args: Raw())
    conn = discovery.DiscoveryHTTPS.__new__(discovery.DiscoveryHTTPS)
    conn.host, conn.port, conn.timeout = "autoconfig.example.invalid", 443, 8
    conn._context, conn._expired = Context(), threading.Event()
    conn.connect()
    assert state == {"name": "autoconfig.example.invalid", "immediate": False, "handshake": True}


def test_pinned_socket_rechecks_dns_and_tls_rejects_unverified(monkeypatch):
    import orcheo.mail_provider as mail

    # A public preflight does not authorize a subsequent private DNS answer.
    monkeypatch.setattr(discovery, "resolve_addresses", answers)
    discovery.validate_destination({"host": "imap.example.invalid", "port": 993})
    monkeypatch.setattr(mail, "resolve_addresses", lambda host, port, deadline: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))])
    from orcheo.mail_contracts import Refused
    with pytest.raises(Refused):
        public_socket("imap.example.invalid", 993)
    with pytest.raises(Refused):
        public_socket("imap.example.invalid", 993, allow_private=False)
    assert MailProvider({}, b"synthetic" * 4).tls.check_hostname
    client = PinnedIMAP.__new__(PinnedIMAP)
    client._tls_established = False
    client.capabilities = ("STARTTLS",)
    with pytest.raises(Refused):
        client.starttls(ssl._create_unverified_context())


def test_v3_binding_and_legacy_policy_compatibility(monkeypatch):
    monkeypatch.setenv("ORCHEO_STALWART_ENDPOINTS", "{}")
    monkeypatch.setenv("ORCHEO_STALWART_POLICIES", "{}")
    profile = stalwart.default_profile("ws_one", ISSUER)
    configs = {"imap": {"host": "imap.example.invalid", "port": 993, "tls": "ssl"},
               "smtp": {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"}}
    record = {"url": ISSUER, "directMailbox": {"workspaceId": "ws_one", "mailboxId": "box",
              "enrollment": "a" * 32, "policy": stalwart.discovery_policy("ws_one", ISSUER, configs)},
              "stalwartEnrollment": {"issuer": ISSUER, "defaults": 3, "address": MAILBOX,
                                     "endpoints": configs}}
    assert stalwart.checked(record, "ws_one")["imap"] == configs["imap"]
    import copy
    changed = copy.deepcopy(record)
    changed["stalwartEnrollment"]["endpoints"]["imap"]["host"] = "other.example.invalid"
    with pytest.raises(Diagnostic):
        stalwart.checked(changed, "ws_one")
    legacy = {**record, "directMailbox": {**record["directMailbox"], "policy": digest(profile)},
              "stalwartEnrollment": {"issuer": ISSUER, "defaults": 2, "address": MAILBOX}}
    assert stalwart.checked(legacy, "ws_one")["imap"]["host"] == "issuer.example.invalid"
    monkeypatch.setenv("ORCHEO_STALWART_ENDPOINTS", '{"ws_one":{"https://issuer.example.invalid":{"allowPrivate":true}}}')
    with pytest.raises(Diagnostic):
        stalwart.checked(record, "ws_one")
    with pytest.raises(Diagnostic):
        stalwart.checked(legacy, "ws_one")
