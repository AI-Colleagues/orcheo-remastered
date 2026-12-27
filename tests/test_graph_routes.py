"""Compiler and runtime checks for forks, joins and conditional routes."""

import asyncio

import pytest

from orcheo.compiler import compile_source
from orcheo.core import Diagnostic
from orcheo.runtime import Executor, execute

HEADER = """
from orcheo import END, START, StateGraph, state, tool
read = tool("sample.get_latest_release", version="1.0.0", connection="source")
graph = StateGraph(inputs={"owner": str, "repo": str})
"""
END = '\nworkflow = graph.compile(name="routes", output=state.a.tag_name)\n'


def nodes(*names):
    return "".join(
        f'graph.add_node("{name}", read(owner=state.owner, repo=state.repo))\n'
        for name in names
    )


class Reads(Executor):
    def __init__(self, tag):
        self.tag = tag
        self.calls = []

    async def invoke(self, step, definition, contract, args):
        self.calls.append(step)
        return {"tag_name": self.tag}


def run(source, tag="v1"):
    compiled = compile_source(source)
    reads = Reads(tag)
    result = asyncio.run(
        execute(
            compiled.plan,
            compiled.manifests,
            {"owner": "acme", "repo": "widget"},
            reads,
        )
    )
    return result, reads.calls


def test_fork_and_list_join_wait_for_both_paths():
    source = (
        HEADER
        + nodes("a", "b", "c", "finish")
        + """
graph.add_edge(START, "a")
graph.add_edge(START, "b")
graph.add_edge("b", "c")
graph.add_edge(["a", "c"], "finish")
graph.add_edge("finish", END)
"""
        + END
    )

    class TimedReads(Reads):
        def __init__(self):
            super().__init__("v1")
            self.finished = set()

        async def invoke(self, step, definition, contract, args):
            if step == "finish":
                assert {"a", "c"} <= self.finished
            await asyncio.sleep(0.02 if step == "a" else 0)
            result = await super().invoke(step, definition, contract, args)
            self.finished.add(step)
            return result

    compiled = compile_source(source)
    executor = TimedReads()
    result = asyncio.run(
        execute(
            compiled.plan,
            compiled.manifests,
            {"owner": "acme", "repo": "widget"},
            executor,
        )
    )
    calls = executor.calls
    assert result == "v1"
    assert sorted(calls) == ["a", "b", "c", "finish"]
    assert calls.index("finish") > max(calls.index("a"), calls.index("c"))


def test_exclusive_branches_converge_once():
    source = (
        HEADER
        + nodes("a", "yes", "no", "finish")
        + """
graph.add_edge(START, "a")
graph.add_conditional_edges("a", state.a.tag_name == "v1", {True: "yes", False: "no"})
graph.add_edge("yes", "finish")
graph.add_edge("no", "finish")
graph.add_edge("finish", END)
"""
        + END
    )
    assert run(source) == ("v1", ["a", "yes", "finish"])
    assert run(source, "v2") == ("v2", ["a", "no", "finish"])


def test_rejects_join_with_skipped_predecessor():
    source = (
        HEADER
        + nodes("a", "yes", "no", "finish")
        + """
graph.add_edge(START, "a")
graph.add_conditional_edges("a", state.a.tag_name != "v1", {True: "yes", False: "no"})
graph.add_edge(["yes", "no"], "finish")
graph.add_edge("finish", END)
"""
        + END
    )
    with pytest.raises(Diagnostic, match="UNSUPPORTED_GRAPH_SHAPE"):
        compile_source(source)


def test_rejects_unequal_paths_with_separate_incoming_edges():
    source = (
        HEADER
        + nodes("a", "b", "c", "finish")
        + """
graph.add_edge(START, "a")
graph.add_edge(START, "b")
graph.add_edge("b", "c")
graph.add_edge("a", "finish")
graph.add_edge("c", "finish")
graph.add_edge("finish", END)
"""
        + END
    )
    with pytest.raises(Diagnostic, match="UNSUPPORTED_GRAPH_SHAPE"):
        compile_source(source)


def test_rejects_read_from_a_skipped_branch():
    source = (
        HEADER
        + nodes("a", "yes", "no", "finish")
        + """
graph.add_edge(START, "a")
graph.add_conditional_edges("a", state.a.tag_name == "v1", {True: "yes", False: "no"})
graph.add_edge("yes", "finish")
graph.add_edge("no", "finish")
graph.add_edge("finish", END)
"""
        + END.replace("state.a.tag_name", "state.yes.tag_name")
    )
    with pytest.raises(Diagnostic, match="UNAVAILABLE_STATE_VALUE"):
        compile_source(source)


def test_conditional_write_runs_only_on_selected_path():
    source = (
        HEADER
        + """
write = tool("filesystem.write_file", version="1.0.0", connection="docs")
graph.add_node("a", read(owner=state.owner, repo=state.repo))
graph.add_node("ticket", write(path="/exports/ticket.md", content=state.a.tag_name))
graph.add_edge(START, "a")
graph.add_conditional_edges("a", state.a.tag_name == "v1", {True: "ticket", False: END})
graph.add_edge("ticket", END)
"""
        + END
    )

    class Ticket(Reads):
        async def invoke(self, step, definition, contract, args):
            if step == "ticket":
                self.calls.append(step)
                return "written"
            return await super().invoke(step, definition, contract, args)

    compiled = compile_source(source)
    for tag, expected in (("v1", ["a", "ticket"]), ("v2", ["a"])):
        executor = Ticket(tag)
        assert (
            asyncio.run(
                execute(
                    compiled.plan,
                    compiled.manifests,
                    {"owner": "acme", "repo": "widget"},
                    executor,
                )
            )
            == tag
        )
        assert executor.calls == expected


def test_rejects_parallel_writes_until_invocation_limits_are_supported():
    source = (
        HEADER
        + """
write = tool("filesystem.write_file", version="1.0.0", connection="docs")
graph.add_node("a", read(owner=state.owner, repo=state.repo))
graph.add_node("ticket", write(path="/exports/ticket.md", content="notes"))
graph.add_edge(START, "a")
graph.add_edge(START, "ticket")
graph.add_edge("a", END)
graph.add_edge("ticket", END)
"""
        + END
    )
    with pytest.raises(Diagnostic, match="UNSUPPORTED_GRAPH_SHAPE"):
        compile_source(source)


def test_rejects_concurrent_separate_incoming_edges_at_same_depth():
    source = (
        HEADER
        + nodes("a", "b", "finish")
        + """
graph.add_edge(START, "a")
graph.add_edge(START, "b")
graph.add_edge("a", "finish")
graph.add_edge("b", "finish")
graph.add_edge("finish", END)
"""
        + END
    )
    with pytest.raises(Diagnostic, match="UNSUPPORTED_GRAPH_SHAPE"):
        compile_source(source)


@pytest.mark.parametrize(
    "predicate",
    ["state.a.tag_name > 'v1'", "state.a.tag_name == state.repo", "True"],
)
def test_rejects_unreviewed_predicates(predicate):
    source = (
        HEADER
        + nodes("a", "finish")
        + f"""
graph.add_edge(START, "a")
graph.add_conditional_edges("a", {predicate}, {{True: "finish", False: END}})
graph.add_edge("finish", END)
"""
        + END
    )
    with pytest.raises(Diagnostic):
        compile_source(source)
