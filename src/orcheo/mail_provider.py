"""IMAP and SMTP implementation for the separately hosted mailbox adapter.

All message identifiers are authenticated, scoped to a workspace and mailbox,
and checked against UIDVALIDITY on each use. No provider operation is retried.
"""
from __future__ import annotations

import base64
import hmac
import imaplib
import ipaddress
import io
import itertools
import json
import os
import queue
import re
import smtplib
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses, make_msgid, parsedate_to_datetime
from html.parser import HTMLParser

from .mail_contracts import MutationUncertain, Refused, address

MAX_MESSAGE = 4_000_000
MAX_ATTACHMENT = 500_000
TIMEOUT = 30
UID_WINDOW = 1000
MAX_UID_WINDOWS = 10
HEADER_BATCH = 8
MAX_HEADER = 256_000
SEARCH_BYTES = 8_000_000
SEARCH_COMMANDS = 16
SEARCH_MESSAGES = 200
SEARCH_SECONDS = 10
SEARCH_RESPONSES = 4096
RESPONSE_OVERHEAD = 16_384
# A blocked system resolver cannot be cancelled. Limit outstanding resolver
# threads even when callers have already timed out.
_RESOLVER_SLOTS = threading.BoundedSemaphore(8)


class AuthenticationRejected(Exception):
    """The mail server explicitly rejected authentication."""


def parse_search_sections(raw_messages, full, deadline):
    """Decode untrusted mail outside the dispatch fence's process, with a deadline."""
    if not raw_messages:
        return []
    data = b"".join(struct.pack("!I", len(raw)) + raw for raw in raw_messages)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "orcheo.mail_search_parse", "full" if full else "headers"],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=time_left(deadline), check=False,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("IMAP search parsing deadline exceeded") from None
    time_left(deadline)
    if result.returncode:
        raise Refused()
    try:
        parsed = json.loads(result.stdout)
        if not isinstance(parsed, list) or len(parsed) != len(raw_messages):
            raise Refused()
        return parsed
    except (ValueError, UnicodeError):
        raise Refused() from None


def time_left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Mail connection deadline exceeded")
    return left


def resolve_addresses(host, port, deadline):
    if not _RESOLVER_SLOTS.acquire(timeout=time_left(deadline)):
        raise TimeoutError("Mail resolver deadline exceeded")
    result = queue.Queue(maxsize=1)

    def resolve():
        try:
            result.put((True, socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
        except Exception as exc:
            result.put((False, exc))
        finally:
            _RESOLVER_SLOTS.release()

    try:
        threading.Thread(target=resolve, daemon=True).start()
    except BaseException:
        _RESOLVER_SLOTS.release()
        raise
    try:
        success, value = result.get(timeout=time_left(deadline))
    except queue.Empty:
        raise TimeoutError("Mail resolver deadline exceeded") from None
    time_left(deadline)
    if not success:
        raise value
    return value


def permitted_mail_ip(value, *, allow_private=False):
    ip = ipaddress.ip_address(value)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return (not ip.is_multicast and not ip.is_unspecified
            and (allow_private or (ip.is_global and not ip.is_reserved)))


def public_socket(host, port, timeout=TIMEOUT, *, allow_private=False):
    """Connect only to a checked public address, without resolving it again."""
    try:
        deadline = time.monotonic() + (TIMEOUT if timeout is None else timeout)
        addresses = resolve_addresses(host, port, deadline)
        if not addresses or any(not permitted_mail_ip(a[4][0], allow_private=allow_private)
                                for a in addresses):
            raise Refused()
        failure = OSError()
        for index, (family, kind, proto, _, endpoint) in enumerate(addresses):
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                # Leave time for the remaining checked addresses if this one stalls.
                sock.settimeout(time_left(deadline) / (len(addresses) - index))
                sock.connect(endpoint)
                sock.settimeout(time_left(deadline))
                return sock
            except OSError as exc:
                failure = exc
                if sock is not None:
                    sock.close()
            except BaseException:
                if sock is not None:
                    sock.close()
                raise
        raise failure
    except (OSError, ValueError):
        raise Refused() from None


class DeadlineReader(io.RawIOBase):
    """Apply the search deadline to every underlying read, including slow drips."""

    def __init__(self, client, raw):
        super().__init__()
        self.client, self.raw = client, raw

    def readable(self):
        return True

    def readinto(self, buffer):
        self.client.prepare_deadline()
        count = self.raw.readinto(buffer)
        self.client.prepare_deadline()
        return count

    def close(self):
        try:
            self.raw.close()
        finally:
            super().close()


class PinnedIMAP(imaplib.IMAP4_SSL):
    literal_limit = MAX_MESSAGE
    literal_budget = None
    inbound_bytes = None
    inbound_responses = None
    search_deadline = None

    def __init__(self, *args, deadline=None, **kwargs):
        # Bound greeting, capability discovery and login as well as searches.
        self.search_deadline = deadline if deadline is not None else time.monotonic() + TIMEOUT
        self.inbound_bytes = SEARCH_BYTES
        self.inbound_responses = SEARCH_RESPONSES
        super().__init__(*args, **kwargs)

    def authenticate_xoauth2(self, payload):
        # imaplib.authenticate raises the same error for a tagged NO and a
        # protocol error. Inspect the tagged result before it is discarded.
        self.literal = imaplib._Authenticator(lambda challenge: payload if not challenge else b"").process
        typ, data = self._simple_command("AUTHENTICATE", "XOAUTH2")
        if typ == "NO" and data and data[-1] and data[-1].upper().startswith(b"[AUTHENTICATIONFAILED]"):
            raise AuthenticationRejected()
        if typ != "OK":
            raise Refused()
        self.state = "AUTH"

    def open(self, host="", port=imaplib.IMAP4_SSL_PORT, timeout=None):
        super().open(host, port, timeout)
        self.deadline_reader()

    def deadline_reader(self):
        self.file.close()
        raw = self.sock.makefile("rb", buffering=0)
        self.file = io.BufferedReader(DeadlineReader(self, raw))

    def starttls(self, ssl_context=None):
        # Install the bounded reader before fetching capabilities over TLS.
        if self._tls_established or "STARTTLS" not in self.capabilities:
            raise self.abort("TLS unavailable")
        if ssl_context is None or not ssl_context.check_hostname or ssl_context.verify_mode != ssl.CERT_REQUIRED:
            raise Refused()
        typ, data = self._simple_command("STARTTLS")
        if typ != "OK":
            raise self.error("Couldn't establish TLS session")
        self.file.close()
        self.sock = ssl_context.wrap_socket(self.sock, server_hostname=self.host)
        self.file = self.sock.makefile("rb")
        self.deadline_reader()
        self._tls_established = True
        self._get_capabilities()
        return self._untagged_response(typ, data, "STARTTLS")

    def prepare_deadline(self):
        if self.search_deadline is not None:
            left = self.search_deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("IMAP search deadline exceeded")
            self.sock.settimeout(min(TIMEOUT, left))

    def send(self, data):
        self.prepare_deadline()
        result = super().send(data)
        self.prepare_deadline()
        return result

    def consume_inbound(self, size, response=False):
        if (self.inbound_bytes is not None and size > self.inbound_bytes
                or response and self.inbound_responses is not None and self.inbound_responses <= 0):
            raise self.abort("IMAP response exceeds limit")
        if self.inbound_bytes is not None:
            self.inbound_bytes -= size
        if response and self.inbound_responses is not None:
            self.inbound_responses -= 1

    def readline(self):
        # Limit the read itself, including untagged and literal trailer lines.
        if self.inbound_bytes is None:
            return super().readline()
        if self.inbound_responses is not None and self.inbound_responses <= 0:
            raise self.abort("IMAP response exceeds limit")
        line = self.file.readline(min(imaplib._MAXLINE + 1, self.inbound_bytes + 1))
        self.consume_inbound(len(line), response=True)
        if len(line) > imaplib._MAXLINE:
            raise self.error("IMAP response line exceeds limit")
        return line

    def read(self, size):
        # imaplib reads literals before returning the FETCH response. Bound the
        # allocation even if a server ignores a requested partial range.
        if size > self.literal_limit or (self.literal_budget is not None and size > self.literal_budget):
            try:
                self.shutdown()
            except OSError:
                pass
            raise self.abort("IMAP literal exceeds limit")
        self.consume_inbound(size)
        if self.literal_budget is not None:
            self.literal_budget -= size
        return super().read(size)

    def _create_socket(self, timeout):
        deadline = self.search_deadline
        sock = (public_socket(self.host, self.port, time_left(deadline), allow_private=True)
                if getattr(self, "allow_private", False)
                else public_socket(self.host, self.port, time_left(deadline)))
        try:
            sock.settimeout(time_left(deadline))
            if getattr(self, "starttls_required", False):
                return sock
            wrapped = self.ssl_context.wrap_socket(sock, server_hostname=self.host)
            try:
                time_left(deadline)
            except BaseException:
                wrapped.close()
                raise
            return wrapped
        except BaseException:
            sock.close()
            raise


class PinnedSMTP(smtplib.SMTP):
    def _get_socket(self, host, port, timeout):
        return public_socket(host, port, timeout)


class PinnedSMTPSSL(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        sock = (public_socket(host, port, timeout, allow_private=True)
                if getattr(self, "allow_private", False) else public_socket(host, port, timeout))
        try:
            return self.context.wrap_socket(sock, server_hostname=host)
        except BaseException:
            sock.close()
            raise


class PrivateIMAP(PinnedIMAP):
    allow_private = True


class StartTLSIMAP(PinnedIMAP):
    starttls_required = True


class PrivateStartTLSIMAP(StartTLSIMAP):
    allow_private = True


class PrivateSMTP(PinnedSMTP):
    def _get_socket(self, host, port, timeout):
        return public_socket(host, port, timeout, allow_private=True)


class PrivateSMTPSSL(PinnedSMTPSSL):
    allow_private = True


def xoauth2(username, token):
    # Reject control characters before constructing the SASL message.
    if not isinstance(username, str) or not isinstance(token, str) or not token:
        raise Refused()
    if any(ord(c) < 33 or ord(c) > 126 for c in username + token):
        raise Refused()
    return f"user={username}\x01auth=Bearer {token}\x01\x01".encode("ascii")


class TextHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("p", "br", "div", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_text(value):
    parser = TextHTML()
    parser.feed(value)
    return "".join(parser.parts).strip()


def calendar_fields(text):
    """Extract bounded event fields without following links or interpreting text."""
    text = re.sub(r"\r?\n[ \t]", "", text[:100000])
    fields = {}
    names = {"UID": "uid", "SUMMARY": "summary", "DTSTART": "start",
             "DTEND": "end", "LOCATION": "location", "ORGANIZER": "organizer",
             "METHOD": "method", "STATUS": "status"}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        key = key.split(";", 1)[0].upper()
        if sep and key in names and names[key] not in fields:
            fields[names[key]] = value[:1000]
    return fields


def quoted(value):
    if not isinstance(value, str) or not value.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refused()
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def ok(result):
    status, data = result
    if status != "OK":
        raise Refused()
    return data


class MailProvider:
    def __init__(self, mailboxes, signing_key):
        # Keys are (workspace ID, immutable mailbox ID). Config contains only
        # environment variable names for passwords, never the passwords.
        if len(signing_key) < 32:
            raise ValueError("A signing key of at least 32 bytes is required")
        self.mailboxes = mailboxes
        self.key = signing_key
        self.tls = ssl.create_default_context()

    def config(self, grant):
        try:
            return self.mailboxes[(grant.workspace, grant.mailbox)]
        except KeyError:
            raise Refused() from None

    def seal(self, grant, values):
        body = json.dumps([*self.identifier_authority(grant), *values],
                          separators=(",", ":")).encode()
        mac = hmac.digest(self.key, body, "sha256")
        return base64.urlsafe_b64encode(mac + body).decode().rstrip("=")

    def identifier_authority(self, grant):
        from .mailbox_binding import _origin

        authority = json.dumps([grant.workspace, grant.mailbox, _origin(grant.origin),
                                grant.policy, grant.authority_generation],
                               separators=(",", ":")).encode()
        tag = hmac.digest(self.key, b"mail-authority-v2\0" + authority, "sha256").hex()
        return ["mail-id-v2", tag]

    def unseal(self, grant, value, kind):
        try:
            raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
            mac, body = raw[:32], raw[32:]
            if not hmac.compare_digest(mac, hmac.digest(self.key, body, "sha256")):
                raise Refused()
            fields = json.loads(body)
            authority = self.identifier_authority(grant)
            if fields[:len(authority) + 1] != [*authority, kind]:
                raise Refused()
            return fields[len(authority) + 1:]
        except (ValueError, TypeError, UnicodeError):
            raise Refused() from None

    def message_id(self, grant, folder, generation, uid):
        return self.seal(grant, ["message", folder, str(generation), str(uid)])

    def preflight(self, grant, args):
        # Reject foreign or forged identifiers before opening a provider
        # connection, including every member of a batch.
        identifiers = [(value, "message") for value in args.get("messageIds", [])]
        if "messageId" in args:
            identifiers.append((args["messageId"], "message"))
        if "attachmentId" in args:
            identifiers.append((args["attachmentId"], "attachment"))
        if "cursor" in args:
            identifiers.append((args["cursor"], "cursor"))
        for value, kind in identifiers:
            fields = self.unseal(grant, value, kind)
            if len(fields) != (4 if kind == "attachment" else 3):
                raise Refused()
            folder, generation, uid = fields[:3]
            quoted(folder)
            if not isinstance(generation, str) or not generation.isdigit() or not isinstance(uid, str) or not uid.isdigit():
                raise Refused()
            if kind == "attachment" and (type(fields[3]) is not int or fields[3] < 0):
                raise Refused()
            if kind == "cursor" and folder != args.get("folder"):
                raise Refused()

    @contextmanager
    def imap(self, config, *, search=False):
        # Search shares one deadline with connection setup and login. Other
        # operations retain their separate connection timeout.
        deadline = time.monotonic() + SEARCH_SECONDS if search else None
        options = {"deadline": deadline} if search else {}
        mode = config.get("tls", "ssl")
        if mode not in ("ssl", "starttls"):
            raise Refused()
        if mode == "starttls":
            imap_class = PrivateStartTLSIMAP if config.get("allowPrivate") is True else StartTLSIMAP
        else:
            imap_class = PrivateIMAP if config.get("allowPrivate") is True else PinnedIMAP
        client = imap_class(config["host"], config.get("port", 993), ssl_context=self.tls,
                            timeout=TIMEOUT, **options)
        secured = mode == "ssl"
        if search:
            client.search_connection = True
        try:
            if mode == "starttls":
                client.starttls(ssl_context=self.tls)
                secured = True
            if "accessToken" in config:
                payload = xoauth2(config["username"], config["accessToken"])
                client.authenticate_xoauth2(payload)
            else:
                ok(client.login(os.environ[config["usernameEnv"]], os.environ[config["passwordEnv"]]))
            if search:
                time_left(deadline)
            else:
                client.search_deadline = None
                client.inbound_bytes = None
                client.inbound_responses = None
            yield client
        finally:
            try:
                if not secured or getattr(client, "search_connection", False):
                    # A timed-out buffered socket cannot be reused. Avoid an
                    # unbounded LOGOUT while the authorization fence is held.
                    if not getattr(client, "search_disconnected", False):
                        client.shutdown()
                else:
                    client.logout()
            except Exception:
                try:
                    client.shutdown()
                except Exception:
                    pass

    def select(self, client, folder, readonly=True):
        ok(client.select(quoted(folder), readonly=readonly))
        _, values = client.response("UIDVALIDITY")
        if not values or not values[0] or not values[0].isdigit():
            raise Refused()
        return values[0].decode()

    def uid_ceiling(self, client):
        # UIDNEXT is stable for the selected generation. New arrivals can be
        # read on a subsequent search without shifting an existing cursor.
        _, values = client.response("UIDNEXT")
        if not values or not values[0] or not values[0].isdigit():
            raise Refused()
        value = int(values[0])
        if not 1 <= value <= 4294967295:
            raise Refused()
        return value - 1

    def uid_window(self, client, high, criteria=()):
        low = max(1, high - UID_WINDOW + 1)
        data = ok(client.uid("SEARCH", None, *(criteria or ("ALL",)), "UID", f"{low}:{high}"))
        raw = data[0] or b""
        if not isinstance(raw, bytes) or len(raw) > UID_WINDOW * 11:
            raise Refused()
        values = raw.split()
        if any(not uid.isdigit() or not low <= int(uid) <= high for uid in values):
            raise Refused()
        return low, sorted(set(values), key=int, reverse=True)

    def latest_uids(self, client, limit):
        high, count = self.uid_ceiling(client), 0
        for _ in range(MAX_UID_WINDOWS):
            if high < 1:
                break
            low, uids = self.uid_window(client, high)
            for uid in uids[:limit - count]:
                yield uid
                count += 1
            if count >= limit:
                break
            high = low - 1

    def resolve(self, client, grant, identifier):
        folder, generation, uid = self.unseal(grant, identifier, "message")
        if not isinstance(uid, str) or not uid.isdigit() or not isinstance(generation, str):
            raise Refused()
        if self.select(client, folder) != generation:
            raise Refused()
        return folder, generation, uid

    def fetch(self, client, uid, headers=False):
        data = ok(client.uid("FETCH", uid, "(RFC822.SIZE)"))
        metadata = b" ".join(x[0] if isinstance(x, tuple) else x for x in data if isinstance(x, (tuple, bytes)))
        match = re.search(rb"RFC822.SIZE (\d+)", metadata)
        if not match or int(match[1]) > MAX_MESSAGE:
            raise Refused()
        data = ok(client.uid("FETCH", uid, "(BODY.PEEK[HEADER])" if headers else "(BODY.PEEK[])"))
        raw = next((x[1] for x in data if isinstance(x, tuple)), None)
        if raw is None or len(raw) > MAX_MESSAGE:
            raise Refused()
        return BytesParser(policy=policy.default).parsebytes(raw)

    def fetch_headers(self, client, uids):
        """Fetch one bounded batch, binding each literal to its requested UID."""
        return [(uid, message) for uid, message, _, _ in self.fetch_sections(client, uids)]

    def fetch_sections(self, client, uids, full=False, budget=None, allow_oversize=False,
                       allow_missing=False, raw_sections=False):
        """Fetch bounded sections and return the actual literal byte counts."""
        if not uids or len(uids) > HEADER_BATCH or any(not uid.isdigit() for uid in uids):
            raise Refused()
        if full and len(uids) != 1:
            raise Refused()
        requested = set(uids)
        if len(requested) != len(uids):
            raise Refused()
        previous_limit = getattr(client, "literal_limit", MAX_MESSAGE)
        previous_budget = getattr(client, "literal_budget", None)
        limit = MAX_MESSAGE if full else MAX_HEADER
        client.literal_limit = limit
        client.literal_budget = min(len(uids) * limit, budget) if budget is not None else len(uids) * limit
        try:
            section = "" if full else "HEADER"
            data = ok(client.uid("FETCH", b",".join(uids).decode("ascii"),
                                 f"(UID RFC822.SIZE BODY.PEEK[{section}]<0.{limit}>)"))
        finally:
            client.literal_limit = previous_limit
            client.literal_budget = previous_budget
        found = {}
        if allow_missing and data == [None]:
            data = []  # imaplib returns this when all requested UIDs were expunged.
        if len(data) % 2:
            raise Refused()
        for index in range(0, len(data), 2):
            literal, trailer = data[index:index + 2]
            if (not isinstance(literal, tuple) or len(literal) != 2
                    or not isinstance(literal[0], bytes) or not isinstance(literal[1], bytes)
                    or not isinstance(trailer, bytes)):
                raise Refused()
            prefix, raw = literal
            match = re.fullmatch(rb"\d+ \((.*?)BODY\[" + section.encode() + rb"\]<0> \{(\d+)\}", prefix, re.I)
            if not match or not trailer.endswith(b")"):
                raise Refused()
            fields = (match[1] + trailer[:-1]).split()
            if len(fields) != 4:
                raise Refused()
            metadata = dict(zip((x.upper() for x in fields[::2]), fields[1::2]))
            if (set(metadata) != {b"UID", b"RFC822.SIZE"}
                    or not all(v.isdigit() and len(v) <= 10 for v in metadata.values())
                    or len(match[2]) > 10):
                raise Refused()
            uid, size = metadata[b"UID"], int(metadata[b"RFC822.SIZE"])
            truncated = not full and len(raw) == limit and not raw.endswith(b"\r\n\r\n")
            if (uid not in requested or uid in found or (size > MAX_MESSAGE and not allow_oversize)
                    or len(raw) != int(match[2]) or len(raw) > min(size, limit)
                    or (full and len(raw) != min(size, limit))
                    or (truncated and not allow_oversize)):
                raise Refused()
            message_size = MAX_MESSAGE + 1 if truncated else size
            message = (None if message_size > MAX_MESSAGE else raw if raw_sections
                       else BytesParser(policy=policy.default).parsebytes(raw))
            found[uid] = (message, len(raw), message_size)
        if not allow_missing and set(found) != requested:
            raise Refused()
        return [(uid, *found.get(uid, (None, 0, MAX_MESSAGE + 1))) for uid in uids]

    def scan_headers(self, client, limit=200):
        uids = self.latest_uids(client, limit)
        while batch := list(itertools.islice(uids, HEADER_BATCH)):
            yield from self.fetch_headers(client, batch)

    def summary(self, grant, folder, generation, uid, message):
        return {"messageId": self.message_id(grant, folder, generation, uid),
                "subject": str(message.get("Subject", ""))[:1000],
                "from": str(message.get("From", ""))[:1000],
                "to": str(message.get("To", ""))[:2000],
                "date": str(message.get("Date", ""))[:200],
                "internetMessageId": str(message.get("Message-ID", ""))[:1000]}

    def folders(self, client):
        result = []
        for line in ok(client.list())[:60]:
            if not isinstance(line, bytes):
                continue
            match = re.fullmatch(rb'\(([^)]*)\) (?:NIL|"[^"]*") (.+)', line)
            if not match:
                continue
            name = match[2].decode("ascii", "replace")
            if name.startswith('"') and name.endswith('"'):
                name = re.sub(r'\\(.)', r'\1', name[1:-1])
            result.append({"name": name, "flags": match[1].decode("ascii", "replace").split()})
        return result

    def search(self, client, grant, args):
        if getattr(client, "search_disconnected", False):
            raise Refused()
        sock = getattr(client, "sock", None)
        previous_timeout = sock.gettimeout() if sock else None
        existing_deadline = getattr(client, "search_deadline", None)
        deadline = existing_deadline if existing_deadline is not None else time.monotonic() + SEARCH_SECONDS
        client.search_deadline = deadline
        client.search_connection = True
        if existing_deadline is None:
            client.inbound_bytes = SEARCH_BYTES
            client.inbound_responses = SEARCH_RESPONSES

        def remaining_time():
            return deadline - time.monotonic()

        try:
            if sock:
                sock.settimeout(min(TIMEOUT, max(deadline - time.monotonic(), 0.000001)))
            return self.search_page(client, grant, args, remaining_time)
        except (imaplib.IMAP4.abort, OSError):
            self.discard_search_connection(client)
            raise
        finally:
            if existing_deadline is None:
                client.search_deadline = None
            client.inbound_bytes = None
            client.inbound_responses = None
            if sock and not getattr(client, "search_disconnected", False):
                try:
                    sock.settimeout(previous_timeout)
                except OSError:
                    pass

    @staticmethod
    def discard_search_connection(client):
        # A partial IMAP response leaves the stream unusable, even if the
        # socket still appears open. Never send another command on it.
        shutdown = getattr(client, "shutdown", None)
        if shutdown is not None and not getattr(client, "search_disconnected", False):
            client.search_disconnected = True
            try:
                shutdown()
            except (imaplib.IMAP4.error, OSError):
                pass

    def search_page(self, client, grant, args, remaining_time):
        folder = args["folder"]
        generation = self.select(client, folder)
        if remaining_time() <= 0:
            raise TimeoutError("IMAP search deadline exceeded")
        criteria = []
        for key, command in (("text", "TEXT"), ("subject", "SUBJECT"), ("from", "FROM"), ("to", "TO")):
            if key in args:
                criteria.extend((command, quoted(args[key])))
        for key, yes, no in (("unread", "UNSEEN", "SEEN"), ("flagged", "FLAGGED", "UNFLAGGED"),
                             ("answered", "ANSWERED", "UNANSWERED")):
            if key in args:
                criteria.append(yes if args[key] else no)
        for key, command in (("after", "SINCE"), ("before", "BEFORE")):
            if key in args:
                from datetime import date, timedelta
                try:
                    value = date.fromisoformat(args[key])
                    if key == "before":
                        value += timedelta(days=1)
                except (ValueError, OverflowError):
                    raise Refused() from None
                criteria.extend((command, value.strftime("%d-%b-%Y")))
        high = self.uid_ceiling(client)
        if remaining_time() <= 0:
            raise TimeoutError("IMAP search deadline exceeded")
        if "cursor" in args:
            cursor = self.unseal(grant, args["cursor"], "cursor")
            if len(cursor) != 3 or cursor[:2] != [folder, generation] or not str(cursor[2]).isdigit():
                raise Refused()
            high = min(high, int(cursor[2]) - 1)
        items, examined, skipped = [], 0, 0
        commands, remaining = 0, SEARCH_BYTES
        next_before = high + 1 if high else None
        initial_before = next_before
        for _ in range(MAX_UID_WINDOWS):
            inbound = getattr(client, "inbound_bytes", None)
            if (high < 1 or commands >= SEARCH_COMMANDS or remaining < UID_WINDOW * 11
                    or inbound is not None and inbound < UID_WINDOW * 11 + RESPONSE_OVERHEAD
                    or remaining_time() <= 0):
                break
            try:
                low, uids = self.uid_window(client, high, criteria)
            except (imaplib.IMAP4.abort, OSError):
                # Keep the last safe boundary if a later SEARCH loses its stream.
                self.discard_search_connection(client)
                if next_before == initial_before:
                    raise
                break
            if remaining_time() <= 0:
                break
            commands += 1
            remaining -= UID_WINDOW * 11  # upper bound on the SEARCH result
            index = 0
            while index < len(uids):
                uid = uids[index]
                full = "hasAttachment" in args
                # Reserve enough space for a server's maximum permitted literal
                # before issuing the command. A new page always has room to progress.
                unit = MAX_MESSAGE if full else MAX_HEADER
                inbound = getattr(client, "inbound_bytes", None)
                available = remaining if inbound is None else min(remaining, max(0, inbound - RESPONSE_OVERHEAD))
                count = min(1 if full else HEADER_BATCH, len(uids) - index, available // unit)
                if commands >= SEARCH_COMMANDS or count < 1 or remaining_time() <= 0:
                    next_before = int(uid) + 1
                    break
                batch = uids[index:index + count]
                commands += 1
                try:
                    sections = self.fetch_sections(client, batch, full=full, budget=remaining,
                                                   allow_oversize=True, allow_missing=True, raw_sections=True)
                    raw = [message for _, message, _, _ in sections if message is not None]
                    parsed = iter(parse_search_sections(raw, full, client.search_deadline))
                    sections = [(uid, next(parsed) if message is not None else None, size, message_size)
                                for uid, message, size, message_size in sections]
                    if remaining_time() <= 0:
                        raise TimeoutError("IMAP search deadline exceeded")
                except (imaplib.IMAP4.abort, OSError):
                    # The whole batch is unprocessed. Discard the stream and
                    # resume at its first UID only if the boundary advanced.
                    self.discard_search_connection(client)
                    retry_before = int(uid) + 1
                    if retry_before == initial_before:
                        raise
                    next_before = retry_before
                    break
                except Refused:
                    # A failed command or malformed response says nothing about
                    # the UID. Keep it on the next page, or fail if no progress
                    # can be returned. Only validated oversized/expunged messages
                    # below are safe to skip.
                    retry_before = int(uid) + 1
                    if retry_before == initial_before:
                        raise
                    next_before = retry_before
                    break
                parse_failed = False
                for uid, message, size, message_size in sections:
                    if message is None and message_size <= MAX_MESSAGE:
                        retry_before = int(uid) + 1
                        if retry_before == initial_before:
                            raise Refused()
                        next_before = retry_before
                        parse_failed = True
                        break
                    remaining -= size
                    examined += 1
                    index += 1
                    next_before = int(uid)
                    if message_size > MAX_MESSAGE:
                        skipped += 1
                    elif not full or message["hasAttachment"] == args["hasAttachment"]:
                        items.append({"messageId": self.message_id(grant, folder, generation, uid.decode()),
                                      **message["summary"]})
                    if len(items) == args["limit"] or examined >= SEARCH_MESSAGES:
                        break
                if parse_failed or len(items) == args["limit"] or examined >= SEARCH_MESSAGES:
                    break
            else:
                next_before = low
                high = low - 1
                continue
            break
        if next_before is not None and next_before == initial_before and high >= 1:
            raise TimeoutError("IMAP search made no progress")
        cursor = self.seal(grant, ["cursor", folder, generation, str(next_before)]) if next_before and next_before > 1 else None
        return {"items": items, "nextCursor": cursor, **({"skippedCount": skipped} if skipped else {})}

    def parts(self, message):
        parts = (part for part in message.walk() if not part.is_multipart() and
                 (part.get_content_disposition() == "attachment" or part.get_filename()))
        return list(itertools.islice(parts, 100))

    @staticmethod
    def message_time(item):
        try:
            return parsedate_to_datetime(item["date"]).timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            return 0

    def read_message(self, client, grant, identifier, args):
        folder, generation, uid = self.resolve(client, grant, identifier)
        message = self.fetch(client, uid)
        result = self.summary(grant, folder, generation, uid, message)
        body = message.get_body(preferencelist=("plain", "html")) if message.is_multipart() else message
        value = body.get_content() if body and body.get_content_maintype() == "text" else ""
        if body and body.get_content_type() == "text/html":
            value = html_text(value)
        limit = args.get("maxBodyChars", 20000)
        result.update(bodyText=value[:limit], truncated=len(value) > limit,
                      replyTo=str(message.get("Reply-To", ""))[:1000],
                      inReplyTo=str(message.get("In-Reply-To", ""))[:1000],
                      references=str(message.get("References", ""))[:4000])
        if args.get("includeHtml"):
            body = message.get_body(preferencelist=("html",)) if message.is_multipart() else message
            value = body.get_content() if body and body.get_content_type() == "text/html" else ""
            result["bodyHtml"] = value[:limit]
        result["attachments"] = [
            {"attachmentId": self.seal(grant, ["attachment", folder, generation, uid, i]),
             "filename": str(part.get_filename() or "attachment")[:255], "contentType": part.get_content_type()}
            for i, part in enumerate(self.parts(message))]
        return result

    def attachment(self, client, grant, identifier):
        fields = self.unseal(grant, identifier, "attachment")
        if len(fields) != 4:
            raise Refused()
        folder, generation, uid, index = fields
        mid = self.message_id(grant, folder, generation, uid)
        self.resolve(client, grant, mid)
        parts = self.parts(self.fetch(client, uid))
        if type(index) is not int or not 0 <= index < len(parts):
            raise Refused()
        part = parts[index]
        data = part.get_payload(decode=True) or b""
        if len(data) > MAX_ATTACHMENT:
            raise Refused()
        return part, data

    def recipients(self, values, grant):
        allowed = {address(a) for a in grant.recipients}
        result = []
        for value in values:
            value = address(value)
            if not grant.open_recipients and value not in allowed:
                raise Refused()
            if value not in result:
                result.append(value)
        if not 1 <= len(result) <= 10:
            raise Refused()
        return result

    def compose(self, config, recipients, subject, body):
        if any(c in subject for c in "\r\n") or len(subject) > 200:
            raise Refused()
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = address(config["address"])
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=False)
        message["Message-ID"] = make_msgid()
        message.set_content(body, cte="quoted-printable")
        return message

    def compose_fields(self, config, grant, args, draft=False):
        groups = [args.get(key, []) for key in ("to", "cc", "bcc")]
        recipients = self.recipients([a for group in groups for a in group], grant)
        if sum(map(len, groups)) != len(recipients):
            raise Refused()
        body = args["bodyText"]
        if args.get("includeSignature", True) and config.get("signature"):
            body += "\n\n" + config["signature"][:5000]
        message = self.compose(config, groups[0], args["subject"], body)
        if groups[1]:
            message["Cc"] = ", ".join(groups[1])
        if draft and groups[2]:
            message["Bcc"] = ", ".join(groups[2])
        if args.get("bodyHtml"):
            message.add_alternative(args["bodyHtml"], subtype="html")
        self.add_attachments(message, args.get("attachments", []))
        return message, recipients

    def add_attachments(self, message, attachments):
        for item in attachments:
            data = base64.b64decode(item["contentBase64"], validate=True)
            main, sub = item["contentType"].split("/", 1)
            message.add_attachment(data, maintype=main, subtype=sub, filename=item["filename"])

    def approval_recipients(self, grant, operation, args):
        """Resolve recipients for a write preview without mutating the mailbox."""
        self.preflight(grant, args)
        if operation in ("send_email", "save_email_draft", "forward_email"):
            return self.recipients([a for k in ("to", "cc", "bcc") for a in args.get(k, [])], grant)
        if operation not in ("reply_to_email", "send_email_draft", "respond_to_email_invitation"):
            return []
        config = self.config(grant)
        with self.imap(config["imap"]) as client:
            if operation == "send_email_draft":
                folder, _, uid = self.resolve(client, grant, args["messageId"])
                if folder != config.get("draftsFolder"):
                    raise Refused()
                flags = ok(client.uid("FETCH", uid, "(FLAGS)"))
                if not any(isinstance(x, bytes) and b"\\Draft" in x for x in flags):
                    raise Refused()
                original = self.fetch(client, uid)
            else:
                original = self.get_original(client, grant, args["messageId"])
            if operation == "respond_to_email_invitation":
                calendar = next((p for p in original.walk() if p.get_content_type() == "text/calendar"), None)
                if not calendar:
                    raise Refused()
                text = re.sub(r"\r?\n[ \t]", "", calendar.get_content())
                events = re.findall(r"(?ims)^BEGIN:VEVENT\r?\n(.*?)^END:VEVENT\r?$", text)
                if len(events) != 1:
                    raise Refused()
                organizers = re.findall(r"(?im)^ORGANIZER(?:;[^:\r\n]*)?:mailto:([^\r\n]+)\r?$", events[0])
                if len(organizers) != 1:
                    raise Refused()
                values = organizers
            else:
                keys = ("To", "Cc", "Bcc") if operation == "send_email_draft" else (
                    ("Reply-To" if original.get("Reply-To") else "From",)
                    + (("To", "Cc") if args.get("replyAll") else ())
                )
                values = [a for _, a in getaddresses([str(original.get(k, "")) for k in keys])
                          if a and (operation == "send_email_draft" or
                                    a.lower() != address(config["address"]).lower())]
            return self.recipients(values, grant)

    def check_approved_recipients(self, recipients):
        expected = getattr(self, "approved_recipients", None)
        if expected is not None and list(recipients) != list(expected):
            raise Refused()

    def send(self, config, grant, message, recipients):
        recipients = self.recipients(recipients, grant)
        self.check_approved_recipients(recipients)
        with self.smtp(config) as client:
            # No retry, even if the server disconnects after accepting DATA.
            refused = client.send_message(message, from_addr=address(config["address"]), to_addrs=recipients)
            return {"status": "partial" if refused else "accepted",
                    "acceptedCount": len(recipients) - len(refused), "refusedCount": len(refused)}

    @contextmanager
    def smtp(self, config):
        smtp = config["smtp"]
        if smtp.get("tls", "ssl") not in ("ssl", "starttls"):
            raise Refused()
        cls = PinnedSMTPSSL if smtp.get("tls", "ssl") == "ssl" else PinnedSMTP
        kwargs = {"context": self.tls} if cls is PinnedSMTPSSL else {}
        if smtp.get("allowPrivate") is True:
            cls = PrivateSMTPSSL if cls is PinnedSMTPSSL else PrivateSMTP
        client = cls(smtp["host"], smtp.get("port", 465), timeout=TIMEOUT, **kwargs)
        try:
            if cls in (PinnedSMTP, PrivateSMTP):
                client.starttls(context=self.tls)
            if "accessToken" in smtp:
                payload = xoauth2(smtp["username"], smtp["accessToken"]).decode("ascii")
                client.ehlo_or_helo_if_needed()
                try:
                    client.auth("XOAUTH2", lambda challenge=None: payload if challenge is None else "")
                except smtplib.SMTPAuthenticationError as exc:
                    if exc.smtp_code == 535:
                        raise AuthenticationRejected() from None
                    raise
            else:
                client.login(os.environ[smtp["usernameEnv"]], os.environ[smtp["passwordEnv"]])
            yield client
        finally:
            try:
                client.close()
            except Exception:
                pass

    def test(self, config, protocol):
        result = {}
        for name, connect in (("imap", lambda: self.imap(config["imap"])),
                              ("smtp", lambda: self.smtp(config))):
            if protocol not in (name, "both"):
                continue
            try:
                with connect():
                    result[name] = "connected"
            except Exception:
                result[name] = "failed"
        return result

    def change_messages(self, client, config, grant, args, mark=None):
        outcomes = []
        groups = set()
        for identifier in args["messageIds"]:
            fields = self.unseal(grant, identifier, "message")
            if len(fields) != 3:
                raise Refused()
            folder, generation, uid = fields
            if not isinstance(uid, str) or not uid.isdigit():
                raise Refused()
            groups.add((folder, generation))
        if len(groups) > 5:
            raise Refused()
        for index, identifier in enumerate(args["messageIds"]):
            folder, generation, uid = self.unseal(grant, identifier, "message")
            try:
                if self.select(client, folder, readonly=False) != generation:
                    raise Refused()
                action = "mark" if mark is not None else args["action"]
                flag = {"flag": ("+FLAGS.SILENT", r"(\Flagged)"),
                        "unflag": ("-FLAGS.SILENT", r"(\Flagged)"),
                        "mark_answered": ("+FLAGS.SILENT", r"(\Answered)"),
                        "mark": ("+FLAGS.SILENT" if mark else "-FLAGS.SILENT", r"(\Seen)")}.get(action)
                if flag:
                    ok(client.uid("STORE", uid, *flag))
                elif action in ("add_labels", "remove_labels"):
                    if "X-GM-EXT-1" not in client.capabilities:
                        raise Refused()
                    labels = "(" + " ".join(quoted(label) for label in args["labels"]) + ")"
                    operation = "+X-GM-LABELS.SILENT" if action == "add_labels" else "-X-GM-LABELS.SILENT"
                    ok(client.uid("STORE", uid, operation, labels))
                elif action in ("move", "copy", "archive", "delete", "junk", "not_junk"):
                    setting = {"archive": "archiveFolder", "delete": "trashFolder",
                               "junk": "junkFolder", "not_junk": "inboxFolder"}.get(action)
                    target = args.get("targetFolder") or config.get(setting or "")
                    if action == "delete" and args.get("permanent"):
                        if "UIDPLUS" not in client.capabilities:
                            raise Refused()
                        ok(client.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)"))
                        ok(client.uid("EXPUNGE", uid))
                    elif not target:
                        raise Refused()
                    elif action == "copy":
                        ok(client.uid("COPY", uid, quoted(target)))
                    elif "MOVE" in client.capabilities:
                        ok(client.uid("MOVE", uid, quoted(target)))
                    elif "UIDPLUS" in client.capabilities:
                        ok(client.uid("COPY", uid, quoted(target)))
                        ok(client.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)"))
                        ok(client.uid("EXPUNGE", uid))
                    else:
                        raise Refused()
                else:
                    raise Refused()
                outcomes.append({"messageId": identifier, "status": "changed"})
            except Refused:
                outcomes.append({"messageId": identifier, "status": "failed_or_unknown"})
            except (imaplib.IMAP4.error, OSError):
                # The server may have applied the command before the connection
                # failed. Do not send further commands on that connection.
                outcomes.append({"messageId": identifier, "status": "failed_or_unknown"})
                outcomes.extend({"messageId": pending, "status": "not_attempted"}
                                for pending in args["messageIds"][index + 1:])
                break
        if any(item["status"] != "changed" for item in outcomes):
            raise MutationUncertain(outcomes)
        return {"items": outcomes}

    def draft(self, client, config, message):
        folder = config.get("draftsFolder")
        if not folder:
            raise Refused()
        ok(client.append(quoted(folder), r"(\Draft)", None, message.as_bytes(policy=policy.SMTP)))
        return {"status": "saved"}

    def get_original(self, client, grant, identifier):
        folder, generation, uid = self.resolve(client, grant, identifier)
        return self.fetch(client, uid)

    def send_composed(self, client, config, grant, message, recipients, save=False):
        recipients = self.recipients(recipients, grant)
        self.check_approved_recipients(recipients)
        if save:
            return self.draft(client, config, message)
        result = self.send(config, grant, message, recipients)
        # Sent-copy is optional and its failure never implies a failed send.
        folder = config.get("sentFolder")
        if folder:
            try:
                ok(client.append(quoted(folder), r"(\Seen)", None, message.as_bytes(policy=policy.SMTP)))
                result["sentCopy"] = "saved"
            except Exception:
                result["sentCopy"] = "unknown"
        return result

    def reply_or_forward(self, client, config, grant, name, args):
        original = self.get_original(client, grant, args["messageId"])
        if name == "reply_to_email":
            headers = [str(original.get("Reply-To") or original.get("From") or "")]
            if args.get("replyAll"):
                headers.extend(str(original.get(key, "")) for key in ("To", "Cc"))
            own = address(config["address"])
            recipients = [a for _, a in getaddresses(headers) if a and a.lower() != own.lower()]
            recipients = self.recipients(recipients, grant)
            subject = str(original.get("Subject", ""))[:195].replace("\r", "").replace("\n", "")
            if not subject.lower().startswith("re:"):
                subject = "Re: " + subject
            body = args["bodyText"]
            if args.get("includeSignature", True) and config.get("signature"):
                body += "\n\n" + config["signature"][:5000]
            if args.get("quoteOriginal", True):
                part = original.get_body(preferencelist=("plain", "html")) if original.is_multipart() else original
                if part and part.get_content_maintype() == "text":
                    quoted_body = part.get_content()
                    if part.get_content_type() == "text/html":
                        quoted_body = html_text(quoted_body)
                    body += "\n\n" + "\n".join("> " + line for line in quoted_body[:10000].splitlines())
            message = self.compose(config, recipients, subject, body)
            mid = str(original.get("Message-ID", ""))
            if re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", mid) and len(mid) <= 998:
                message["In-Reply-To"] = mid
                refs = re.findall(r"<[^<>\s]+@[^<>\s]+>", str(original.get("References", "")))[:20]
                message["References"] = " ".join([*refs, mid])[:4000]
            self.add_attachments(message, args.get("attachments", []))
        else:
            groups = [args.get(key, []) for key in ("to", "cc", "bcc")]
            recipients = self.recipients([a for group in groups for a in group], grant)
            if sum(map(len, groups)) != len(recipients):
                raise Refused()
            subject = str(original.get("Subject", ""))[:195].replace("\r", "").replace("\n", "")
            if not subject.lower().startswith("fwd:"):
                subject = "Fwd: " + subject
            part = original.get_body(preferencelist=("plain", "html")) if original.is_multipart() else original
            body = args.get("bodyText", "") + "\n\n"
            if part and part.get_content_maintype() == "text":
                content = part.get_content()
                body += (html_text(content) if part.get_content_type() == "text/html" else content)[:10000]
            if args.get("includeSignature", True) and config.get("signature"):
                body += "\n\n" + config["signature"][:5000]
            message = self.compose(config, groups[0], subject, body)
            if groups[1]:
                message["Cc"] = ", ".join(groups[1])
            if groups[2] and args.get("saveAsDraft"):
                message["Bcc"] = ", ".join(groups[2])
            if args.get("includeAttachments", True):
                parts = self.parts(original)
                if len(parts) > 3:
                    raise Refused()
                for part in parts:
                    data = part.get_payload(decode=True) or b""
                    if len(data) > MAX_ATTACHMENT:
                        raise Refused()
                    filename = re.sub(r"[^A-Za-z0-9._ -]", "_", str(part.get_filename() or "attachment"))[:200]
                    message.add_attachment(data, maintype=part.get_content_maintype(),
                                           subtype=part.get_content_subtype(), filename=filename)
        result = self.send_composed(client, config, grant, message, recipients, args.get("saveAsDraft", False))
        if name == "reply_to_email" and result["status"] == "accepted":
            result["originalMarkedAnswered"] = False
            try:
                folder, generation, uid = self.resolve(client, grant, args["messageId"])
                if self.select(client, folder, readonly=False) != generation:
                    raise Refused()
                ok(client.uid("STORE", uid, "+FLAGS.SILENT", r"(\Answered)"))
                result["originalMarkedAnswered"] = True
            except Exception:
                result["originalMarkedAnswered"] = "unknown"
        return result

    def invitation(self, client, config, grant, args):
        original = self.get_original(client, grant, args["messageId"])
        calendar = next((p for p in original.walk() if p.get_content_type() == "text/calendar"), None)
        if not calendar:
            raise Refused()
        text = calendar.get_content()
        if len(text) > 100000:
            raise Refused()
        text = re.sub(r"\r?\n[ \t]", "", text)
        if not re.search(r"(?im)^METHOD:REQUEST\r?$", text):
            raise Refused()
        events = re.findall(r"(?ims)^BEGIN:VEVENT\r?\n(.*?)^END:VEVENT\r?$", text)
        if len(events) != 1:
            raise Refused()
        event = events[0]
        uid = re.findall(r"(?im)^UID:([^\r\n]{1,250})\r?$", event)
        organizer = re.findall(r"(?im)^ORGANIZER(?:;[^:\r\n]*)?:mailto:([^\r\n]+)\r?$", event)
        if len(uid) != 1 or len(organizer) != 1 or not re.fullmatch(r"[A-Za-z0-9._@+-]+", uid[0]):
            raise Refused()
        sequence = re.findall(r"(?im)^SEQUENCE:([^\r\n]*)\r?$", event)
        recurrence = re.findall(r"(?im)^(RECURRENCE-ID[^\r\n]*)\r?$", event)
        if (len(sequence) > 1 or (sequence and not re.fullmatch(r"[0-9]{1,9}", sequence[0]))
                or len(recurrence) > 1):
            raise Refused()
        if recurrence and not re.fullmatch(
            r"RECURRENCE-ID(?:;VALUE=DATE|;TZID=[A-Za-z0-9_+./-]+)?"
            r":(?:[0-9]{8}|[0-9]{8}T[0-9]{6}Z?)", recurrence[0], re.IGNORECASE
        ):
            # Never turn an unsupported instance response into a series response.
            raise Refused()
        recipients = self.recipients(organizer, grant)
        status = {"accepted": "ACCEPTED", "declined": "DECLINED", "tentative": "TENTATIVE"}[args["response"]]
        own = address(config["address"])
        ics = "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Orcheo//Mail//EN",
                              "METHOD:REPLY", "BEGIN:VEVENT", "UID:" + uid[0],
                              "DTSTAMP:" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
                              *(["SEQUENCE:" + sequence[0]] if sequence else []), *recurrence,
                              "ORGANIZER:mailto:" + recipients[0],
                              "ATTENDEE;PARTSTAT=" + status + ":mailto:" + own,
                              "END:VEVENT", "END:VCALENDAR", ""])
        message = self.compose(config, recipients, "Invitation response", args.get("comment") or status)
        message.add_alternative(ics, subtype="calendar", params={"method": "REPLY"})
        return self.send_composed(client, config, grant, message, recipients)

    def scan(self, client, grant, folder, limit=200):
        generation = self.select(client, folder)
        for uid, message in self.scan_headers(client, limit):
            yield self.summary(grant, folder, generation, uid.decode(), message)

    def call(self, mailbox, operation, arguments, grant):
        if mailbox != grant.mailbox:
            raise Refused()
        config = self.config(grant)
        args = arguments
        self.preflight(grant, args)
        if operation == "send_email":
            message, recipients = self.compose_fields(config, grant, args)
            result = self.send(config, grant, message, recipients)
            if config.get("sentFolder"):
                try:
                    with self.imap(config["imap"]) as client:
                        ok(client.append(quoted(config["sentFolder"]), r"(\Seen)", None,
                                         message.as_bytes(policy=policy.SMTP)))
                    result["sentCopy"] = "saved"
                except Exception:
                    result["sentCopy"] = "unknown"
            return result
        if operation == "search_emails":
            with self.imap(config["imap"], search=True) as client:
                return self.search(client, grant, args)
        with self.imap(config["imap"]) as client:
            if operation == "list_email_folders":
                return {"folders": self.folders(client)}
            if operation == "get_email":
                return self.read_message(client, grant, args["messageId"], args)
            if operation == "get_email_thread":
                original = self.get_original(client, grant, args["messageId"])
                mid = str(original.get("Message-ID", ""))
                if not mid:
                    raise Refused()
                def thread_ids(message):
                    headers = " ".join(str(message.get(k, ""))[:4000]
                                       for k in ("Message-ID", "References", "In-Reply-To"))
                    return set(re.findall(r"<[^<>\s]+>", headers))

                identifiers = thread_ids(original)
                folder = self.unseal(grant, args["messageId"], "message")[0]
                folders = list(dict.fromkeys([folder, *([config["sentFolder"]] if config.get("sentFolder") else [])]))
                items = []
                for f in folders:
                    generation = self.select(client, f)
                    for uid, msg in self.scan_headers(client):
                        if identifiers & thread_ids(msg):
                            items.append(self.summary(grant, f, generation, uid.decode(), msg))
                return {"messages": sorted(items, key=self.message_time)[:args["limit"]]}
            if operation == "find_email_contacts":
                contacts = {}
                folders = list(dict.fromkeys(["INBOX", *([config["sentFolder"]] if config.get("sentFolder") else [])]))
                for f in folders:
                    for item in self.scan(client, grant, f):
                        for name, addr in getaddresses([item["from"], item["to"]]):
                            if args["query"].lower() in (name + " " + addr).lower():
                                contacts.setdefault(addr, {"email": addr, "name": name, "messages": 0})["messages"] += 1
                return {"contacts": list(contacts.values())[:args["limit"]]}
            if operation == "get_email_event_details":
                message = self.get_original(client, grant, args["messageId"])
                body = message.get_body(preferencelist=("plain", "html")) if message.is_multipart() else message
                value = body.get_content() if body and body.get_content_maintype() == "text" else ""
                urls = list(dict.fromkeys(re.findall(r"https://[^\s<>\"]{1,1000}", value)))[:10]
                invites = []
                for part in message.walk():
                    if part.get_content_type() == "text/calendar":
                        invites.append(calendar_fields(part.get_content()))
                return {"urls": urls, "calendarInvites": invites[:5]}
            if operation in ("read_email_attachment", "download_email_attachment"):
                part, data = self.attachment(client, grant, args["attachmentId"])
                result = {"filename": str(part.get_filename() or "attachment")[:255], "contentType": part.get_content_type()}
                if operation == "download_email_attachment":
                    result["contentBase64"] = base64.b64encode(data).decode()
                else:
                    limit = args.get("maxChars", 20000)
                    if part.get_content_type() == "application/pdf":
                        from .mail_pdf import extract
                        value = extract(data, limit + 1)
                    elif part.get_content_maintype() == "text" or part.get_content_type() in ("application/json", "application/xml"):
                        value = data.decode(part.get_content_charset() or "utf-8", errors="replace")
                    else:
                        raise Refused()
                    if part.get_content_type() == "text/html":
                        value = html_text(value)
                    result.update(text=value[:limit], truncated=len(value) > limit)
                return result
            if operation in ("mark_emails_read", "mark_emails_unread", "manage_email_messages"):
                mark = None if operation == "manage_email_messages" else operation == "mark_emails_read"
                return self.change_messages(client, config, grant, args, mark)
            if operation == "save_email_draft":
                message, recipients = self.compose_fields(config, grant, args, draft=True)
                self.check_approved_recipients(recipients)
                return self.draft(client, config, message)
            if operation == "send_email_draft":
                folder, _, uid = self.resolve(client, grant, args["messageId"])
                if folder != config.get("draftsFolder"):
                    raise Refused()
                flags = ok(client.uid("FETCH", uid, "(FLAGS)"))
                if not any(isinstance(x, bytes) and b"\\Draft" in x for x in flags):
                    raise Refused()
                original = self.fetch(client, uid)
                groups = [[a for _, a in getaddresses([str(original.get(k, ""))]) if a]
                          for k in ("To", "Cc", "Bcc")]
                recipients = self.recipients([a for group in groups for a in group], grant)
                if not groups[0]:
                    raise Refused()
                plain = original.get_body(preferencelist=("plain",)) if original.is_multipart() else original
                html = original.get_body(preferencelist=("html",)) if original.is_multipart() else original
                if plain and plain.get_content_type() != "text/plain":
                    plain = None
                if html and html.get_content_type() != "text/html":
                    html = None
                if not plain and not html:
                    raise Refused()
                content = plain.get_content() if plain else html_text(html.get_content())
                subject = str(original.get("Subject", ""))[:200].replace("\r", "").replace("\n", "")
                message = self.compose(config, groups[0], subject, content[:100000])
                if html:
                    message.add_alternative(html.get_content()[:100000], subtype="html")
                if groups[1]:
                    message["Cc"] = ", ".join(groups[1])
                parts = self.parts(original)
                if len(parts) > 3:
                    raise Refused()
                for part in parts:
                    data = part.get_payload(decode=True) or b""
                    if len(data) > MAX_ATTACHMENT:
                        raise Refused()
                    filename = re.sub(r"[^A-Za-z0-9._ -]", "_", str(part.get_filename() or "attachment"))[:200]
                    message.add_attachment(data, maintype=part.get_content_maintype(),
                                           subtype=part.get_content_subtype(), filename=filename)
                result = self.send_composed(client, config, grant, message, recipients)
                result["draftRemoved"] = False
                if result["status"] == "accepted" and "UIDPLUS" in client.capabilities:
                    try:
                        if self.select(client, folder, readonly=False) != self.unseal(grant, args["messageId"], "message")[1]:
                            raise Refused()
                        ok(client.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)"))
                        ok(client.uid("EXPUNGE", uid))
                        result["draftRemoved"] = True
                    except Exception:
                        result["draftRemoved"] = "unknown"
                return result
            if operation in ("reply_to_email", "forward_email"):
                return self.reply_or_forward(client, config, grant, operation, args)
            if operation == "respond_to_email_invitation":
                return self.invitation(client, config, grant, args)
        raise Refused()
