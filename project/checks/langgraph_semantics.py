# /// script
# requires-python = ">=3.11"
# dependencies = ["langgraph==1.2.15"]
# ///
"""LangGraph behaviors that Orcheo's compiler rules and adapter rely on.

Run with uv run --script. To check a candidate release, change the pinned
version above. If it changes one of these behaviors, review the routing rules,
generated names and dispatch handling in design.md before adopting it.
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
    def test_generated_node_name_doubles_as_state_key(self):
        class State(TypedDict, total=False):
            i1: str
            s1: dict
            s2: str

        graph = StateGraph(State)
        graph.add_node("s1", lambda state: {"s1": {"tag_name": "v1"}})
        graph.add_node("s2", lambda state: {"s2": "ok"})
        graph.add_edge(START, "s1")
        graph.add_edge("s1", "s2")
        graph.add_edge("s2", END)
        result = graph.compile().invoke({"i1": "acme"})
        self.assertEqual(result["s1"], {"tag_name": "v1"})
        self.assertEqual(result["s2"], "ok")

    def test_state_key_spelled_like_trigger_channel_changes_route(self):
        """Why the adapter never uses an author-chosen name as a state key."""
        calls = []
        State = TypedDict(
            "State", {"branch:to:save": str, "fetch": dict, "save": str}, total=False
        )

        def fetch(state):
            calls.append("fetch")
            return {"fetch": {"body": "notes"}}

        def save(state):
            calls.append("save after fetch" if "fetch" in state else "save before fetch")
            return {"save": "ok"}

        graph = StateGraph(State)
        graph.add_node("fetch", fetch)
        graph.add_node("save", save)
        graph.add_edge(START, "fetch")
        graph.add_edge("fetch", "save")
        graph.add_edge("save", END)
        graph.compile().invoke({"branch:to:save": "an input value"})
        self.assertEqual(sorted(calls[:2]), ["fetch", "save before fetch"])
        self.assertEqual(calls[2:], ["save after fetch"])

    def test_internal_names_never_match_generated_names(self):
        """Generated names such as i1 and s1 cannot collide with LangGraph's own."""

        class State(TypedDict, total=False):
            i1: str
            s1: dict
            s2: dict
            s3: dict
            s4: Annotated[list, operator.add]
            s5: str

        graph = StateGraph(State)
        for name in ("s1", "s2", "s3"):
            graph.add_node(name, lambda state, name=name: {name: {}})
        graph.add_node("s4", lambda state: {"s4": [state["i1"]]})
        graph.add_node("s5", lambda state: {"s5": "done"})
        graph.add_edge(START, "s1")
        graph.add_edge(START, "s2")
        graph.add_edge(["s1", "s2"], "s3")
        graph.add_conditional_edges("s3", lambda state: [Send("s4", {"i1": "x"})], ["s4"])
        graph.add_conditional_edges("s4", lambda state: True, {True: "s5", False: END})
        graph.add_edge("s5", END)
        compiled = graph.compile()
        internal = (set(compiled.channels) | set(compiled.nodes)) - set(State.__annotations__)
        self.assertIn("join:s1+s2:s3", internal)
        for name in internal:
            self.assertTrue(name.startswith("__") or ":" in name, name)
        self.assertEqual(compiled.invoke({"i1": "a"})["s5"], "done")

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

    def test_list_source_join_waits_for_both_unequal_paths(self):
        calls = []
        graph = StateGraph(Log)
        for name in ("a", "b1", "b2", "join"):
            graph.add_node(name, logging_node(name, calls))
        graph.add_edge(START, "a")
        graph.add_edge(START, "b1")
        graph.add_edge("b1", "b2")
        graph.add_edge(["a", "b2"], "join")
        graph.add_edge("join", END)
        result = graph.compile().invoke({"log": []})
        self.assertEqual(calls.count("join"), 1)
        self.assertGreater(calls.index("join"), calls.index("a"))
        self.assertGreater(calls.index("join"), calls.index("b2"))
        self.assertEqual(result["log"][-1], "join")

    def test_exclusive_paths_converge_once_and_return_verdict(self):
        class State(TypedDict, total=False):
            failed: bool
            verdict: str

        for failed in (False, True):
            calls = []
            graph = StateGraph(State)
            graph.add_node("classify", lambda state: {"verdict": "failed" if state["failed"] else "ready"})
            graph.add_node("ticket", lambda state: calls.append("ticket") or {})
            graph.add_node("finish", lambda state: calls.append("finish") or {})
            graph.add_edge(START, "classify")
            graph.add_conditional_edges(
                "classify", lambda state: state["failed"], {True: "ticket", False: "finish"}
            )
            graph.add_edge("ticket", "finish")
            graph.add_edge("finish", END)
            result = graph.compile().invoke({"failed": failed})
            self.assertEqual(result["verdict"], "failed" if failed else "ready")
            self.assertEqual(calls, ["ticket", "finish"] if failed else ["finish"])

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
