import pytest

from project.checks.pytest_shard import shard_indices


def test_shards_cover_each_node_once_and_ignore_collection_order():
    nodes = [f"tests/test_example.py::test_case[{i}]" for i in range(31)]
    assignments = shard_indices(nodes, 4)
    assert assignments == shard_indices(list(reversed(nodes)), 4)
    shards = [{node for node, shard in assignments.items() if shard == i} for i in range(4)]
    assert set.union(*shards) == set(nodes)
    assert sum(map(len, shards)) == len(nodes)
    for node in nodes:
        assert shard_indices([node], 4)[node] == assignments[node]


def test_invalid_shard_inputs_are_rejected():
    with pytest.raises(ValueError, match="positive"):
        shard_indices(["a"], 0)
    with pytest.raises(ValueError, match="duplicate"):
        shard_indices(["a", "a"], 4)
