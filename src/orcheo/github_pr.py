"""Curated GitHub PR reads and bounded pagination for the pinned MCP tools."""

from __future__ import annotations

import re

from .core import Diagnostic, exceeds

PAGE_SIZE = 100
MAX_PAGES = 100
UPSTREAM = {
    "github.list_pull_requests": "list_pull_requests",
    "github.get_checks": "pull_request_read",
    "github.get_reviews": "pull_request_read",
}


def upstream_name(tool):
    return UPSTREAM.get(tool, tool.partition(".")[2])


def request_args(tool, args, page=1, method=None):
    if tool == "github.list_pull_requests":
        return {
            **args,
            "state": "open",
            "page": page,
            "perPage": PAGE_SIZE,
            "fields": ["number", "title"],
        }
    if tool in ("github.get_checks", "github.get_reviews"):
        fixed = "get_check_runs" if tool == "github.get_checks" else "get_reviews"
        if method is not None and not (
            tool == "github.get_checks"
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
    if tool == "github.list_pull_requests":
        rows = pages(first, fetch, None, "number")
        if any(not isinstance(row.get("title"), str) for row in rows):
            invalid()
        return {
            "items": [{"number": row["number"], "title": row["title"]} for row in rows]
        }
    if tool == "github.get_reviews":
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
    if tool == "github.get_checks":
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
