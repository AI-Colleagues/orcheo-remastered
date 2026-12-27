"""Checks for the M7 GitHub contract probe's pagination rules."""

import pytest

from project.checks.curate_pr_triage import collect_pages


def test_collects_all_pages():
    rows = [{"id": n} for n in range(101)]
    assert collect_pages(lambda page: rows[(page - 1) * 100 : page * 100]) == rows
    assert (
        collect_pages(
            lambda page: {
                "total_count": len(rows),
                "check_runs": rows[(page - 1) * 100 : page * 100],
            },
            "check_runs",
        )
        == rows
    )


def test_rejects_repeated_pages():
    rows = [{"id": n} for n in range(100)]
    with pytest.raises(ValueError, match="Repeated"):
        collect_pages(lambda page: rows)


def test_rejects_incomplete_or_changing_totals():
    with pytest.raises(ValueError, match="Incomplete"):
        collect_pages(
            lambda page: {"total_count": 2, "check_runs": [{"id": 1}]}, "check_runs"
        )
    with pytest.raises(ValueError, match="changed"):
        collect_pages(
            lambda page: {
                "total_count": 101 if page == 1 else 102,
                "check_runs": [{"id": n} for n in range(100)] if page == 1 else [],
            },
            "check_runs",
        )
