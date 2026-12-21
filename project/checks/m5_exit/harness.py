"""Long-running parts of the M5 exit run.

- A TLS-terminating proxy on https://localhost:8443 in front of the API's
  loopback port. It passes bytes through unchanged, Host header included,
  as a reverse proxy at the root of its own hostname does.
- The synthetic remote MCP server, acting as its own OAuth authorization
  server, at http://127.0.0.1:9300/mcp.
- A loopback control endpoint at http://127.0.0.1:9301 to read what the
  synthetic server received and to change its issue tool.
"""

import asyncio
import json
import os
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from remote_server import RemoteServer  # noqa: E402

RUN = Path(os.environ["ORCHEO_M5_RUN"]).resolve()
API = ("127.0.0.1", 8745)
connections = {"proxied": 0}
issued = set()


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, ssl.SSLError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def handle(reader, writer):
    connections["proxied"] += 1
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(*API)
    except OSError:
        writer.close()
        return
    await asyncio.gather(pipe(reader, upstream_writer), pipe(upstream_reader, writer))


async def proxy():
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(RUN / "tls" / "server.pem", RUN / "tls" / "server.key")
    server = await asyncio.start_server(handle, "127.0.0.1", 8443, ssl=context)
    async with server:
        await server.serve_forever()


def control(remote):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body):
            data = json.dumps(body, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            methods = {}
            for request in remote.mcp_requests():
                method = (request.get("body") or {}).get("method") or request["method"]
                methods[method] = methods.get(method, 0) + 1
            self.reply(
                {
                    "calls": remote.calls,
                    "issues": remote.issues,
                    "mcpRequests": methods,
                    "clients": sorted(remote.clients),
                    "authorizations": [
                        request["path"].split("?")[0]
                        for request in remote.requests
                        if request["path"].startswith("/as/")
                    ],
                    "proxiedConnections": connections["proxied"],
                }
            )

        def do_POST(self):
            if self.path == "/scan":
                # Whether any token the provider issued appears in the text.
                text = self.rfile.read(int(self.headers["Content-Length"])).decode()
                found = sum(1 for value in issued if value in text)
                return self.reply({"tokensIssued": len(issued), "found": found})
            # The provider adds a required argument to its issue tool.
            remote.change(
                "create_issue",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "team": {"$ref": "#/$defs/name"},
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["team", "title", "description"],
                    "$defs": {"name": {"type": "string", "minLength": 1}},
                },
            )
            self.reply({"changed": "create_issue"})

    server = ThreadingHTTPServer(("127.0.0.1", 9301), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    remote = RemoteServer(mode="modern", auth="oauth", port=9300)
    remote.metadata_document = True
    issue = remote.issue

    def record(*args):
        tokens = issue(*args)
        issued.update((tokens["access_token"], tokens["refresh_token"]))
        return tokens

    remote.issue = record
    remote.__enter__()
    control(remote)
    print(json.dumps({"proxy": "https://localhost:8443", "remote": remote.url, "control": "http://127.0.0.1:9301"}), flush=True)
    asyncio.run(proxy())


if __name__ == "__main__":
    main()
