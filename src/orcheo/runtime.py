"""Shared native LangGraph adapter and isolated fixture executor."""

from __future__ import annotations

import asyncio
import operator
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from langsmith import tracing_context

from .catalog import Catalog
from .compiler import (
    END as GRAPH_END,
    START as GRAPH_START,
    children,
    invocation_key,
    MAX_ITEMS,
    MAX_INVOCATIONS,
    reference,
    server_validator,
    validate_inputs,
    validate_value,
)
from .core import Diagnostic, IR_VERSION, canonical, exceeds, pointer


def resolve_value(expr, state, step, path):
    if reference(expr):
        value = state
        try:
            for part in expr["$state"]:
                if isinstance(value, dict) and isinstance(part, str):
                    value = value[part]
                elif isinstance(value, list) and type(part) is int:
                    value = value[part]
                else:
                    raise KeyError
        except (KeyError, IndexError):
            raise Diagnostic("MISSING_STATE_VALUE", step=step, path=path) from None
        return value
    if isinstance(expr, dict):
        return {
            key: resolve_value(value, state, step, f"{path}/{pointer(key)}")
            for key, value in children(expr)
        }
    if isinstance(expr, list):
        return [
            resolve_value(value, state, step, f"{path}/{index}")
            for index, value in enumerate(expr)
        ]
    return expr


def check_arguments(contract, args, step):
    if exceeds(args):
        raise Diagnostic("PAYLOAD_LIMIT", step=step, path=f"/steps/{step}/args")
    path = f"/steps/{step}/args"
    server = server_validator(contract)
    validate_value(
        args, contract["arguments"], "INVALID_ARGUMENT_VALUE", path, step, server
    )
    for key, value in args.items():
        validate_value(
            value,
            contract["arguments"]["properties"][key],
            "INVALID_ARGUMENT_VALUE",
            f"{path}/{pointer(key)}",
            step,
            server,
        )


def check_result(contract, result, step):
    if exceeds(result):
        raise Diagnostic("PAYLOAD_LIMIT", step=step, path=f"/steps/{step}/result")
    validate_value(
        result,
        contract["result"],
        "INVALID_NODE_RESULT",
        f"/steps/{step}/result",
        step,
        server_validator(contract, "result"),
    )


class Executor:
    def stop(self):
        self._halted = True

    async def invoke(self, step, definition, contract, args):
        raise NotImplementedError

    async def invoke_custom(self, step, definition, args):
        from .nodes import invoke

        return await asyncio.to_thread(invoke, definition["custom"], args)


async def execute(plan, manifests, inputs, executor, *, tool_concurrency=8, _prefix=(), _tools=None, _count=None):
    if plan["version"] != IR_VERSION:
        raise Diagnostic("UNSUPPORTED_IR")
    validate_inputs(inputs, plan["inputs"])
    if exceeds(inputs):
        raise Diagnostic("PAYLOAD_LIMIT")
    catalog = Catalog(manifests)
    tools = _tools if _tools is not None else asyncio.Semaphore(tool_concurrency)
    count = _count if _count is not None else [0]
    names = {
        name: f"i{index}"
        for index, name in enumerate(sorted(plan["inputs"]["properties"]), 1)
    }
    names.update({name: f"s{index}" for index, name in enumerate(plan["route"], 1)})
    schema = TypedDict(
        "GraphState", {name: Any for name in names.values()}, total=False
    )
    graph = StateGraph(schema)
    tasks = set()

    def node_for(step):
        definition = plan["steps"][step]
        if "each" in definition:
            config = definition["each"]

            async def collect(native):
                state = {name: native[key] for name, key in names.items() if key in native}
                key = invocation_key((*_prefix, step))
                items = resolve_value(config["over"], state, key, f"/steps/{key}/over")
                if not isinstance(items, list):
                    raise Diagnostic("INVALID_ARGUMENT_VALUE", step=key)
                if len(items) > MAX_ITEMS:
                    raise Diagnostic("ITEM_LIMIT", step=key)
                count[0] += len(items)
                if count[0] > MAX_INVOCATIONS:
                    raise Diagnostic("ITEM_LIMIT", step=key)
                if not items:
                    return {names[step]: []}
                slots = asyncio.Semaphore(config["concurrency"])

                class MapState(TypedDict, total=False):
                    rows: Annotated[list, operator.add]
                    index: int
                    item: Any

                def dispatch(_):
                    return [Send("child", {"index": i, "item": item}) for i, item in enumerate(items)]

                async def child(packet):
                    async with slots:
                        def bind(expr):
                            if expr == {"$item": True}:
                                return packet["item"]
                            if reference(expr):
                                return resolve_value(expr, state, step, f"/steps/{step}/inputs")
                            if isinstance(expr, dict):
                                return {k: bind(v) for k, v in children(expr)}
                            if isinstance(expr, list):
                                return [bind(v) for v in expr]
                            return expr

                        child_inputs = {k: bind(v) for k, v in config["inputs"].items()}
                        result = await execute(config["plan"], manifests, child_inputs, executor,
                                               _prefix=(*_prefix, step, packet["index"]), _tools=tools, _count=count)
                        return {"rows": [(packet["index"], result)]}

                mapping = StateGraph(MapState)
                mapping.add_node("child", child)
                mapping.add_conditional_edges(START, dispatch)
                mapping.add_edge("child", END)
                mapped = await mapping.compile().ainvoke({}, config={"recursion_limit": 5})
                return {names[step]: [value for _, value in sorted(mapped["rows"])]}

            return collect
        _, contract = catalog.resolve(definition["tool"], definition["pin"]["version"])

        async def invoke(native):
            path = (*_prefix, step)
            key = invocation_key(path)
            state = {name: native[key] for name, key in names.items() if key in native}
            args = {
                key: resolve_value(
                    value, state, invocation_key(path), f"/steps/{invocation_key(path)}/args/{pointer(key)}"
                )
                for key, value in definition["args"].items()
            }
            check_arguments(contract, args, key)
            invocation = {**definition, "_invocation": list(path)}

            async def call():
                async with tools:
                    if getattr(executor, "_halted", False):
                        raise Diagnostic("RUN_CANCELLED", step=key)
                    if "custom" in definition:
                        return await executor.invoke_custom(key, invocation, args)
                    return await executor.invoke(key, invocation, contract, args)

            task = asyncio.create_task(call())
            tasks.add(task)
            try:
                result = await asyncio.shield(task)
                check_result(contract, result, key)
                return {names[step]: result}
            finally:
                if task.done():
                    tasks.discard(task)

        return invoke

    def guarded(fn):
        async def run(native):
            try:
                return await fn(native)
            except BaseException:
                executor.stop()
                raise
        return run

    for step in plan["route"]:
        graph.add_node(names[step], guarded(node_for(step)))
    if "graph" not in plan:
        previous = START
        for step in plan["route"]:
            graph.add_edge(previous, names[step])
            previous = names[step]
        graph.add_edge(previous, END)
    else:
        def endpoint(name):
            return START if name == GRAPH_START else END if name == GRAPH_END else names[name]

        def condition(branch):
            def evaluate(native):
                state = {name: native[key] for name, key in names.items() if key in native}
                test = branch["test"]
                value = resolve_value(test["left"], state, branch["from"], "/branches/test")
                equal = canonical(value) == canonical(test["right"])
                return equal if test["op"] == "eq" else not equal

            return evaluate

        for edge in plan["graph"]["edges"]:
            source = edge["from"]
            graph.add_edge(
                [endpoint(name) for name in source] if isinstance(source, list) else endpoint(source),
                endpoint(edge["to"]),
            )
        for branch in plan["graph"]["branches"]:
            graph.add_conditional_edges(
                endpoint(branch["from"]),
                condition(branch),
                {True: endpoint(branch["true"]), False: endpoint(branch["false"])},
            )
    try:
        with tracing_context(enabled=False):
            result = await graph.compile().ainvoke(
                {names[key]: value for key, value in inputs.items()},
                config={"recursion_limit": len(plan["route"]) + 5},
            )
        state = {name: result[key] for name, key in names.items() if key in result}
        output = resolve_value(plan["output"], state, None, "/output")
        if exceeds(output):
            raise Diagnostic("PAYLOAD_LIMIT", path="/output")
        return output
    finally:
        if tasks:
            executor.stop()
            # Even cancellation by LangGraph must leave the external dispatch
            # task time to settle and persist its result.
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))


class FixtureExecutor(Executor):
    def __init__(self, fixture):
        self.fixture = fixture
        self.calls = []
        self.consumed = set()
        self.errors = []

    def mismatch(self, step, field):
        error = Diagnostic(
            "FIXTURE_ASSERTION", step=step, path=f"/steps/{step}/{field}"
        )
        self.errors.append(error.data)
        raise error

    async def invoke(self, step, definition, contract, args):
        self.calls.append(step)
        spec = self.fixture["steps"].get(step)
        if not isinstance(spec, dict) or set(spec) != {
            "expectTarget",
            "expectArgs",
            "returns",
        }:
            self.mismatch(step, "fixture")
        self.consumed.add(step)
        pin = definition["pin"]
        target = {"tool": definition["tool"], "connection": pin["connection"]}
        if contract.get("decoder") != "remote":
            # A remote tool has no package version.
            target["version"] = pin["version"]
        if "connectionId" in pin:
            target["connectionId"] = pin["connectionId"]
        if canonical(spec["expectTarget"]) != canonical(target):
            self.mismatch(step, "expectTarget")
        if canonical(spec["expectArgs"]) != canonical(args):
            self.mismatch(step, "expectArgs")
        return spec["returns"]


def fixture_shape(fixture):
    if not isinstance(fixture, dict):
        raise Diagnostic("INVALID_FIXTURE")
    required = {"inputs", "steps", "expectCalls"}
    optional = set(fixture) - required
    if not required <= fixture.keys() or optional not in (
        {"expectOutputs"},
        {"expectFailure"},
    ):
        raise Diagnostic("INVALID_FIXTURE")
    if (
        not isinstance(fixture["steps"], dict)
        or not isinstance(fixture["expectCalls"], list)
        or not all(isinstance(step, str) for step in fixture["expectCalls"])
    ):
        raise Diagnostic("INVALID_FIXTURE")
    if "expectFailure" in fixture:
        failure = fixture["expectFailure"]
        if not isinstance(failure, dict) or set(failure) != {"code", "step", "path"}:
            raise Diagnostic("INVALID_FIXTURE")


async def test_fixture(plan, manifests, fixture):
    fixture_shape(fixture)
    runner = FixtureExecutor(fixture)
    workflow_diagnostics = []
    assertion_diagnostics = []
    outputs = None
    outcome = "succeeded"
    try:
        validate_inputs(fixture["inputs"], plan["inputs"])
    except Diagnostic as exc:
        if exc.data["code"] == "SERVICE_BUSY":
            raise
        return {
            "ok": False,
            "observedCalls": [],
            "workflowOutcome": "failed",
            "workflowDiagnostics": [exc.data],
            "diagnostics": [exc.data],
        }
    try:
        outputs = await execute(plan, manifests, fixture["inputs"], runner)
    except Diagnostic as exc:
        # Says nothing about the fixture, so it isn't the fixture's failure.
        if exc.data["code"] == "SERVICE_BUSY":
            raise
        workflow_diagnostics.append(exc.data)
        outcome = "failed"
    nested = any(key.startswith("[") for key in (*runner.calls, *fixture["expectCalls"]))
    calls_match = (sorted(runner.calls) == sorted(fixture["expectCalls"])
                   if nested else runner.calls == fixture["expectCalls"])
    if not calls_match:
        assertion_diagnostics.append({"code": "FIXTURE_CALLS_MISMATCH"})
    if runner.consumed != set(fixture["steps"]):
        assertion_diagnostics.append({"code": "FIXTURE_UNUSED_STEPS"})
    assertion_diagnostics.extend(runner.errors)
    if "expectFailure" in fixture:
        expected = fixture["expectFailure"]
        if outcome != "failed" or not all(
            workflow_diagnostics[0].get(key) == value for key, value in expected.items()
        ):
            assertion_diagnostics.append({"code": "FIXTURE_FAILURE_MISMATCH"})
    elif outcome != "succeeded" or canonical(outputs) != canonical(
        fixture["expectOutputs"]
    ):
        assertion_diagnostics.append({"code": "FIXTURE_OUTPUT_MISMATCH"})
    return {
        "ok": not assertion_diagnostics,
        "observedCalls": runner.calls,
        "workflowOutcome": outcome,
        "workflowDiagnostics": workflow_diagnostics,
        "diagnostics": assertion_diagnostics,
    }


async def test_fixtures(plan, manifests, fixtures):
    results = []
    for name, fixture in sorted(fixtures.items()):
        try:
            result = await test_fixture(plan, manifests, fixture)
        except Diagnostic as exc:
            if exc.data["code"] == "SERVICE_BUSY":
                raise
            result = {
                "ok": False,
                "observedCalls": [],
                "workflowOutcome": "failed",
                "workflowDiagnostics": [],
                "diagnostics": [exc.data],
            }
        results.append({"file": name, **result})
    return results
