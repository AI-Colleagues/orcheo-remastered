"""Bounded, credential-free Mozilla autoconfig for confirmed Stalwart mailboxes."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlencode, urlsplit

from .core import Diagnostic
from .mail_contracts import Refused, address
from .mail_provider import permitted_mail_ip, public_socket, resolve_addresses
from .mailbox_binding import _origin

MAX_XML = 128 * 1024
TIMEOUT = 8
DEFAULTS = {"imap": {"port": 993, "tls": "ssl"},
            "smtp": {"port": 587, "tls": "starttls"}}


def failed():
    # Never include the address, URL, XML or network exception in diagnostics.
    raise Diagnostic("STALWART_DISCOVERY_FAILED", exit_code=1)


def host_name(value):
    """Accept only a canonical host, without a scheme, port or credentials."""
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ValueError()
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        ip = None
    origin = _origin("https://" + (f"[{value}]" if ip and ip.version == 6 else value))
    # _origin accepts ports; these are not host names.
    if origin != "https://" + (f"[{ip.compressed}]" if ip and ip.version == 6 else value.lower()):
        raise ValueError()
    return ip.compressed if ip else value.lower()


def endpoint(value):
    if not isinstance(value, dict) or set(value) != {"host", "port", "tls"}:
        raise ValueError()
    host = host_name(value["host"])
    if type(value["port"]) is not int or not 1 <= value["port"] <= 65535:
        raise ValueError()
    if value["tls"] not in ("ssl", "starttls"):
        raise ValueError()
    return {"host": host, "port": value["port"], "tls": value["tls"]}


def validate_destination(config, *, private=False):
    """Preflight every DNS answer; the actual connection resolves and pins again."""
    records = resolve_addresses(config["host"], config["port"], time.monotonic() + TIMEOUT)
    if not records:
        raise ValueError()
    for record in records:
        if not permitted_mail_ip(record[4][0], allow_private=private):
            raise ValueError()


class DiscoveryHTTPS(http.client.HTTPSConnection):
    def connect(self):
        # Pin the checked address while retaining the original TLS server name.
        raw = public_socket(self.host, self.port, self.timeout)
        try:
            wrapped = self._context.wrap_socket(
                raw, server_hostname=self.host, do_handshake_on_connect=False)
        except BaseException:
            raw.close()
            raise
        self._transport = wrapped
        try:
            if self._expired.is_set():
                raise TimeoutError()
            wrapped.do_handshake()
            self.sock = wrapped
        except BaseException:
            wrapped.close()
            raise


def fetch_xml(authority, path, mailbox):
    origin = urlsplit(_origin("https://" + authority))
    context = ssl.create_default_context()
    conn = DiscoveryHTTPS(origin.hostname, origin.port or 443, timeout=TIMEOUT, context=context)
    expired = threading.Event()
    conn._expired = expired

    def abort():
        # A socket timeout alone allows a server to drip headers or body bytes
        # indefinitely. Interrupt the socket at the wall clock deadline.
        expired.set()
        transport = getattr(conn, "_transport", None)
        if transport is not None:
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(TIMEOUT, abort)
    timer.daemon = True
    timer.start()
    try:
        conn.request("GET", path + "?" + urlencode({"emailaddress": mailbox}),
                     headers={"Accept": "application/xml, text/xml", "Connection": "close"})
        response = conn.getresponse()
        # Do not follow redirects, forward credentials, or accept unbounded bodies.
        if response.status != 200:
            return None
        body = response.read(MAX_XML + 1)
        if expired.is_set() or len(body) > MAX_XML:
            raise ValueError()
        return body
    finally:
        timer.cancel()
        conn.close()


def parse_xml(body, mailbox, protocol, override):
    try:
        text = body.decode("utf-8-sig")
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            raise ValueError()
        root = ET.fromstring(text)
        if root.tag != "clientConfig":
            raise ValueError()
        tag = "incomingServer" if protocol == "imap" else "outgoingServer"
        candidates = set()
        for node in root.findall(f".//{tag}"):
            if node.get("type", "").lower() != protocol:
                continue
            mode = (node.findtext("socketType") or "").strip().upper()
            if mode not in ("SSL", "STARTTLS"):
                continue
            username = (node.findtext("username") or "%EMAILADDRESS%").strip()
            if username != "%EMAILADDRESS%" and address(username) != mailbox:
                raise ValueError()
            try:
                candidate = endpoint({"host": (node.findtext("hostname") or "").strip(),
                                      "port": int(node.findtext("port") or ""),
                                      "tls": mode.lower()})
            except (ValueError, Diagnostic):
                raise ValueError() from None
            candidates.add((candidate["host"], candidate["port"], candidate["tls"]))
        if not candidates:
            raise ValueError()
        # Prefer submission with mandatory STARTTLS when both modes are offered.
        # IMAP keeps its implicit TLS preference. Reject ambiguous settings.
        mode = override.get("tls", "starttls" if protocol == "smtp" else "ssl")
        preferred = {c for c in candidates if c[2] == mode} or candidates
        # Select the advertised mode before applying overrides, so a TLS-only
        # override selects the matching listener instead of conflating ports.
        effective = {tuple(endpoint({"host": h, "port": p, "tls": t, **override}).values())
                     for h, p, t in preferred}
        if len(effective) != 1:
            raise ValueError()
        host, port, tls = effective.pop()
        return {"host": host, "port": port, "tls": tls}
    except (ValueError, UnicodeError, ET.ParseError, Refused, Diagnostic):
        raise ValueError() from None


def discover(mailbox, overrides, *, issuer, allow_private=False):
    """Resolve endpoints only after the administrator confirms the mailbox.

    An explicit host uses the documented protocol defaults for omitted fields.
    Other overrides apply to advertised settings. Private destinations require
    both an explicit host and the administrator's allowPrivate opt-in.
    """
    try:
        mailbox = address(mailbox)
        issuer = _origin(issuer)
        configs = {}
        for protocol in DEFAULTS:
            opt = overrides.get(protocol, {})
            if not isinstance(opt, dict) or set(opt) - {"host", "port", "tls"}:
                raise ValueError()
            if "host" in opt:
                configs[protocol] = endpoint({**DEFAULTS[protocol], **opt})
        if len(configs) != 2:
            try:
                body = fetch_xml(urlsplit(issuer).netloc, "/mail/config-v1.1.xml", mailbox)
            except (OSError, ValueError, Refused, http.client.HTTPException):
                body = None
            if body is None:
                raise ValueError()
            for protocol in DEFAULTS:
                if protocol not in configs:
                    configs[protocol] = parse_xml(body, mailbox, protocol, overrides.get(protocol, {}))
        for protocol, config in configs.items():
            private = allow_private is True and "host" in overrides.get(protocol, {})
            validate_destination(config, private=private)
        return configs
    except (ValueError, OSError, Refused, Diagnostic, KeyError, TypeError):
        failed()
