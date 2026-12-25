"""The bundled `browser` MCP server: headless Chromium over stdio.

The worker starts it for a run that calls a browser tool, and Chromium starts
on the first call. The tools read public web pages. Each page gets a fresh
anonymous context, sends only GET, HEAD and OPTIONS requests, and reaches the
network only through a proxy in this process, which refuses every address
that isn't public. Pages are untrusted: a page that fails is returned as data,
so that one bad address doesn't fail a run.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import sys
from importlib.resources import files
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from .bundled import UNSANDBOXED
from .mcp import PROTOCOL

# Orcheo waits 120 seconds for a reply, so a call settles what it has first.
CALL_SECONDS = 100
PAGE_SECONDS = 60
CONCURRENCY = 3
# A result must fit Orcheo's 2 MiB limit on one message.
PAGE_BYTES = 500_000
RESULT_BYTES = 1_500_000
METHODS = {"GET", "HEAD", "OPTIONS"}
PORTS = {80, 443}
SKIPPED = {"image", "media", "font"}
NAT64 = ipaddress.ip_network("64:ff9b::/96")
# For tests only: host:port pairs that skip the address and port checks. The
# worker builds this process's environment itself, so neither a recipe nor a
# workspace's settings can set it.
ALLOW = "ORCHEO_BROWSER_TEST_ALLOW"

READ_PAGE = r"""
() => {
  const clean = (value, size) => (value || '').replace(/\s+/g, ' ').trim().slice(0, size);
  const full = (document.body ? document.body.innerText : '').trim();
  let truncated = full.length > 50000;
  const links = [];
  const seen = new Set();
  for (const anchor of document.querySelectorAll('a[href]')) {
    const url = anchor.href;
    if (typeof url !== 'string' || !/^https?:/.test(url) || seen.has(url)) continue;
    if (links.length >= 300) { truncated = true; break; }
    seen.add(url);
    links.push({url: url.slice(0, 2000), text: clean(anchor.innerText, 200)});
  }
  const meta = {};
  for (const element of document.querySelectorAll('meta[content]')) {
    const key = element.getAttribute('property') || element.getAttribute('name');
    if (!key || !/^(description$|og:|twitter:|article:)/.test(key)) continue;
    if (Object.keys(meta).length >= 50 || key in meta) continue;
    meta[key] = element.getAttribute('content').slice(0, 2000);
  }
  const jsonld = [];
  let size = 0;
  for (const element of document.querySelectorAll('script[type="application/ld+json"]')) {
    size += element.textContent.length;
    if (size > 100000) { truncated = true; break; }
    try { jsonld.push(JSON.parse(element.textContent)); } catch (error) {}
  }
  return {title: document.title.slice(0, 500), text: full.slice(0, 50000),
          links, meta, jsonld, truncated};
}
"""


class Refused(Exception):
    """An address the browser must not reach."""


def is_public(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        # An IPv6 address can carry the IPv4 address that traffic reaches.
        embedded = ip.ipv4_mapped or ip.sixtofour
        if ip.teredo:
            embedded = ip.teredo[1]
        if ip in NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        ip = embedded or ip
    return ip.is_global and not ip.is_multicast


async def pipe(source, sink):
    try:
        while block := await source.read(65536):
            sink.write(block)
            await sink.drain()
    except OSError:
        pass
    finally:
        sink.close()


class Gate:
    """The HTTP proxy that all of the browser's traffic goes through. It
    resolves each name itself and connects to the address it checked, so a
    name can't resolve to something else in between."""

    def __init__(self, allow=()):
        self.allow = set(allow)
        self.refused = set()
        self.server = None
        self.port = None

    async def resolve(self, host, port):
        if f"{host}:{port}" in self.allow:
            return host
        if host and port in PORTS:
            try:
                found = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
            except UnicodeError:
                raise OSError("unresolvable") from None
            addresses = [item[4][0] for item in found]
            if addresses and all(is_public(address) for address in addresses):
                return addresses[0]
        self.refused.add((host, port))
        raise Refused

    async def start(self):
        if self.server is None:
            self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
            self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, reader, writer):
        upstream = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            line, _, headers = head.partition(b"\r\n")
            method, target, version = line.split(b" ")
            tunnel = method == b"CONNECT"
            parts = urlsplit(("//" if tunnel else "") + target.decode("ascii"))
            if not tunnel and parts.scheme != "http":
                raise ValueError
            port = parts.port or 80
            address = await self.resolve(parts.hostname, port)
            incoming, upstream = await asyncio.wait_for(
                asyncio.open_connection(address, port), 15
            )
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                kept = [
                    header
                    for header in headers.split(b"\r\n")
                    if header
                    and not header.lower().startswith((b"connection:", b"proxy-"))
                ]
                # One request per connection: the next may name another host.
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
            await asyncio.gather(pipe(reader, upstream), pipe(incoming, writer))
        except Refused:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        except (
            OSError,
            ValueError,
            asyncio.TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        finally:
            writer.close()
            if upstream:
                upstream.close()


async def filter_request(route):
    request = route.request
    if request.method not in METHODS or request.resource_type in SKIPPED:
        await route.abort()
    else:
        await route.continue_()


async def refuse_socket(socket_route):
    await socket_route.close()


def endpoint(url):
    """The host and port a web address names."""
    parts = urlsplit(url)
    return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def empty_page(tool, url, error=None, detail=None):
    page = {
        "url": url,
        "ok": error is None,
        "error": error,
        "detail": detail,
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
    """The value as JSON carries it, and its size. A script or a page can
    return numbers and strings that JSON can't hold."""
    data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    return json.loads(data), len(data)


def read_fields(found):
    """Hold what the page's own script world returned to the result's shape:
    a page can replace the functions that collect it."""
    return {
        "title": str(found.get("title") or ""),
        "text": str(found.get("text") or ""),
        "links": [
            {"url": str(item.get("url")), "text": str(item.get("text") or "")}
            for item in found.get("links") or []
            if isinstance(item, dict)
        ],
        "meta": {str(k): str(v) for k, v in dict(found.get("meta") or {}).items()},
        "jsonld": list(found.get("jsonld") or []),
        "truncated": bool(found.get("truncated")),
    }


class Browser:
    def __init__(self, gate):
        self.gate = gate
        self.playwright = None
        self.browser = None
        self.sandboxed = False

    async def start(self):
        if self.browser and self.browser.is_connected():
            return
        from playwright.async_api import Error, async_playwright

        await self.gate.start()
        if self.playwright is None:
            self.playwright = await async_playwright().start()
        # Chromium's own sandbox makes namespaces inside bubblewrap's, which a
        # host can refuse. bubblewrap still confines the server without it.
        try:
            self.browser, self.sandboxed = await self.launch(True), True
        except Error:
            self.browser, self.sandboxed = await self.launch(False), False

    async def launch(self, sandboxed):
        from playwright.async_api import Error

        browser = await self.playwright.chromium.launch(
            chromium_sandbox=sandboxed,
            # Chromium skips a proxy for loopback unless told otherwise.
            proxy={
                "server": f"http://127.0.0.1:{self.gate.port}",
                "bypass": "<-loopback>",
            },
            # Neither QUIC nor WebRTC would go through the proxy, and the
            # request filter can't see what a shared worker or fetchLater
            # sends, so both are off.
            args=[
                "--disable-shared-workers",
                "--disable-blink-features=FetchLaterAPI",
                "--disable-quic",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            ],
        )
        try:
            # A sandbox can also fail only when a page's process starts.
            await (await browser.new_page()).close()
        except Error:
            await browser.close()
            raise
        return browser

    async def close(self):
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()

    async def visit(self, tool, url, arguments):
        from playwright.async_api import Error, TimeoutError

        try:
            parts = urlsplit(url)
            host, _ = endpoint(url)  # Raises for a port that isn't a number.
        except ValueError:
            return empty_page(tool, url, "invalid_url")
        if parts.scheme not in ("http", "https") or not host or parts.username:
            return empty_page(tool, url, "invalid_url")
        try:
            await self.gate.resolve(*endpoint(url))
        except Refused:
            return empty_page(tool, url, "blocked_address")
        except OSError:
            return empty_page(tool, url, "navigation_failed", "The name doesn't resolve.")
        context = await self.browser.new_context(
            accept_downloads=False, service_workers="block"
        )
        page = empty_page(tool, url)
        navigations = [url]
        stage = "navigation_failed"

        def fail(error, detail=None):
            refused = endpoint(navigations[-1]) in self.gate.refused
            return {
                **empty_page(tool, url, "blocked_address" if refused else error, detail),
                "status": page["status"],
                "final_url": page["final_url"],
            }

        try:
            await context.route("**/*", filter_request)
            await context.route_web_socket(lambda _: True, refuse_socket)
            tab = await context.new_page()
            tab.on(
                "request",
                lambda request: navigations.append(request.url)
                if request.is_navigation_request() and request.frame == tab.main_frame
                else None,
            )
            response = await tab.goto(url, wait_until="domcontentloaded", timeout=20000)
            page["status"] = response.status if response else None
            page["final_url"] = tab.url
            if response and response.status >= 400:
                return fail(f"http_{response.status}")
            try:
                await tab.wait_for_load_state("networkidle", timeout=5000)
            except TimeoutError:
                pass  # Some pages never stop asking for more.
            if selector := arguments.get("wait_for"):
                stage = "selector_not_found"
                await tab.wait_for_selector(selector, state="attached", timeout=10000)
            stage = "script_failed"
            if tool == "run_script":
                found = await tab.evaluate(arguments["script"], arguments.get("arg"))
                page["value"], size = as_json(found)
            else:
                found = await tab.evaluate(READ_PAGE)
                fields, size = as_json(read_fields(found))
                page.update(fields)
            page["final_url"] = tab.url
            return page if size <= PAGE_BYTES else fail("result_too_large")
        except TimeoutError:
            return fail(stage if stage == "selector_not_found" else "timeout")
        except Error as exc:
            return fail(stage, str(exc).partition("\n")[0][:300])
        except (AttributeError, TypeError, ValueError, UnicodeError, RecursionError):
            return fail("script_failed", "The page or script returned a value that isn't JSON.")
        finally:
            try:
                await asyncio.wait_for(context.close(), 5)
            except (Error, asyncio.TimeoutError):
                pass

    async def call(self, tool, arguments):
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
        done, pending = await asyncio.wait(tasks, timeout=CALL_SECONDS)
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
            size = as_json(page)[1]
            if total + size > RESULT_BYTES:
                page = empty_page(tool, url, "result_too_large")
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
            "annotations": {"readOnlyHint": True},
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
