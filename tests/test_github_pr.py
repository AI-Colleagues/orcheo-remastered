"""Contract and failure cases for the curated GitHub PR reads."""

import pytest

from orcheo import github_pr
from orcheo.catalog import Catalog
from orcheo.compatibility import binding_contracts
from orcheo.core import Diagnostic
from orcheo.runtime import check_arguments, check_result

SHA = "a" * 40
HEAD = {"head": {"sha": SHA}}


def check(n, status="completed", conclusion="success", sha=SHA):
    return {"id": n, "head_sha": sha, "status": status, "conclusion": conclusion}


def status(state="pending", count=0, sha=SHA):
    # The combined state covers statuses beyond the first page.
    return {"state": state, "total_count": count, "sha": sha, "statuses": []}


def test_catalog_keeps_old_version_and_exposes_fixed_read_contracts():
    catalog = Catalog()
    assert (
        catalog.resolve("github.get_latest_release", "1.0.0")[0]["version"] == "1.0.0"
    )
    for name in github_pr.UPSTREAM:
        _, contract = catalog.resolve(name)
        assert contract["effect"] == "read"
        assert len(contract["upstreamFingerprint"]) == 64
        args = {"owner": "acme", "repo": "widget"}
        if name != "github.list_pull_requests":
            args["number"] = 7
        check_arguments(contract, args, "test")
        with pytest.raises(Diagnostic):
            check_arguments(contract, {**args, "method": "merge"}, "test")
        assert github_pr.upstream_name(name) in (
            "list_pull_requests",
            "pull_request_read",
        )
    assert (
        github_pr.request_args("github.get_checks", args)["method"] == "get_check_runs"
    )
    assert github_pr.request_args("github.get_reviews", args)["method"] == "get_reviews"
    with pytest.raises(Diagnostic):
        github_pr.request_args("github.get_reviews", args, method="merge")


def test_runtime_check_finds_new_contract_with_old_recommendation():
    catalog = Catalog(recommended={"github": "1.0.0"})
    fingerprint = Catalog().resolve("github.get_checks")[1]["upstreamFingerprint"]
    [(manifest, contract)] = binding_contracts(
        catalog, "github.get_checks", fingerprint
    )
    assert manifest["version"] == "1.1.0"
    assert contract["upstreamFingerprint"] == fingerprint
    assert [
        m["version"]
        for m, _ in binding_contracts(catalog, "github.get_latest_release", "a" * 64)
    ] == ["1.0.0", "1.1.0"]


def test_checks_collect_all_pages_and_use_combined_status():
    calls = []

    def fetch(page, method):
        calls.append((page, method))
        if method == "get_status":
            return status("failure", 31)
        if method == "get":
            return HEAD
        if method == "get_check_runs":
            return {"total_count": 101, "check_runs": [check(n) for n in range(100)]}
        return {"total_count": 101, "check_runs": [check(100)]}

    result = github_pr.normalize(
        "github.get_checks",
        HEAD,
        fetch,
    )
    assert calls == [(1, "get_check_runs"), (2, None), (1, "get_status"), (1, "get")]
    assert result["failed"] and not result["passed"]
    check_result(Catalog().resolve("github.get_checks")[1], result, "test")


@pytest.mark.parametrize(
    "rows,combined,failed,passed",
    [
        ([], status(), False, False),
        ([check(1)], status(), False, True),
        ([check(1, conclusion="skipped")], status(), False, False),
        ([check(1, conclusion="failure")], status("success", 1), True, False),
        (
            [check(1, status="in_progress", conclusion=None)],
            status("success", 1),
            False,
            False,
        ),
        ([], status("success", 1), False, True),
        ([check(1)], status("pending", 1), False, False),
    ],
)
def test_check_verdicts(rows, combined, failed, passed):
    def fetch(page, method):
        if method == "get_check_runs":
            return {"total_count": len(rows), "check_runs": rows}
        return HEAD if method == "get" else combined

    result = github_pr.normalize(
        "github.get_checks",
        HEAD,
        fetch,
    )
    assert (result["failed"], result["passed"]) == (failed, passed)


def test_rejects_mixed_heads_and_incomplete_pages():
    with pytest.raises(Diagnostic, match="MCP_INVALID_RESULT"):
        github_pr.normalize(
            "github.get_checks",
            HEAD,
            lambda page, method: {
                "get_check_runs": {"total_count": 1, "check_runs": [check(1)]},
                "get_status": status(sha="b" * 40),
                "get": HEAD,
            }[method],
        )
    with pytest.raises(Diagnostic, match="MCP_INVALID_RESULT"):
        github_pr.normalize(
            "github.get_checks",
            HEAD,
            lambda *_: {"total_count": 2, "check_runs": [check(1)]},
        )
    with pytest.raises(Diagnostic, match="MCP_INVALID_RESULT"):
        github_pr.pages(
            [{"number": n} for n in range(100)],
            lambda *_: [{"number": 0}],
            None,
            "number",
        )


def test_reviews_use_latest_decision_per_reviewer():
    def review(id, user, state, stamp):
        return {"id": id, "user": {"id": user}, "state": state, "submitted_at": stamp}

    rows = [
        review(1, 1, "APPROVED", "2026-01-01T00:00:00Z"),
        review(2, 1, "CHANGES_REQUESTED", "2026-01-02T00:00:00Z"),
        review(3, 2, "APPROVED", "2026-01-01T00:00:00Z"),
        review(4, 2, "DISMISSED", "2026-01-03T00:00:00Z"),
        {"id": 5, "state": "COMMENTED"},
    ]
    assert github_pr.normalize("github.get_reviews", rows, None) == {
        "approved": False,
        "changes_requested": True,
    }


def test_list_returns_only_reviewed_fields():
    result = github_pr.normalize(
        "github.list_pull_requests",
        [{"number": 7, "title": "Fix", "body": "unreviewed"}],
        None,
    )
    assert result == {"items": [{"number": 7, "title": "Fix"}]}
    check_result(Catalog().resolve("github.list_pull_requests")[1], result, "test")
