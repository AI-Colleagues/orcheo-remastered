"""The bundled `browser` MCP server: headless Chromium over stdio.

The worker starts it for a run that calls a browser tool, and Chromium starts
on the first call. The tools read public web pages, each in a fresh anonymous
context. What a page may send is decided below its JavaScript:

- `Filter` sees every request at Chromium's browser target and lets only GET,
  HEAD and OPTIONS through. It also gives each document and worker a policy
  that allows no WebSocket.
- `Gate`, a proxy in this process, is the only way out. It refuses every
  address that isn't public, a plain request other than those three or one
  with a body, and a tunnel that isn't TLS offering HTTP/2, which a
  WebSocket's never is. It passes one plain request on each connection.

Pages are untrusted: a page that fails is returned as data, so that one bad
address doesn't fail a run.
"""

from __future__ import annotations

import asyncio
import base64
import bisect
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
from importlib.resources import files
from urllib.parse import urldefrag, urlsplit

from jsonschema import Draft202012Validator

from .bundled import UNSANDBOXED
from .mcp import PROTOCOL

# Orcheo waits 120 seconds for a reply, so a call settles what it has first.
CALL_SECONDS = 100
PAGE_SECONDS = 60
# The longest Chromium may take to start. A call's time includes it.
START_SECONDS = 30
CONNECT_SECONDS = 15
# The longest the browser may take to say what it wants of the proxy.
OPENING_SECONDS = 30
CONCURRENCY = 3
# A page that moves itself is settled again, this often at most.
MOVES = 5
# The longest to wait for a page that has set off to arrive.
ARRIVAL_SECONDS = 10
# A result must fit Orcheo's 2 MiB limit on one message.
PAGE_BYTES = 500_000
RESULT_BYTES = 1_500_000
# READ_PAGE's own cuts keep its reply under this many characters of JSON,
# which is then cut to PAGE_BYTES outside the page.
READ_CHARS = 10_000_000
# A document is held whole while its policy is added.
DOCUMENT_BYTES = 10_000_000
URL_CHARS = 8000
METHODS = {"GET", "HEAD", "OPTIONS"}
# The most of a site's answer that is held to rewrite its headers. Chromium
# takes no longer ones.
HEAD_BYTES = 256 * 1024
# Where headers end, and the start of an answer that isn't the last one.
HEAD_END = re.compile(rb"\r?\n\r?\n")
INTERIM = re.compile(rb"HTTP/\d\.\d +1", re.IGNORECASE)
PORTS = {80, 443}
SKIPPED = {"Image", "Media", "Font"}
NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Azure's address for its platform services inside each VM, in public space.
AZURE_PLATFORM = ipaddress.ip_address("168.63.129.16")
# What a document or a worker may connect to. It names no ws: or wss: source,
# so none of them opens a WebSocket, over HTTP/1.1 or HTTP/2.
POLICY = "connect-src http: https: data: blob:"
# Neither QUIC nor WebRTC would go through the proxy. The filter isn't relied
# on for what a shared worker or fetchLater sends.
FLAGS = [
    "--disable-shared-workers",
    "--disable-blink-features=FetchLaterAPI",
    "--disable-quic",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
]
CONTEXT = {"accept_downloads": False, "service_workers": "block"}
REDIRECTS = {301, 302, 303, 307, 308}
# A speculation rules prefetch passes the filter by, and so does the
# navigation that then takes its document, which has no policy. Run before any
# of the document's own scripts, this stops it and asks for it again.
REFETCH = """
(() => {
  const [entry] = performance.getEntriesByType('navigation');
  if (document.prerendering) {
    stop();
    document.addEventListener('prerenderingchange', () => location.reload());
  } else if (entry?.deliveryType === 'navigational-prefetch') {
    stop();
    location.reload();
  }
})();
"""
# The header of an answer that is the proxy's own, not a site's.
MARK = "x-orcheo-proxy"
# For tests only: host:port pairs that skip the address and port checks. The
# worker builds this process's environment itself, so neither a recipe nor a
# workspace's settings can set it.
ALLOW = "ORCHEO_BROWSER_TEST_ALLOW"
# What Chromium, and Playwright for it, say when a host won't let Chromium make
# its own sandbox.
REFUSED_SANDBOX = (
    "Chromium sandboxing failed",
    "No usable sandbox",
    "crbug.com/638180",  # Running as root.
    "crbug.com/357670",  # A setuid sandbox helper that isn't set up.
)

# Runs a function in a page. Only a short text leaves it: V and the value's
# JSON, L when that is over the limit, or E and the error. The page can replace
# the functions used here, but not `typeof` or a string's length.
CALL = r"""
async function (arg, limit) {
  try {
    const target = (__SCRIPT__
    );
    const value = await (typeof target === 'function' ? target(arg) : target);
    const text = JSON.stringify(value, (key, item) => {
      if (typeof item === 'number' && item - item !== 0) throw new TypeError(item + " isn't JSON");
      return item;
    });
    if (text === undefined) return 'Vnull';
    if (typeof text !== 'string') return 'E';
    return text.length > limit ? 'L' : 'V' + text;
  } catch (error) {
    try {
      let message = `${error}`;
      if (message.length > 300) message = message.slice(0, 300);
      return typeof message === 'string' && message.length <= 300 ? 'E' + message : 'E';
    } catch (another) {
      return 'E';
    }
  }
}
"""

# Runs in an isolated world, which shares the page's DOM but none of its
# JavaScript. A cut never leaves half a surrogate pair.
READ_PAGE = r"""
() => {
  const cut = (value, size) => {
    const text = value.slice(0, size);
    return /[\uD800-\uDBFF]$/.test(text) ? text.slice(0, -1) : text;
  };
  const clean = (value, size) => cut((value || '').replace(/\s+/g, ' ').trim(), size);
  const full = (document.body ? document.body.innerText : '').trim();
  let truncated = full.length > 50000;
  const links = [];
  const seen = new Set();
  for (const anchor of document.querySelectorAll('a[href]')) {
    let url = anchor.href;
    if (typeof url !== 'string' || !/^https?:/.test(url) || seen.has(url)) continue;
    // Remove userinfo before cutting, so a long username can't be cut in half.
    let address;
    try { address = new URL(url); } catch { continue; }
    address.username = '';
    address.password = '';
    url = address.href;
    if (seen.has(url)) continue;
    if (links.length >= 300) { truncated = true; break; }
    seen.add(url);
    links.push({url: cut(url, 2000), text: clean(anchor.innerText, 200)});
  }
  const meta = {};
  for (const element of document.querySelectorAll('meta[content]')) {
    let key = element.getAttribute('property') || element.getAttribute('name');
    if (!key || !/^(description$|og:|twitter:|article:)/.test(key)) continue;
    key = cut(key, 200);
    if (Object.keys(meta).length >= 50 || key in meta) continue;
    meta[key] = cut(element.getAttribute('content'), 2000);
  }
  const jsonld = [];
  let size = 0;
  for (const element of document.querySelectorAll('script[type="application/ld+json"]')) {
    size += element.textContent.length;
    if (size > 100000) { truncated = true; break; }
    try { jsonld.push(JSON.parse(element.textContent)); } catch (error) {}
  }
  return {title: cut(document.title, 500), text: cut(full, 50000),
          links, meta, jsonld, truncated};
}
"""
TOO_LARGE = object()


class Refused(Exception):
    """An address the browser must not reach."""


class ScriptError(Exception):
    """What a script raised in the page."""


class Unreadable(Exception):
    """A page with no document to read. Its arguments are the error, the detail,
    and the status and address the page's result gives."""


def is_public(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        # Python considers the deprecated site-local range global.
        if ip.is_site_local:
            return False
        # An IPv6 address can carry the IPv4 address that traffic reaches.
        embedded = ip.ipv4_mapped or ip.sixtofour
        if ip.teredo:
            embedded = ip.teredo[1]
        if ip in NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        ip = embedded or ip
    return (
        ip.is_global
        and not ip.is_reserved
        and not ip.is_multicast
        and ip != AZURE_PLATFORM
    )


async def pipe(source, sink):
    try:
        while block := await source.read(65536):
            sink.write(block)
            await sink.drain()
    except OSError:
        pass
    finally:
        sink.close()


def closing(head):
    """An answer's headers, saying that the connection closes after it."""
    kept, dropped = [], False
    for line in head.rstrip(b"\r\n").split(b"\n"):
        line = line.rstrip(b"\r")
        # A line that starts with a space continues the header before it.
        if not line.startswith((b" ", b"\t")):
            name = line.partition(b":")[0].strip().lower()
            dropped = name in (b"connection", b"keep-alive", b"proxy-connection")
        if not dropped:
            kept.append(line)
    return b"\r\n".join([*kept, b"Connection: close", b"", b""])


async def relay_answer(source, sink):
    """Pass a site's answer back, telling the browser not to use the connection
    again: a site may keep it open whatever the request asked."""
    data = sent = b""
    searched = 0
    try:
        while True:
            if end := HEAD_END.search(data, searched):
                head = data[: end.end()]
                # Chromium reads an answer with no status line as all body.
                if b"http" not in head[:8].lower():
                    break
                data, searched = data[end.end() :], 0
                if INTERIM.match(head):
                    sent += head
                    continue
                sent += closing(head)
                break
            # An end that is split between reads starts at most 3 bytes back.
            searched = max(0, len(data) - 3)
            if len(data) > HEAD_BYTES or not (block := await source.read(65536)):
                break
            data += block
    except OSError:
        pass
    sink.write(sent + data)
    await pipe(source, sink)


async def hear_out(reader, upstream):
    """Relay nothing more from the browser: a second request would reach the
    site unchecked. Its end of the connection, or anything it sends, closes the
    site's."""
    try:
        await reader.read(1)
    except OSError:
        pass
    finally:
        upstream.close()


async def client_hello(reader):
    """Read a TLS ClientHello: its bytes and the protocols it offers (ALPN).
    Anything else raises ValueError."""
    raw = message = b""
    while len(message) < 4 or len(message) < 4 + int.from_bytes(message[1:4], "big"):
        header = await reader.readexactly(5)
        length = int.from_bytes(header[3:], "big")
        # A handshake record, of the size TLS allows.
        if header[:2] != b"\x16\x03" or not 0 < length <= 16384 or len(message) > 65536:
            raise ValueError
        record = await reader.readexactly(length)
        raw, message = raw + header + record, message + record
    if message[0] != 1:
        raise ValueError
    return raw, offered(message[4 : 4 + int.from_bytes(message[1:4], "big")])


def offered(hello):
    """The protocol names in a ClientHello's ALPN extension."""

    def skip(position, width):
        return position + width + int.from_bytes(hello[position : position + width], "big")

    # Past the version and random, the session ID, cipher suites and
    # compression methods, and the extensions' own length.
    position = skip(skip(skip(34, 1), 2), 1) + 2
    while position + 4 <= len(hello):
        kind = int.from_bytes(hello[position : position + 2], "big")
        if kind == 16:
            names, at, end = [], position + 6, skip(position + 2, 2)
            while at < end:
                names.append(hello[at + 1 : skip(at, 1)])
                at = skip(at, 1)
            return names
        position = skip(position + 2, 2)
    return []


class Gate:
    """The HTTP proxy that all of the browser's traffic goes through. It
    resolves each name itself and connects to an address it checked, so a
    name can't resolve to something else in between."""

    def __init__(self, allow=()):
        self.allow = set(allow)
        self.refused = set()
        self.server = None
        self.port = None
        # Chromium takes the proxy's answer to a plain HTTP request for the
        # site's own, so it carries a mark that no site can guess.
        self.mark = secrets.token_hex(16)

    async def resolve(self, host, port):
        """The addresses to try for this host, every one of them public."""
        if f"{host}:{port}" in self.allow:
            return [host]
        if host and port in PORTS:
            try:
                found = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
            except UnicodeError:
                raise OSError("unresolvable") from None
            addresses = list(dict.fromkeys(item[4][0] for item in found))
            if addresses and all(is_public(address) for address in addresses):
                return addresses
        self.refused.add((host, port))
        raise Refused

    async def connect(self, addresses, port):
        """A connection to the first address that answers, as a browser would
        find it."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CONNECT_SECONDS
        for index, address in enumerate(addresses):
            # Leave the later addresses their share of the time.
            share = (deadline - loop.time()) / (len(addresses) - index)
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(address, port), share
                )
            except (OSError, asyncio.TimeoutError):
                if index == len(addresses) - 1:
                    raise

    async def admit(self, reader):
        """What a tunnel starts with, if it may be relayed: a TLS ClientHello
        that offers HTTP/2. A WebSocket without TLS starts in plain text, and
        one with TLS offers only HTTP/1.1."""
        try:
            opening, protocols = await asyncio.wait_for(
                client_hello(reader), OPENING_SECONDS
            )
        except (
            OSError,
            ValueError,
            asyncio.TimeoutError,
            asyncio.IncompleteReadError,
        ):
            return None
        return opening if b"h2" in protocols else None

    def permits(self, method, fields):
        """Whether a request without TLS may be sent: a read, with no body."""
        for field in fields:
            name, _, value = field.lower().partition(b":")
            name, value = name.strip(), value.strip()
            if name in (b"upgrade", b"transfer-encoding"):
                return False
            if name == b"content-length" and value != b"0":
                return False
        return method in METHODS

    def answer(self, writer, status):
        writer.write(
            f"HTTP/1.1 {status}\r\n{MARK}: {self.mark}\r\nContent-Length: 0\r\n"
            "Connection: close\r\n\r\n".encode()
        )

    async def start(self):
        if self.server is None:
            self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
            self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, reader, writer):
        upstream = None
        try:
            head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), OPENING_SECONDS
            )
            line, _, headers = head.partition(b"\r\n")
            method, target, version = line.split(b" ")
            tunnel = method == b"CONNECT"
            parts = urlsplit(("//" if tunnel else "") + target.decode("ascii"))
            fields = headers.split(b"\r\n")
            if not tunnel:
                if parts.scheme != "http":
                    raise ValueError
                if not self.permits(method.decode("ascii"), fields):
                    self.answer(writer, "403 Forbidden")
                    return
            port = parts.port or 80
            addresses = await self.resolve(parts.hostname, port)
            incoming, upstream = await self.connect(addresses, port)
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                opening = await self.admit(reader)
                if opening is None:
                    return
                upstream.write(opening)
                await asyncio.gather(pipe(reader, upstream), pipe(incoming, writer))
            else:
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                kept = [
                    field
                    for field in fields
                    if field
                    and not field.lower().startswith((b"connection:", b"proxy-"))
                ]
                # One request per connection: the next may name another host,
                # or a method that isn't a read.
                upstream.write(
                    b"\r\n".join(
                        [
                            b" ".join([method, path.encode("ascii"), version]),
                            *kept,
                            b"Connection: close",
                            b"",
                            b"",
                        ]
                    )
                )
                await asyncio.gather(
                    hear_out(reader, upstream), relay_answer(incoming, writer)
                )
        except Refused:
            self.answer(writer, "403 Forbidden")
        except (
            OSError,
            ValueError,
            asyncio.TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            self.answer(writer, "502 Bad Gateway")
        finally:
            writer.close()
            if upstream:
                upstream.close()


class Filter:
    """Decides every request of every page, frame and worker at Chromium's
    browser target. That includes what a page sends while it unloads, which
    Playwright's own routing lets through unseen."""

    def __init__(self, session):
        self.session = session
        # The addresses of documents too large to take in.
        self.oversized = set()

    async def start(self):
        self.session.on("Fetch.requestPaused", self.decide)
        await self.session.send(
            "Fetch.enable",
            {
                "patterns": [
                    {"requestStage": "Request"},
                    # Documents, and the scripts that workers start from.
                    *(
                        {"resourceType": kind, "requestStage": "Response"}
                        for kind in ("Document", "Script", "Other")
                    ),
                ]
            },
        )

    async def send(self, method, event, **params):
        await self.session.send(method, {"requestId": event["requestId"], **params})

    async def refuse(self, event):
        await self.send("Fetch.failRequest", event, errorReason="BlockedByClient")

    async def decide(self, event):
        from playwright.async_api import Error

        try:
            if "responseStatusCode" in event:
                await self.respond(event)
            elif "responseErrorReason" in event or allowed(event):
                await self.send("Fetch.continueRequest", event)
            else:
                await self.refuse(event)
        except Exception:
            # A request left paused is never sent. End it, so that its page
            # doesn't wait for it; it may already be gone with its page.
            try:
                await self.refuse(event)
            except Error:
                pass

    async def respond(self, event):
        status = event["responseStatusCode"]
        headers = event.get("responseHeaders", [])
        values = {item["name"].lower(): item["value"] for item in headers}
        # Chromium shows any other 3xx answer as a page.
        if status in REDIRECTS and values.get("location"):
            await self.send("Fetch.continueRequest", event)
            return
        # The document inside would bring its own headers, without the policy.
        # Chromium picks one type from all a response lists, in any case.
        if any(
            "application/signed-exchange" in item["value"].lower()
            for item in headers
            if item["name"].lower() == "content-type"
        ):
            await self.refuse(event)
            return
        policy = {"name": "Content-Security-Policy", "value": POLICY}
        # Chromium takes a status back only with a phrase for it, and has none
        # of its own for many codes. HTTP/2 sends none.
        answer = {
            "responseCode": status,
            "responsePhrase": event.get("responseStatusText") or "Unknown",
        }
        if event.get("resourceType") != "Document":
            # A worker takes its policy from its script's headers.
            await self.send(
                "Fetch.continueResponse",
                event,
                **answer,
                responseHeaders=[*headers, policy],
            )
            return
        # Chromium has read a document's headers by now, so a policy takes
        # hold only if the response is given to it again, body and all.
        body = await self.body(event)
        if body is None:
            self.oversized.add(event["request"]["url"])
            await self.refuse(event)
            return
        stale = ("content-encoding", "content-length", "transfer-encoding")
        await self.send(
            "Fetch.fulfillRequest",
            event,
            **answer,
            responseHeaders=[
                *(item for item in headers if item["name"].lower() not in stale),
                policy,
            ],
            body=base64.b64encode(body).decode(),
        )

    async def body(self, event):
        """The response's body, or None if it is over the limit."""
        taken = await self.session.send(
            "Fetch.takeResponseBodyAsStream", {"requestId": event["requestId"]}
        )
        handle, data = taken["stream"], bytearray()
        try:
            while True:
                chunk = await self.session.send(
                    "IO.read", {"handle": handle, "size": 1 << 20}
                )
                data += (
                    base64.b64decode(chunk["data"])
                    if chunk.get("base64Encoded")
                    else chunk["data"].encode()
                )
                if len(data) > DOCUMENT_BYTES:
                    return None
                if chunk["eof"]:
                    return bytes(data)
        finally:
            await self.session.send("IO.close", {"handle": handle})


class Tab:
    """What a tab's main frame shows and where it is going, from the page's own
    DevTools events. A page can move itself once it has answered, so what was
    asked for doesn't say what there is to read."""

    def __init__(self, session):
        self.session = session
        # Each document's answer, by the ID of the load that brought it.
        self.answers = {}
        # Documents asked for and neither shown nor dropped yet: the frame each
        # is for, by request ID.
        self.asked = {}
        # The main frame as it last navigated.
        self.shown = None

    async def watch(self):
        self.session.on("Network.requestWillBeSent", self.ask)
        self.session.on("Network.responseReceived", self.hear)
        self.session.on("Network.loadingFailed", self.fail)
        self.session.on("Page.frameNavigated", self.show)
        self.session.on("Page.frameStoppedLoading", self.stop)
        await self.session.send("Page.enable")
        # No response body is kept for this session.
        await self.session.send(
            "Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0}
        )

    def ask(self, event):
        if event.get("type") == "Document":
            self.asked[event["requestId"]] = event.get("frameId")

    def hear(self, event):
        if event.get("type") == "Document":
            self.answers[event["loaderId"]] = event["response"]

    def fail(self, event):
        self.asked.pop(event["requestId"], None)

    def show(self, event):
        frame = event["frame"]
        if not frame.get("parentId"):
            self.shown = frame
            self.asked.pop(frame["loaderId"], None)

    def stop(self, event):
        for request, frame in list(self.asked.items()):
            if frame == event["frameId"]:
                del self.asked[request]

    def moving(self):
        """Whether the main frame has set off for another document."""
        return self.shown is not None and self.shown["id"] in self.asked.values()

    async def arrive(self):
        """Wait until the frame shows where it was going, or gives it up."""
        while self.moving():
            await asyncio.sleep(0.05)


def allowed(event):
    """Whether this request may be sent."""
    request = event["request"]
    headers = {name.lower(): value for name, value in request["headers"].items()}
    return (
        request["method"] in METHODS
        and event.get("resourceType") not in SKIPPED
        # A service worker would outlive its page's checks.
        and "service-worker" not in headers
        # A web bundle's documents bring their own headers, without the policy.
        and "application/webbundle" not in headers.get("accept", "")
    )


def endpoint(url):
    """The host and port a web address names."""
    parts = urlsplit(url)
    return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def public_url(url):
    """Remove authority userinfo even from malformed URLs returned on errors."""
    if url is None:
        return None
    url = url.lstrip("".join(chr(n) for n in range(33)))
    authority = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*://|//)([^/?#]*)", url)
    if authority:
        host = authority[2].rsplit("@", 1)[-1]
        return authority[1] + host + url[authority.end():]
    # An unrecognized address with an @ may contain userinfo.
    return "" if "@" in url else url


def public_detail(detail):
    """Playwright errors can include the address of a failed navigation."""
    if detail is None:
        return None
    return re.sub(
        r"[a-zA-Z][a-zA-Z0-9+.-]*://[^/?#\s]*",
        lambda match: public_url(match[0]),
        detail,
    )


def empty_page(tool, url, error=None, detail=None):
    page = {
        "url": public_url(url),
        "ok": error is None,
        "error": error,
        "detail": public_detail(detail),
        "status": None,
        "final_url": None,
    }
    if tool == "run_script":
        return {**page, "value": None}
    return {
        **page,
        "title": None,
        "text": None,
        "links": [],
        "meta": {},
        "jsonld": [],
        "truncated": False,
    }


def as_json(value):
    """The value as a reply can carry it, and its size in bytes. A page or a
    script can return a number that JSON can't hold, which raises, and half of
    a surrogate pair in any string, which UTF-8 can't and which is replaced."""
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    data = text.encode()
    return json.loads(data), len(data)


def read_fields(found):
    """Hold what was read from the page to the result's shape: its markup can
    hide the document's own properties behind elements of the same name."""
    return {
        "title": str(found.get("title") or ""),
        "text": str(found.get("text") or ""),
        "links": [
            {"url": public_url(str(item.get("url"))), "text": str(item.get("text") or "")}
            for item in found.get("links") or []
            if isinstance(item, dict)
        ],
        "meta": {str(k): str(v) for k, v in dict(found.get("meta") or {}).items()},
        "jsonld": list(found.get("jsonld") or []),
        "truncated": bool(found.get("truncated")),
    }


def fit(fields):
    """Cut what was read until it fits a page's cap: links first, then JSON-LD,
    then text, and meta tags last. Each keeps as much of its start as fits."""

    def size(value):
        return len(json.dumps(value, ensure_ascii=False).encode())

    for name in ("links", "jsonld", "text", "meta"):
        if size(fields) <= PAGE_BYTES:
            break
        whole = fields[name]

        def keeping(count):
            part = whole[:count] if name != "meta" else dict([*whole.items()][:count])
            return {**fields, name: part, "truncated": True}

        # The first count that is too long, less one.
        count = bisect.bisect_right(
            range(len(whole) + 1), PAGE_BYTES, key=lambda n: size(keeping(n))
        )
        fields = keeping(max(count - 1, 0))
    return fields


async def evaluate(session, target, script, arg=None):
    """Run a function in the page, in the world `target` names, and return its
    value, or TOO_LARGE. No more than PAGE_BYTES of a script's text leaves the
    page. READ_PAGE cuts what it takes itself, and `fit` then cuts it down."""
    limit = READ_CHARS if script is READ_PAGE else PAGE_BYTES
    reply = await session.send(
        "Runtime.callFunctionOn",
        {
            "functionDeclaration": CALL.replace(
                "__SCRIPT__", script.strip().rstrip(";")
            ),
            "arguments": [{"value": arg}, {"value": limit}],
            "awaitPromise": True,
            "returnByValue": True,
            "userGesture": True,
            **target,
        },
    )
    if details := reply.get("exceptionDetails"):
        thrown = details.get("exception", {})
        raise ScriptError(thrown.get("description") or details.get("text", ""))
    text = reply["result"].get("value")
    if text == "L":
        return TOO_LARGE
    if not isinstance(text, str) or not text.startswith("V"):
        raise ScriptError(text[1:] if isinstance(text, str) else "")
    return json.loads(text[1:])


async def unless(ended, step):
    """Await `step` unless `ended` is done first: a DevTools session never
    answers for a page whose process has ended, as when memory ran out."""
    task = asyncio.ensure_future(step)
    try:
        await asyncio.wait([task, ended], return_when=asyncio.FIRST_COMPLETED)
    finally:
        task.cancel()  # Which does nothing to a finished one.
    if ended.done():
        raise ScriptError("The page's process ended.")
    return task.result()


async def page_world(session):
    """The page's own JavaScript world."""
    reply = await session.send("Runtime.evaluate", {"expression": "this"})
    return {"objectId": reply["result"]["objectId"]}


async def isolated_world(session):
    """A world with the page's DOM and none of its JavaScript."""
    tree = await session.send("Page.getFrameTree")
    world = await session.send(
        "Page.createIsolatedWorld",
        {"frameId": tree["frameTree"]["frame"]["id"], "worldName": "orcheo"},
    )
    reply = await session.send(
        "Runtime.evaluate",
        {"expression": "this", "contextId": world["executionContextId"]},
    )
    # Named by an object of it, which no other document can have, as the
    # number of a world in another process could.
    return {"objectId": reply["result"]["objectId"]}


class Browser:
    def __init__(self, gate):
        self.gate = gate
        self.playwright = None
        self.browser = None
        self.filter = None
        self.sandboxed = False

    async def start(self):
        """Start Chromium, unless it is running, within START_SECONDS."""
        if self.browser and self.browser.is_connected():
            return
        await asyncio.wait_for(self.open(), START_SECONDS)

    async def open(self):
        from playwright.async_api import Error, async_playwright

        await self.gate.start()
        if self.playwright is None:
            self.playwright = await async_playwright().start()
        # Chromium's own sandbox makes namespaces inside bubblewrap's, which a
        # host can refuse. bubblewrap still confines the server without it.
        try:
            await self.launch(True)
        except Error as exc:
            # A slow start, or a process that died, says nothing of the host:
            # this call fails and the next one tries with the sandbox again.
            if not any(refusal in str(exc) for refusal in REFUSED_SANDBOX):
                raise
            await self.launch(False)

    async def launch(self, sandboxed):
        browser = await self.playwright.chromium.launch(
            chromium_sandbox=sandboxed,
            # Chromium skips a proxy for loopback unless told otherwise.
            proxy={
                "server": f"http://127.0.0.1:{self.gate.port}",
                "bypass": "<-loopback>",
            },
            args=FLAGS,
            # Giving up on the wait in start() doesn't reach the process: this
            # has Playwright end one that hangs as it starts.
            timeout=START_SECONDS * 1000,
        )
        try:
            # A sandbox can also fail only when a page's process starts.
            await (await browser.new_page()).close()
            # Nothing is opened unless the filter is in place.
            watcher = Filter(await browser.new_browser_cdp_session())
            await watcher.start()
        except BaseException:
            await browser.close()
            raise
        self.browser, self.filter, self.sandboxed = browser, watcher, sandboxed

    async def close(self):
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()

    def blame(self, url, error, detail):
        """The failure of an address the browser couldn't load, naming what of
        this server's refused it, if anything did."""
        if endpoint(url) in self.gate.refused:
            return "blocked_address", None
        if urldefrag(url).url in self.filter.oversized:
            return "page_too_large", None
        return error, detail

    def judge(self, seen):
        """Why the document a tab shows isn't a site's answer to read, as the
        arguments of Unreadable, or None if it is one."""
        frame = seen.shown
        answer = seen.answers.get(frame["loaderId"])
        # Chromium's own error page keeps the address it couldn't show apart.
        unreachable = frame.get("unreachableUrl")
        address = unreachable or frame["url"]
        marked = answer is not None and any(
            name.lower() == MARK and value == self.gate.mark
            for name, value in answer["headers"].items()
        )
        if answer and not marked and answer["status"] >= 400:
            return f"http_{answer['status']}", None, answer["status"], address
        if unreachable or marked:
            detail = "The address couldn't be reached."
        elif urlsplit(address).scheme not in ("http", "https"):
            detail = "The page left for one that no site sent."
        elif answer is None:
            detail = "No answer was seen for the page."
        else:
            return None
        return *self.blame(address, "navigation_failed", detail), None, None

    async def visit(self, tool, url, arguments):
        from playwright.async_api import Error, TimeoutError

        try:
            parts = urlsplit(url)
            host, _ = endpoint(url)  # Raises for a port that isn't a number.
        except ValueError:
            return empty_page(tool, url, "invalid_url")
        if parts.scheme not in ("http", "https") or not host or "@" in parts.netloc:
            return empty_page(tool, url, "invalid_url")
        try:
            await self.gate.resolve(*endpoint(url))
        except Refused:
            return empty_page(tool, url, "blocked_address")
        except OSError:
            return empty_page(tool, url, "navigation_failed", "The name doesn't resolve.")
        context = await self.browser.new_context(**CONTEXT)
        await context.add_init_script(REFETCH)
        page = empty_page(tool, url)
        navigations = [url]
        stage = "navigation_failed"
        seen = None

        def answered(status, address):
            page["status"] = status
            page["final_url"] = address and public_url(address)[:URL_CHARS]

        def fail(error, detail=None):
            return {
                **empty_page(tool, url, error, detail),
                "status": page["status"],
                "final_url": page["final_url"],
            }

        def stopped(error, detail=None):
            """A page that stopped short of being read. What is wrong with the
            document it shows comes first, and then what refused the address it
            was going to."""
            if seen and seen.shown and (wrong := self.judge(seen)):
                error, detail, *shown = wrong
                answered(*shown)
            elif page["status"] is None:
                error, detail = self.blame(navigations[-1], error, detail)
            return fail(error, detail)

        try:
            tab = await context.new_page()
            crashed = asyncio.get_running_loop().create_future()
            tab.once("crash", lambda _: crashed.done() or crashed.set_result(None))
            tab.on(
                "request",
                lambda request: navigations.append(request.url)
                if request.is_navigation_request() and request.frame == tab.main_frame
                else None,
            )
            seen = Tab(await context.new_cdp_session(tab))
            await seen.watch()
            response = await tab.goto(url, wait_until="domcontentloaded", timeout=20000)
            # The address asked for has to answer. What the page shows after
            # that is judged when it is read.
            if response and response.headers.get(MARK) == self.gate.mark:
                detail = "The address couldn't be reached."
                return fail(*self.blame(response.url, "navigation_failed", detail))
            if response and response.status >= 400:
                answered(response.status, response.url)
                return fail(f"http_{response.status}")

            async def read():
                """Let the page settle, judge the document it then shows and
                read that one, starting over if the page moves first."""
                nonlocal stage
                for _ in range(MOVES):
                    stage = "navigation_failed"
                    settling = seen.shown["loaderId"]
                    await tab.wait_for_load_state("domcontentloaded", timeout=20000)
                    try:
                        await tab.wait_for_load_state("networkidle", timeout=5000)
                    except TimeoutError:
                        pass  # Some pages never stop asking for more.
                    if selector := arguments.get("wait_for"):
                        stage = "selector_not_found"
                        await tab.wait_for_selector(
                            selector, state="attached", timeout=10000
                        )
                    if seen.moving():
                        try:
                            await asyncio.wait_for(seen.arrive(), ARRIVAL_SECONDS)
                        except asyncio.TimeoutError:
                            detail = "The page left for an address that didn't answer."
                            raise Unreadable("timeout", detail, None, None) from None
                        continue
                    loader = seen.shown["loaderId"]
                    if loader != settling:
                        continue  # It moved as it was waited for: settle anew.
                    stage = "script_failed"
                    ran = False
                    try:
                        # A world is one document's: what runs in it reads that
                        # document or fails.
                        if tool == "run_script":
                            world = await page_world(seen.session)
                        else:
                            world = await isolated_world(seen.session)
                        if seen.shown["loaderId"] != loader:
                            continue
                        if wrong := self.judge(seen):
                            raise Unreadable(*wrong)
                        answered(seen.answers[loader]["status"], tab.url)
                        ran = tool == "run_script"
                        found = await evaluate(
                            seen.session,
                            world,
                            arguments["script"] if tool == "run_script" else READ_PAGE,
                            arguments.get("arg") if tool == "run_script" else None,
                        )
                    except (Error, ScriptError):
                        # A move that cuts this short is heard of only after
                        # it has, so ask once more before looking. A script
                        # isn't run a second time.
                        await seen.session.send("Page.getFrameTree")
                        if not ran and seen.shown["loaderId"] != loader:
                            continue
                        raise
                    if seen.shown["loaderId"] == loader:
                        # A script or the page may have renamed the address.
                        answered(page["status"], tab.url)
                    return found
                detail = "The page kept moving elsewhere."
                raise Unreadable("navigation_failed", detail, None, None)

            found = await unless(crashed, read())
            if found is TOO_LARGE:
                return fail("result_too_large")
            if tool == "run_script":
                page["value"], size = as_json(found)
                return page if size <= PAGE_BYTES else fail("result_too_large")
            fields, _ = as_json(read_fields(found))
            page.update(fit(fields))
            return page
        except Unreadable as exc:
            error, detail, *shown = exc.args
            answered(*shown)
            return fail(error, detail)
        except TimeoutError:
            return stopped(stage if stage == "selector_not_found" else "timeout")
        except (Error, ScriptError) as exc:
            return stopped(stage, str(exc).partition("\n")[0][:300])
        except (AttributeError, TypeError, ValueError, RecursionError):
            return fail("script_failed", "The page or script returned a value that isn't JSON.")
        finally:
            try:
                await asyncio.wait_for(context.close(), 5)
            except (Error, asyncio.TimeoutError):
                pass

    async def call(self, tool, arguments):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CALL_SECONDS
        await self.start()
        urls = arguments["urls"]
        slots = asyncio.Semaphore(CONCURRENCY)

        async def one(url):
            async with slots:
                try:
                    return await asyncio.wait_for(
                        self.visit(tool, url, arguments), PAGE_SECONDS
                    )
                except asyncio.TimeoutError:
                    return empty_page(tool, url, "timeout")

        tasks = [asyncio.create_task(one(url)) for url in urls]
        done, pending = await asyncio.wait(tasks, timeout=deadline - loop.time())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        pages, total = [], 0
        for url, task in zip(urls, tasks):
            if task not in done:
                page = empty_page(tool, url, "deadline")
            elif task.exception():
                page = empty_page(tool, url, "navigation_failed")
            else:
                page = task.result()
            try:
                # As deep as the reply holds it, which JSON also limits.
                wrapped, size = as_json([[[[page]]]])
                page = wrapped[0][0][0][0]
            except (ValueError, RecursionError):
                detail = "The result can't be sent as JSON."
                page, size = as_json(empty_page(tool, url, "script_failed", detail))
            if total + size > RESULT_BYTES:
                page = as_json(empty_page(tool, url, "result_too_large"))[0]
            else:
                total += size
            pages.append(page)
        return {"pages": pages}


def manifest():
    return json.loads(files("orcheo").joinpath("manifests/browser.json").read_bytes())


def tool_list(package):
    return [
        {
            "name": name,
            "description": contract["summary"],
            "inputSchema": contract["arguments"],
            "outputSchema": contract["result"],
            "annotations": {"readOnlyHint": contract["effect"] == "read"},
        }
        for name, contract in package["tools"].items()
    ]


async def answer(browser, package, method, params):
    """The result for one request, or None for an unknown method."""
    if method == "initialize":
        return {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "browser", "version": package["version"]},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tool_list(package)}
    if method != "tools/call":
        return None
    contract = package["tools"].get(params.get("name"))
    arguments = params.get("arguments")
    if contract and Draft202012Validator(contract["arguments"]).is_valid(arguments):
        try:
            result = await browser.call(params["name"], arguments)
            return {"content": [], "structuredContent": result, "isError": False}
        except Exception:
            # Most likely Chromium didn't start. The reply carries no detail.
            pass
    return {"content": [{"type": "text", "text": "Failed."}], "isError": True}


async def serve():
    package = manifest()
    allow = [item for item in os.environ.get(ALLOW, "").split(",") if item]
    browser = Browser(Gate(allow))
    loop = asyncio.get_running_loop()
    try:
        while line := await loop.run_in_executor(None, sys.stdin.buffer.readline):
            message = json.loads(line)
            if "id" not in message:
                continue
            result = await answer(
                browser, package, message.get("method"), message.get("params") or {}
            )
            reply = {"jsonrpc": "2.0", "id": message["id"]}
            if result is None:
                reply["error"] = {"code": -32601, "message": "Method not found"}
            else:
                reply["result"] = result
            sys.stdout.buffer.write(
                json.dumps(reply, ensure_ascii=False).encode() + b"\n"
            )
            sys.stdout.buffer.flush()
    finally:
        await browser.close()


async def probe():
    """For `orcheo doctor`: start Chromium as a run would and say how it went."""
    browser = Browser(Gate())
    try:
        await browser.start()
        return 0 if browser.sandboxed else UNSANDBOXED
    except Exception:
        return 1
    finally:
        await browser.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        sys.exit(asyncio.run(probe()))
    asyncio.run(serve())
