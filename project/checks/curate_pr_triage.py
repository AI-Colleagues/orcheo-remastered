"""Probe the pinned GitHub MCP PR contracts against a loopback GitHub API.

Run with --archive pointing to an official 2.4.1 release archive. Optional
--samples supplies public REST responses named pr.json, checks.json,
reviews.json and status.json. Without it, the probe exercises pagination
with synthetic data. No GitHub credential is needed.
"""

import argparse
import hashlib
import json
import shutil
import tarfile
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from orcheo.mcp import StdioSession, fingerprint
from orcheo.catalog import Catalog
from orcheo.runtime import check_result

ARCHIVES = {
    "1828c3ceeca346ef8c27646b05266bb1a66748660b0c145203d38a7599812f70",
    "dda9898e823dacf2da849406ca33387cf60636a2d93cff1dd85514620daa88dd",
    "0cfa5ad51b4351c33d4f8ffd81a7216a08dc30833af578d25d5df1bb8c662c17",
}
FINGERPRINTS = {
    "list_pull_requests": "e79773d1070f2cef63d7876144248fb34383afc0cc0bb03cbd39e0914491eb1d",
    "pull_request_read": "fd55e82c9fd5012250e5eb0eb087345aa8389c3d8b65dc68c36c4fc6a2724855",
}
PAGE_SIZE = 100


def collect_pages(fetch, key=None):
    """Require complete, stable pages with unique IDs before using results."""
    items, ids, total = [], set(), None
    for page in range(1, 101):
        response = fetch(page)
        if key:
            count = response["total_count"]
            if total is not None and count != total:
                raise ValueError("Result count changed during pagination")
            total = count
            response = response[key]
        if not isinstance(response, list) or len(response) > PAGE_SIZE:
            raise ValueError("Invalid page")
        for item in response:
            if item["id"] in ids:
                raise ValueError("Repeated result during pagination")
            ids.add(item["id"])
            items.append(item)
        if len(response) < PAGE_SIZE:
            if total is not None and len(items) != total:
                raise ValueError("Incomplete result")
            return items
    raise ValueError("Pagination limit reached")


def samples(directory):
    if directory:
        return {
            name: json.loads((directory / (name + ".json")).read_text())
            for name in ("pr", "checks", "reviews", "status")
        }
    sha = "a" * 40
    return {
        "pr": {"number": 7, "title": "Synthetic PR", "head": {"sha": sha}},
        "checks": {
            "total_count": 101,
            "check_runs": [
                {
                    "id": n,
                    "name": f"check-{n}",
                    "head_sha": sha,
                    "status": "completed",
                    "conclusion": "success",
                }
                for n in range(1, 102)
            ],
        },
        "reviews": [
            {
                "id": n,
                "state": "APPROVED",
                "user": {"id": n},
                "submitted_at": "2026-01-01T00:00:00Z",
            }
            for n in range(1, 102)
        ],
        "status": {
            "sha": sha,
            "state": "failure",
            "total_count": 31,
            "statuses": [{"context": f"ci-{n}", "state": "success"} for n in range(30)],
        },
    }


def probe(archive, directory=None):
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    if checksum not in ARCHIVES:
        raise ValueError("Unrecognized GitHub MCP release archive")
    data = samples(directory)
    paths = []

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            page = int(query.get("page", ["1"])[0])
            size = int(query.get("per_page", [str(PAGE_SIZE)])[0])
            start = (page - 1) * size
            path = url.path
            paths.append(self.path)
            if path.endswith("/check-runs"):
                result = {
                    "total_count": len(data["checks"]["check_runs"]),
                    "check_runs": data["checks"]["check_runs"][start : start + size],
                }
            elif path.endswith("/reviews"):
                result = data["reviews"][start : start + size]
            elif path.endswith("/status"):
                result = data["status"]
            elif "/pulls/" in path:
                result = data["pr"]
            elif path.endswith("/pulls"):
                result = (
                    [data["pr"]] if page == 1 and not data.get("emptyPulls") else []
                )
            else:
                self.send_error(404)
                return
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with tempfile.TemporaryDirectory(prefix="orcheo-m7-") as tmp:
        binary = Path(tmp) / "github-mcp-server"
        with tarfile.open(archive, "r:gz") as tar:
            member = tar.getmember("github-mcp-server")
            if not member.isfile():
                raise ValueError("Invalid server archive")
            with tar.extractfile(member) as source, binary.open("wb") as target:
                shutil.copyfileobj(source, target)
        binary.chmod(0o700)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": tmp,
            "GITHUB_PERSONAL_ACCESS_TOKEN": "synthetic-loopback-only",
        }
        session = None
        try:
            session = StdioSession(
                [
                    str(binary),
                    "stdio",
                    "--read-only",
                    "--tools",
                    "pull_request_read,list_pull_requests",
                    "--gh-host",
                    f"http://127.0.0.1:{server.server_port}",
                ],
                env,
            )
            session.verify({})
            observed = {
                name: fingerprint(tool) for name, tool in session.schemas.items()
            }
            if observed != FINGERPRINTS:
                raise ValueError("Upstream tool contracts changed")

            def call(name, args):
                reply = session.request("tools/call", {"name": name, "arguments": args})
                if reply.get("isError") or len(reply.get("content", [])) != 1:
                    raise ValueError("Upstream call failed")
                return json.loads(reply["content"][0]["text"])

            base = {
                "owner": "github" if directory else "acme",
                "repo": "github-mcp-server" if directory else "widget",
                "pullNumber": data["pr"]["number"],
            }

            def read(method, page=None):
                args = {**base, "method": method}
                if page is not None:
                    args.update(page=page, perPage=PAGE_SIZE)
                return call("pull_request_read", args)

            checks = collect_pages(
                lambda page: read("get_check_runs", page), "check_runs"
            )
            reviews = collect_pages(lambda page: read("get_reviews", page))
            status = read("get_status")
            status_with_page = read("get_status", 2)
            if status_with_page != status or urlsplit(paths[-1]).query:
                raise ValueError("Combined status pagination behavior changed")
            pulls = call(
                "list_pull_requests",
                {
                    "owner": base["owner"],
                    "repo": base["repo"],
                    "state": "open",
                    "page": 1,
                    "perPage": PAGE_SIZE,
                    "fields": ["number", "title", "head"],
                },
            )
            # Exercise the shipped aliases and decoders against the same
            # upstream binary, including all pages and the combined status.
            catalog = Catalog()
            curated = {}
            for name in ("list_pull_requests", "get_checks", "get_reviews"):
                qualified = "github." + name
                _, contract = catalog.resolve(qualified, "1.1.0")
                args = {key: base[key] for key in ("owner", "repo")}
                if name != "list_pull_requests":
                    args["number"] = base["pullNumber"]
                session.prepare({qualified: contract["upstreamFingerprint"]})
                request = session.begin_call(qualified, args)
                result = session.call_result(request, qualified, contract, args=args)
                check_result(contract, result, name)
                curated[name] = result
            assert (
                curated["list_pull_requests"]["items"][0]["number"]
                == base["pullNumber"]
            )
            if not directory:
                assert curated["get_checks"]["failed"]
                assert not curated["get_checks"]["passed"]
                assert curated["get_reviews"]["approved"]
                data["reviews"] = []
                qualified = "github.get_reviews"
                _, contract = catalog.resolve(qualified, "1.1.0")
                args = {key: base[key] for key in ("owner", "repo")}
                args["number"] = base["pullNumber"]
                session.prepare({qualified: contract["upstreamFingerprint"]})
                request = session.begin_call(qualified, args)
                assert session.call_result(request, qualified, contract, args=args) == {
                    "approved": False,
                    "changes_requested": False,
                }
                data["emptyPulls"] = True
                qualified = "github.list_pull_requests"
                _, contract = catalog.resolve(qualified, "1.1.0")
                args = {key: base[key] for key in ("owner", "repo")}
                session.prepare({qualified: contract["upstreamFingerprint"]})
                request = session.begin_call(qualified, args)
                assert session.call_result(request, qualified, contract, args=args) == {
                    "items": []
                }
                data["checks"] = {"total_count": 0, "check_runs": []}
                data["status"] = {
                    "sha": data["pr"]["head"]["sha"],
                    "state": "pending",
                    "total_count": 0,
                    "statuses": [],
                }
                qualified = "github.get_checks"
                _, contract = catalog.resolve(qualified, "1.1.0")
                args["number"] = base["pullNumber"]
                session.prepare({qualified: contract["upstreamFingerprint"]})
                request = session.begin_call(qualified, args)
                result = session.call_result(request, qualified, contract, args=args)
                assert not result["failed"] and not result["passed"]
            return {
                "version": "2.4.1",
                "archiveSha256": checksum,
                "sample": "public REST snapshot" if directory else "synthetic",
                "fingerprints": observed,
                "checks": len(checks),
                "reviews": len(reviews),
                "status": {
                    "state": status["state"],
                    "totalCount": status["total_count"],
                    "returnedStatuses": len(status["statuses"]),
                    "paginationForwarded": False,
                },
                "listedPulls": len(pulls),
                "curatedContractsPassed": True,
                "requests": len(paths),
            }
        finally:
            if session:
                session.close()
            server.shutdown()
            server.server_close()
            thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--samples", type=Path)
    args = parser.parse_args()
    print(json.dumps(probe(args.archive, args.samples), indent=2))


if __name__ == "__main__":
    main()
