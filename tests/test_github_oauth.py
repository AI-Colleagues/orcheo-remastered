"""Exercise curated GitHub reads through an OAuth MCP connection."""

import json
import os
from pathlib import Path

import pytest
from fixture_assertions import publish_checked

from orcheo import github_pr
from orcheo.compiler import approval
from orcheo.core import Diagnostic, new_id
from orcheo.remote import fingerprint, manifest
from remote_server import RemoteServer
from test_remote import TOKEN, sign_in, work, workspace


def github_tools():
    string = {"type": "string"}
    number = {"type": "number"}

    def tool(name, properties, required):
        return {
            "name": name,
            "inputSchema": {"type": "object", "properties": properties, "required": required},
            "annotations": {"readOnlyHint": True},
        }

    return {
        "list_pull_requests": tool(
            "list_pull_requests",
            {"owner": string, "repo": string, "state": string, "page": number,
             "perPage": number, "fields": {"type": "array", "items": string}},
            ["owner", "repo"],
        ),
        "pull_request_read": tool(
            "pull_request_read",
            {"owner": string, "repo": string, "pullNumber": number, "page": number,
             "perPage": number, "method": {"type": "string", "enum": [
                 "get", "get_check_runs", "get_status", "get_reviews", "get_diff",
             ]}},
            ["owner", "repo", "pullNumber", "method"],
        ),
    }


def test_oauth_aliases_require_the_official_oauth_connection_and_tools():
    record = {"kind": "remote", "package": "github_oauth", "auth": "oauth",
              "url": "https://api.githubcopilot.com/mcp/", "disabledTools": []}
    assert github_pr.oauth_connection(record)
    for changed in ({"auth": "token"}, {"url": "https://example.com/mcp"},
                    {"package": "other"}):
        assert not github_pr.oauth_connection({**record, **changed})
    tools = github_tools()
    generated = manifest("github_oauth", "source", tools, github_triage=True)
    alias = generated["tools"]["triage_get_checks"]
    assert alias["effect"] == "read"
    assert alias["upstreamFingerprint"] == fingerprint(tools["pull_request_read"])
    assert github_pr.oauth_contracts({"list_pull_requests": tools["list_pull_requests"]}) == {}
    tools["pull_request_read"]["inputSchema"]["properties"]["method"]["enum"] = ["get"]
    assert github_pr.oauth_contracts(tools) == {}
    record["disabledTools"] = ["github_oauth.pull_request_read"]
    assert github_pr.oauth_disabled(record, "github_oauth.triage_get_checks")
    assert github_pr.oauth_disabled(record, "github_oauth.triage_get_reviews")
    assert not github_pr.oauth_disabled(record, "github_oauth.triage_list_pull_requests")


@pytest.mark.parametrize("name", ["list_pull_requests", "pull_request_read"])
@pytest.mark.parametrize("annotations", [
    None, {}, {"readOnlyHint": False}, {"readOnlyHint": "true"}, {"readOnlyHint": 1},
])
def test_oauth_aliases_require_true_upstream_read_hints(name, annotations):
    tools = github_tools()
    if annotations is None:
        del tools[name]["annotations"]
    else:
        tools[name]["annotations"] = annotations

    generated = manifest("github_oauth", "source", tools, github_triage=True)["tools"]
    assert generated[name]["effect"] == "write"
    assert not set(generated) & {"triage_list_pull_requests", "triage_get_checks", "triage_get_reviews"}


@pytest.mark.parametrize("alias, upstream", [
    ("triage_list_pull_requests", "list_pull_requests"),
    ("triage_get_checks", "pull_request_read"),
    ("triage_get_reviews", "pull_request_read"),
])
def test_legacy_read_alias_cannot_dispatch_to_write_upstream(alias, upstream):
    class Transport:
        def __init__(self):
            self.tools = github_tools()
            self.tools[upstream]["annotations"] = {"readOnlyHint": False}

        def prepare(self, expected, arguments):
            # A legacy pin can match the write-classified upstream fingerprint.
            assert expected == {"github_oauth." + upstream: fingerprint(self.tools[upstream])}

        def send_call(self, *args):
            pytest.fail("A write-classified upstream tool must never be sent as a read")

    transport = Transport()
    session = github_pr.OAuthSession(transport)
    with pytest.raises(Diagnostic) as error:
        session.prepare({"github_oauth." + alias: fingerprint(transport.tools[upstream])})
    assert error.value.data["code"] == "TOOL_CONTRACT_CHANGED"


def test_oauth_session_paginates_and_uses_only_read_methods():
    class Transport:
        def __init__(self):
            self.checked = {}
            self.calls = []
            self.tools = github_tools()

        def prepare(self, expected, arguments):
            assert set(expected) == set(arguments)

        def check_input(self, name, args):
            return (name, args.copy())

        def validate_call(self, name, args):
            pass

        def send_call(self, name, args):
            self.calls.append((name, args.copy()))
            return args

        def call_result(self, args, name, contract=None):
            method = args.get("method")
            if name.endswith("list_pull_requests"):
                page = args["page"]
                numbers = range(1, 101) if page == 1 else [101]
                return [{"number": n, "title": str(n)} for n in numbers]
            if method == "get":
                return {"head": {"sha": "a" * 40}}
            if method == "get_check_runs":
                page = args["page"]
                numbers = range(1, 101) if page == 1 else [101]
                return {"total_count": 101, "check_runs": [
                    {"id": n, "status": "completed", "conclusion": "success"} for n in numbers]}
            if method == "get_status":
                return {"sha": "a" * 40, "state": "pending", "total_count": 0}
            if method == "get_reviews":
                page = args["page"]
                numbers = range(1, 101) if page == 1 else [101]
                return [{"id": n, "state": "APPROVED", "user": {"id": n},
                         "submitted_at": "2026-01-01T00:00:00Z"} for n in numbers]
            raise AssertionError(method)

    transport = Transport()
    session = github_pr.OAuthSession(transport)
    for tool, args in (
        ("github_oauth.triage_list_pull_requests", {"owner": "acme", "repo": "widget"}),
        ("github_oauth.triage_get_checks", {"owner": "acme", "repo": "widget", "number": 1}),
        ("github_oauth.triage_get_reviews", {"owner": "acme", "repo": "widget", "number": 1}),
    ):
        def page(number, method):
            session.prepare({tool: "fingerprint"}, {tool: args})
            return session.github_page(tool, args, number, method)

        session.prepare({tool: "fingerprint"}, {tool: args})
        first = session.send_call(tool, args)
        result = session.call_result(first, tool, args=args, next_page=page)
        if "list_pull" in tool:
            assert len(result["items"]) == 101
        elif "checks" in tool:
            assert result["passed"] and not result["failed"]
        else:
            assert result == {"approved": True, "changes_requested": False}
    assert all(name in {"github_oauth.list_pull_requests", "github_oauth.pull_request_read"}
               for name, _ in transport.calls)
    assert all(args.get("method") in {"get", "get_check_runs", "get_status", "get_reviews"}
               for name, args in transport.calls if name.endswith("pull_request_read"))


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_oauth_triage_runs_through_worker(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    official = github_pr.oauth_connection
    with RemoteServer(auth="oauth") as source, RemoteServer(auth="oauth") as tracker:
        # The local test provider stands in for the hosted GitHub OAuth server.
        monkeypatch.setattr(github_pr, "oauth_connection", lambda record: official(
            {**record, "url": "https://api.githubcopilot.com/mcp/"}
            if record.get("url") == source.url else record
        ))
        source.tools = github_tools()
        sha = "a" * 40

        def pull(args):
            number, method = args["pullNumber"], args["method"]
            if method == "get":
                return {"head": {"sha": sha}}
            if method == "get_check_runs":
                return {"total_count": 1, "check_runs": [
                    {"id": number, "status": "completed",
                     "conclusion": "failure" if number == 1 else "success"}]}
            if method == "get_status":
                return {"sha": sha, "state": "pending", "total_count": 0}
            if method == "get_reviews":
                return [{"id": number, "user": {"id": number}, "state": "APPROVED",
                         "submitted_at": "2026-01-01T00:00:00Z"}]
            raise AssertionError(method)

        source.custom_results["list_pull_requests"] = lambda _: [
            {"number": 1, "title": "PR 1"}, {"number": 2, "title": "PR 2"}]
        source.custom_results["pull_request_read"] = pull
        tracker.tools = {"CreateIssue": {
            "name": "CreateIssue", "inputSchema": {"type": "object", "properties": {
                "title": {"type": "string"}, "description": {"type": "string"},
                "team": {"type": "object"}}, "required": ["title", "description", "team"]}}}
        issues = []
        tracker.custom_results["CreateIssue"] = lambda args: issues.append(args) or {"id": "ORCH-1"}
        first = service.remotes.add(TOKEN, source.url, "github_oauth", "source")
        second = service.remotes.add(TOKEN, tracker.url, "linear", "tracker")
        sign_in(service, first["id"])
        sign_in(service, second["id"])

        root = Path(__file__).resolve().parents[1]
        recipe = "pr-triage-oauth"
        text = (root / "project/examples/pr_triage_oauth.py").read_text()
        candidate = service.resolve(TOKEN, recipe, text, "new")
        lock = candidate["lock"]
        fixture = json.loads((root / "project/examples/pr-triage-fixtures/mixed.json").read_text())
        fixture["inputs"].pop("channel")
        fixture["steps"].pop("notify")
        fixture["expectCalls"].remove("notify")
        rows = fixture["expectOutputs"]
        fixture["expectOutputs"] = {
            "rows": rows, "digest": "\n".join(f"#{row['number']} — {row['status']}" for row in rows)}
        for step in fixture["steps"].values():
            target = step["expectTarget"]
            target.pop("version", None)
            target["connectionId"] = first["id"] if target["connection"] == "source" else second["id"]
        published = publish_checked(
            lock["plan"], service.publish, TOKEN, recipe, text, "new", lock,
            candidate["planDigest"], {"mixed.json": fixture}, candidate["planDigest"],
        )
        reviewed = approval(service.workspace, recipe, published["revision"], published["planDigest"])
        key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
        run = service.submit(TOKEN, recipe, published["revision"],
                             {"owner": "acme", "repo": "widget", "team": "ORCH"},
                             [{"path": ["rows", "ticket"], "limit": 1}], reviewed, key)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "succeeded", result
        assert result["outputs"]["digest"] == "#1 — ci_failed\n#2 — ready"
        assert len(issues) == 1 and issues[0]["title"] == "PR 1"
        assert issues[0]["team"] == {"key": "ORCH"}
        assert all(call["arguments"].get("method") in
                   {"get", "get_check_runs", "get_status", "get_reviews"}
                   for call in source.calls if call["name"] == "pull_request_read")
