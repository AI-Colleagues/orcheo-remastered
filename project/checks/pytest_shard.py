"""Deterministic, dependency-free pytest collection sharding for CI."""

from hashlib import sha256

import pytest


def shard_indices(nodeids: list[str], count: int) -> dict[str, int]:
    """Assign each unique node ID to exactly one shard, independent of order."""
    if count < 1:
        raise ValueError("shard count must be positive")
    if len(set(nodeids)) != len(nodeids):
        raise ValueError("duplicate pytest node IDs")
    return {
        nodeid: int.from_bytes(sha256(nodeid.encode()).digest()[:8], "big") % count
        for nodeid in nodeids
    }


def pytest_addoption(parser):
    parser.addoption(
        "--ci-shard",
        metavar="INDEX/COUNT",
        help="Select a zero-based CI shard from the complete collection.",
    )


def pytest_collection_modifyitems(config, items):
    selection = config.getoption("--ci-shard")
    if selection is None:
        return
    try:
        index, count = map(int, selection.split("/"))
        if not 0 <= index < count:
            raise ValueError("index must be in range")
        assignments = shard_indices([item.nodeid for item in items], count)
    except ValueError as exc:
        raise pytest.UsageError(f"Invalid --ci-shard {selection}: {exc}") from exc
    selected, deselected = [], []
    for item in items:
        (selected if assignments[item.nodeid] == index else deselected).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
