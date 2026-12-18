# /// script
# requires-python = ">=3.11"
# dependencies = ["langgraph==1.2.15"]
# ///
"""LangGraph behaviors that Orcheo's compiler rules and adapter rely on.

Run with uv run --script. If an upgrade changes one of these behaviors, review
the routing rules and dispatch handling in design.md before adopting it.
"""

import asyncio
import operator
import unittest
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send


class Log(TypedDict, total=False):
    log: Annotated[list, operator.add]


def logging_node(name, calls):
    def run(state):
        calls.append(name)
        return {"log": [name]}

    return run


async def await_reply(events, label, update):
    """Stand in for a dispatched write that is waiting for its reply."""
    events.append(f"{label} sent")
    try:
        await asyncio.sleep(0.5)
    except asyncio.CancelledError:
        events.append(f"{label} cancelled")
        raise
    events.append(f"{label} replied")
    return update


async def parallel_failure():
    events = []

    class State(TypedDict, total=False):
        written: str

    async def write(state):
        return await await_reply(events, "write", {"written": "done"})

    async def fail(state):
        await asyncio.sleep(0.05)
        raise RuntimeError("sibling failed")

    graph = StateGraph(State)
    graph.add_node("write", write)
    graph.add_node("fail", fail)
    graph.add_edge(START, "write")
    graph.add_edge(START, "fail")
    graph.add_edge("write", END)
    graph.add_edge("fail", END)
    raised = False
    try:
        await graph.compile().ainvoke({})
    except RuntimeError:
        raised = True
    await asyncio.sleep(0.6)
    return events, raised


async def send_failure():
    events = []

    class Batch(TypedDict, total=False):
        items: list
        rows: Annotated[list, operator.add]

    class Item(TypedDict):
        i: int

    async def child(state: Item):
        if state["i"] == 0:
            await asyncio.sleep(0.05)
            raise RuntimeError("child 0 failed")
        return await await_reply(events, f"child {state['i']}", {"rows": [state["i"]]})

    graph = StateGraph(Batch)
    graph.add_node("child", child)
    graph.add_conditional_edges(
        START, lambda state: [Send("child", {"i": i}) for i in state["items"]], ["child"]
    )
    graph.add_edge("child", END)
    raised = False
    try:
        await graph.compile().ainvoke({"items": [0, 1, 2]})
    except RuntimeError:
        raised = True
    await asyncio.sleep(0.6)
    return events, raised


class LangGraphSemantics(unittest.TestCase):
    def test_node_id_doubles_as_state_key(self):
        class State(TypedDict, total=False):
            owner: str
            fetch: dict
            save: str

        graph = StateGraph(State)
        graph.add_node("fetch", lambda state: {"fetch": {"tag_name": "v1"}})
        graph.add_node("save", lambda state: {"save": "ok"})
        graph.add_edge(START, "fetch")
        graph.add_edge("fetch", "save")
        graph.add_edge("save", END)
        result = graph.compile().invoke({"owner": "acme"})
        self.assertEqual(result["fetch"], {"tag_name": "v1"})
        self.assertEqual(result["save"], "ok")

    def test_unequal_paths_run_destination_twice(self):
        calls = []
        graph = StateGraph(Log)
        for name in ("a", "b1", "b2"):
            graph.add_node(name, logging_node(name, []))
        graph.add_node("c", logging_node("c", calls))
        graph.add_edge(START, "a")
        graph.add_edge(START, "b1")
        graph.add_edge("b1", "b2")
        graph.add_edge("a", "c")
        graph.add_edge("b2", "c")
        graph.add_edge("c", END)
        graph.compile().invoke({"log": []})
        self.assertEqual(calls, ["c", "c"])

    def test_join_waiting_for_skipped_node_never_runs(self):
        calls = []
        graph = StateGraph(Log)
        for name in ("x", "y", "skipped"):
            graph.add_node(name, logging_node(name, []))
        graph.add_node("join", logging_node("join", calls))
        graph.add_edge(START, "x")
        graph.add_conditional_edges("x", lambda state: False, {True: "skipped", False: "y"})
        graph.add_edge(["y", "skipped"], "join")
        graph.add_edge("join", END)
        result = graph.compile().invoke({"log": []})
        self.assertEqual(calls, [])
        self.assertEqual(result["log"], ["x", "y"])

    def test_failing_task_cancels_pending_sibling_write(self):
        events, raised = asyncio.run(parallel_failure())
        self.assertTrue(raised)
        self.assertEqual(events, ["write sent", "write cancelled"])

    def test_failing_send_child_cancels_pending_siblings(self):
        events, raised = asyncio.run(send_failure())
        self.assertTrue(raised)
        self.assertEqual(
            sorted(events),
            ["child 1 cancelled", "child 1 sent", "child 2 cancelled", "child 2 sent"],
        )


if __name__ == "__main__":
    unittest.main()
