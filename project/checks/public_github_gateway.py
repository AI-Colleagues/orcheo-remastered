"""A read-only, scoped synthetic credential gateway for upstream public data.

Used for the credential-free Linux curation drill. It forwards no credential
to GitHub, serves exactly one freshly fetched public release and two controlled
failure cases, and records only requested route names.
"""

import argparse
import hmac
import json
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--repository", default="github/github-mcp-server")
    parser.add_argument("--port", type=int, default=58443)
    args = parser.parse_args()
    release = json.loads(args.release.read_text())
    empty = {**release, "tag_name": "v0.0.0-no-notes", "body": None}

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth, "Bearer orcheo-public-api-probe"):
                value, code = {"message": "Bad credentials"}, 401
            elif self.path == f"/api/v3/repos/{args.repository}/releases/latest":
                value, code = release, 200
            elif (
                self.path
                == "/api/v3/repos/github/orcheo-empty-notes-probe/releases/latest"
            ):
                value, code = empty, 200
            else:
                value, code = {"message": "Not Found"}, 404
            with args.log.open("a") as log:
                log.write(json.dumps({"path": self.path, "status": code}) + "\n")
            body = json.dumps(value).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", args.port), Gateway) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.cert, args.key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
