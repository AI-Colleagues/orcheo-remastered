"""Curated GitHub PR reads and bounded pagination for the pinned MCP tools."""

from __future__ import annotations

import re
from copy import deepcopy
from urllib.parse import urlsplit

from .core import Diagnostic, exceeds

PAGE_SIZE = 100
MAX_PAGES = 100
UPSTREAM = {
    "list_pull_requests": "list_pull_requests",
    "get_checks": "pull_request_read",
    "get_reviews": "pull_request_read",
}
OAUTH_TOOLS = {
    "github_oauth.triage_list_pull_requests": "list_pull_requests",
    "github_oauth.triage_get_checks": "get_checks",
    "github_oauth.triage_get_reviews": "get_reviews",
}


def oauth_connection(record):
    """Only curate the GitHub-hosted server's OAuth connection."""
    url = urlsplit(record.get("url", ""))
    return (
        record.get("kind") == "remote"
        and record.get("package") == "github_oauth"
        and record.get("auth") == "oauth"
        and url.scheme == "https"
        and url.hostname == "api.githubcopilot.com"
        and url.port in (None, 443)
    )


def oauth_disabled(record, tool):
    """Disabling an upstream tool also disables every alias that uses it."""
    original = OAUTH_TOOLS.get(tool) if oauth_connection(record) else None
    upstream = record["package"] + "." + upstream_name(original) if original else tool
    return tool in record["disabledTools"] or upstream in record["disabledTools"]


def oauth_contracts(tools):
    """Build read-only aliases from the hosted server's actual listing."""
    from importlib.resources import files
    from .core import parse_json
    from .remote import fingerprint, read_only

    required = {
        "list_pull_requests": {"owner", "repo", "state", "page", "perPage", "fields"},
        "pull_request_read": {"owner", "repo", "pullNumber", "method", "page", "perPage"},
    }
    for name, fields in required.items():
        tool = tools.get(name, {})
        # Aliases dispatch to these tools while carrying a read effect. Never
        # grant that effect when the actual listing classifies a tool as write.
        if not read_only(tool):
            return {}
        schema = tool.get("inputSchema", {})
        if not fields <= schema.get("properties", {}).keys():
            return {}
    method_schema = tools["pull_request_read"]["inputSchema"]["properties"]["method"]
    if not isinstance(method_schema, dict):
        return {}
    methods = method_schema.get("enum")
    if methods is not None and (
        not isinstance(methods, list)
        or not all(isinstance(method, str) for method in methods)
        or not {"get", "get_check_runs", "get_status", "get_reviews"} <= set(methods)
    ):
        return {}
    templates = parse_json(files("orcheo").joinpath("contracts/github-pr.json").read_bytes())
    result = {}
    for alias, original in OAUTH_TOOLS.items():
        contract = deepcopy(templates[original])
        contract.update(
            adapter="github_pr",
            decoder="remote",
            policy="remote",
            upstreamFingerprint=fingerprint(tools[upstream_name(original)]),
            example=f'tool("{alias}", connection="source")',
        )
        result[alias.partition(".")[2]] = contract
    return result


def upstream_name(tool):
    return UPSTREAM.get(tool, tool.partition(".")[2])


def request_args(tool, args, page=1, method=None):
    if tool == "list_pull_requests":
        return {
            **args,
            "state": "open",
            "page": page,
            "perPage": PAGE_SIZE,
            "fields": ["number", "title"],
        }
    if tool in ("get_checks", "get_reviews"):
        fixed = "get_check_runs" if tool == "get_checks" else "get_reviews"
        if method is not None and not (
            tool == "get_checks"
            and method in ("get", "get_check_runs", "get_status")
        ):
            raise Diagnostic("MCP_INVALID_ARGUMENT")
        selected = method or fixed
        result = {
            "owner": args["owner"],
            "repo": args["repo"],
            "pullNumber": args["number"],
            "method": selected,
        }
        if selected not in ("get", "get_status"):
            result.update(page=page, perPage=PAGE_SIZE)
        return result
    return args


class OAuthSession:
    """Translate curated reads over the hosted MCP session's pinned tools."""

    remote = True

    def __init__(self, session):
        self.session = session

    @staticmethod
    def raw_name(tool):
        original = OAUTH_TOOLS.get(tool)
        return tool.partition(".")[0] + "." + upstream_name(original) if original else tool

    @staticmethod
    def raw_args(tool, args):
        original = OAUTH_TOOLS.get(tool)
        if not original:
            return args
        method = "get" if original == "get_checks" else None
        return request_args(original, args, method=method)

    def prepare(self, expected, arguments=None):
        self.session.prepare(
            {self.raw_name(tool): value for tool, value in expected.items()},
            {self.raw_name(tool): self.raw_args(tool, args)
             for tool, args in (arguments or {}).items()},
        )
        # Older stored snapshots may contain aliases created without checking
        # the hint. Refuse them even if their upstream fingerprint still matches.
        from .remote import read_only

        for tool in expected:
            if tool in OAUTH_TOOLS:
                name = self.raw_name(tool).partition(".")[2]
                if not read_only(self.session.tools.get(name, {})):
                    raise Diagnostic("TOOL_CONTRACT_CHANGED", tool=tool)

    def validate_call(self, tool, args):
        self.session.validate_call(self.raw_name(tool), self.raw_args(tool, args))

    def send_call(self, tool, args):
        return self.session.send_call(self.raw_name(tool), self.raw_args(tool, args))

    def github_page(self, tool, args, page, method):
        raw = self.raw_name(tool)
        arguments = request_args(OAUTH_TOOLS[tool], args, page, method)
        # prepare() has reopened the connection outside the workspace lock.
        # Check this page locally before sending it under the dispatch gate.
        self.session.checked[raw] = self.session.check_input(raw, arguments)
        self.session.validate_call(raw, arguments)
        return self.session.send_call(raw, arguments)

    def call_result(self, handle, tool, contract=None, *, args=None, next_page=None):
        raw = self.raw_name(tool)
        first = self.session.call_result(handle, raw, contract)
        if tool not in OAUTH_TOOLS:
            return first

        def fetch(page, method):
            return self.session.call_result(next_page(page, method), raw)

        return normalize(OAUTH_TOOLS[tool], first, fetch)

    def close(self):
        self.session.close()


def invalid():
    raise Diagnostic("MCP_INVALID_RESULT")


def pages(first, fetch, key, identity):
    """Reject changing totals, repeated IDs and incomplete pages."""
    rows, seen, total = [], set(), None
    response = first
    for page in range(1, MAX_PAGES + 1):
        if key:
            if not isinstance(response, dict):
                invalid()
            count = response.get("total_count")
            if (
                type(count) is not int
                or count < 0
                or (total is not None and count != total)
            ):
                invalid()
            total = count
            response = response.get(key)
        if not isinstance(response, list) or len(response) > PAGE_SIZE:
            invalid()
        for row in response:
            if not isinstance(row, dict):
                invalid()
            value = row.get(identity)
            if type(value) is not int or value in seen:
                invalid()
            seen.add(value)
            rows.append(row)
        if exceeds(rows) or (total is not None and len(rows) > total):
            invalid()
        if len(response) < PAGE_SIZE:
            if total is not None and len(rows) != total:
                invalid()
            return rows
        if page < MAX_PAGES:
            response = fetch(page + 1, None)
    invalid()


def normalize(tool, first, fetch):
    if tool == "list_pull_requests":
        rows = pages(first, fetch, None, "number")
        if any(not isinstance(row.get("title"), str) for row in rows):
            invalid()
        return {
            "items": [{"number": row["number"], "title": row["title"]} for row in rows]
        }
    if tool == "get_reviews":
        rows = pages(first, fetch, None, "id")
        latest = {}
        for row in rows:
            state = row.get("state")
            if state in ("COMMENTED", "PENDING"):
                continue
            if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                invalid()
            user = row.get("user")
            stamp = row.get("submitted_at")
            if (
                not isinstance(user, dict)
                or type(user.get("id")) is not int
                or not isinstance(stamp, str)
            ):
                invalid()
            key = (stamp, row["id"])
            if user["id"] not in latest or key > latest[user["id"]][0]:
                latest[user["id"]] = (key, state)
        states = {state for _, state in latest.values()}
        return {
            "approved": "APPROVED" in states,
            "changes_requested": "CHANGES_REQUESTED" in states,
        }
    if tool == "get_checks":
        # The upstream check-run decoder omits head_sha. Read the PR head
        # before and after collecting checks and compare the combined status.
        def head(pr):
            if not isinstance(pr, dict) or not isinstance(pr.get("head"), dict):
                invalid()
            sha = pr["head"].get("sha")
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                invalid()
            return sha

        initial = head(first)
        rows = pages(fetch(1, "get_check_runs"), fetch, "check_runs", "id")
        # GitHub's combined state includes statuses omitted from its first page.
        status = fetch(1, "get_status")
        if not isinstance(status, dict):
            invalid()
        state, count = status.get("state"), status.get("total_count")
        if (
            state not in ("success", "failure", "error", "pending")
            or type(count) is not int
            or count < 0
        ):
            invalid()
        sha = status.get("sha")
        if sha != initial or head(fetch(1, "get")) != initial:
            invalid()
        failed = state in ("failure", "error")
        passed = count > 0 and state == "success"
        for row in rows:
            phase, conclusion = row.get("status"), row.get("conclusion")
            if phase == "completed":
                if conclusion in (
                    "failure",
                    "timed_out",
                    "cancelled",
                    "action_required",
                    "stale",
                    "startup_failure",
                ):
                    failed = True
                elif conclusion not in ("success", "neutral", "skipped"):
                    passed = False
            else:
                passed = False
        # No legacy statuses is normal when a repository uses check runs.
        if count == 0:
            passed = any(row.get("conclusion") == "success" for row in rows) and all(
                row.get("status") == "completed"
                and row.get("conclusion") in ("success", "neutral", "skipped")
                for row in rows
            )
        return {
            "failed": failed,
            "passed": passed and not failed,
            "summary": f"{len(rows)} check runs; commit status {state if count else 'absent'}.",
        }
    invalid()
