"""Limits on the work a small request can make the API do.

The tests that need a workspace use ORCHEO_TEST_DSN, as for the service tests.
"""

import ast
import asyncio
import hashlib
import hmac
import http.client
import json
import os
import threading
import time
import tracemalloc

import pytest

from orcheo import schemas
from orcheo.api import create_server
from orcheo.catalog import Catalog
from orcheo.compiler import Compiler, approval, compile_source, preview
from orcheo.core import (
    MAX_BYTES,
    Diagnostic,
    canonical,
    digest,
    exceeds,
    new_id,
    parse_json,
)
from orcheo.runtime import test_fixtures as run_fixtures
from test_service import (
    INPUTS,
    RECIPE,
    SOURCE,
    TOKEN,
    compatibility,
    environment,
    publish,
    submit,
)
from test_triggers import GITHUB, Clock, deliver, tool

needs_database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)
DIALECT = "https://json-schema.org/draft/2020-12/schema"


@pytest.fixture(autouse=True)
def forget_verdicts():
    schemas.VERDICTS.clear()
    yield
    schemas.VERDICTS.clear()


def recipe(inputs, output='{"o": state.one}'):
    return f"""from orcheo import END, START, Input, StateGraph, state, tool
read = tool("github.get_latest_release")
graph = StateGraph(inputs={{{inputs}}})
graph.add_node("one", read(owner="a", repo="b"))
graph.add_edge(START, "one")
graph.add_edge("one", END)
workflow = graph.compile(name="limits", output={output})
"""


STALLING = recipe(r'"q": Input(str, pattern=r"^(\w+)*!$")')


def quick(value="ab"):
    """A check that runs in a child process and finishes."""
    return schemas.bounded_error(value, {"type": "string", "pattern": "^[a-z]+$"})


def stalling(value="1" * 60):
    """A check that doesn't finish."""
    return schemas.bounded_error(value, {"type": "string", "pattern": r"^(\w+)*!$"})


def processes(monkeypatch):
    """Count the check processes that start."""
    started = []
    check = schemas.check_in_process

    def counting(request, seconds):
        started.append(seconds)
        return check(request, seconds)

    monkeypatch.setattr(schemas, "check_in_process", counting)
    return started


def test_a_recipes_pattern_cannot_stall_a_preview(monkeypatch):
    monkeypatch.setattr(schemas, "CHECK_SECONDS", 0.5)
    compiled = compile_source(STALLING)
    with pytest.raises(Diagnostic, match="SCHEMA_CHECK_LIMIT"):
        preview(compiled, {"q": "1" * 28})
    with pytest.raises(Diagnostic) as refused:
        preview(compiled, {"q": "x"})
    assert refused.value.data == {"code": "INVALID_INPUT", "path": "/inputs/q"}
    preview(compiled, {"q": "x!"})


def test_a_recipes_pattern_cannot_stall_a_fixture(monkeypatch):
    monkeypatch.setattr(schemas, "CHECK_SECONDS", 0.5)
    compiled = compile_source(STALLING)
    fixture = {
        "inputs": {"q": "1" * 28},
        "steps": {},
        "expectCalls": [],
        "expectOutputs": {},
    }
    result = asyncio.run(
        run_fixtures(compiled.plan, compiled.manifests, {"a.json": fixture})
    )
    assert [item["code"] for item in result[0]["workflowDiagnostics"]] == [
        "SCHEMA_CHECK_LIMIT"
    ]


def test_trying_something_out_leaves_a_place_for_the_rest(monkeypatch):
    monkeypatch.setattr(schemas, "CALLER_WAIT", 0.1)
    with schemas.CALLER_SLOT, schemas.SLOTS:
        with schemas.caller_checks(), pytest.raises(Diagnostic, match="SERVICE_BUSY"):
            quick()
        assert quick() is None


def test_no_more_checks_than_places_run(monkeypatch):
    started = processes(monkeypatch)
    with schemas.SLOTS, schemas.SLOTS:
        with pytest.raises(Diagnostic) as refused:
            schemas.bounded_error(
                "ab", {"type": "string", "pattern": "a"}, seconds=0.1
            )
    assert (refused.value.data["code"], refused.value.exit_code) == ("SERVICE_BUSY", 1)
    assert not started
    # Being busy says nothing about the value, so it isn't remembered.
    assert quick() is None


def test_one_request_has_one_allowance_for_all_its_checks(monkeypatch):
    monkeypatch.setattr(schemas, "CALLER_SECONDS", 0.5)
    started = processes(monkeypatch)
    with schemas.caller_checks():
        for value in ("1" * 60, "2" * 60, "3" * 60):
            with pytest.raises(Diagnostic, match="SCHEMA_CHECK_LIMIT"):
                stalling(value)
    assert started == [0.5]
    # The next request has its own, and what one couldn't finish in less than
    # the full time is checked again.
    with schemas.caller_checks(), pytest.raises(Diagnostic):
        stalling("1" * 60)
    assert len(started) == 2


def test_a_verdict_is_reused(monkeypatch):
    monkeypatch.setattr(schemas, "CHECK_SECONDS", 0.5)
    started = processes(monkeypatch)
    for _ in range(2):
        assert quick() is None
        assert quick("12") == []
        with pytest.raises(Diagnostic, match="SCHEMA_CHECK_LIMIT"):
            stalling()
    assert len(started) == 3


def deeply_nested():
    """A value that parses and serializes, nested past Python's recursion."""
    return parse_json('{"a":' + "[" * 3000 + "]" * 3000 + "}")


def test_a_size_check_does_not_build_the_value():
    for value in (
        {"a": "é" * 10},
        ["x", 1.5, None, True],
        "x",
        {},
        [],
        {"b": [[], {}, [1, {"c": -2e30}]], 'q"\n': {"d": False, "e": 10**30}},
        deeply_nested(),
    ):
        size = len(canonical(value))
        assert not exceeds(value, size) and exceeds(value, size - 1)
    large = "x" * (MAX_BYTES // 2)
    tracemalloc.start()
    try:
        assert exceeds([large] * 200)
        assert tracemalloc.get_traced_memory()[1] < 10 * MAX_BYTES
    finally:
        tracemalloc.stop()


def run_recipe(inputs, output, value, expected):
    """Test a one-step recipe on a fixture that gives it `value` as `q`."""
    manifest = Catalog().resolve("github.get_latest_release")[0]
    compiled = compile_source(
        recipe(inputs, output),
        resolve_pin=lambda step, selector: {
            "version": manifest["version"],
            "manifestDigest": digest(manifest),
            "connection": "github",
            "connectionId": "c",
        },
    )
    fixture = {
        "inputs": {"q": value},
        "steps": {
            "one": {
                "expectTarget": {
                    "tool": "github.get_latest_release",
                    "version": manifest["version"],
                    "connection": "github",
                    "connectionId": "c",
                },
                "expectArgs": {"owner": "a", "repo": "b"},
                "returns": {"tag_name": "v1", "body": "b"},
            }
        },
        "expectCalls": ["one"],
        "expectOutputs": expected,
    }
    return asyncio.run(
        run_fixtures(compiled.plan, compiled.manifests, {"a.json": fixture})
    )[0]


def test_a_deeply_nested_input_runs_through_to_the_output():
    value = deeply_nested()
    result = run_recipe('"q": dict', '{"o": state.q}', value, {"o": value})
    assert result["ok"], result
    assert result["workflowOutcome"] == "succeeded"


def test_an_output_naming_a_large_input_often_is_refused_in_little_memory():
    refs = "{" + ", ".join(f'"k{i}": state.q' for i in range(200)) + "}"
    tracemalloc.start()
    try:
        result = run_recipe('"q": str', refs, "x" * 1_000_000, {})
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result["workflowDiagnostics"] == [
        {"code": "PAYLOAD_LIMIT", "path": "/output"}
    ]
    assert peak < 50_000_000


def test_a_preview_that_repeats_a_large_input_too_often_is_refused():
    steps = [f"s{i}" for i in range(20)]
    nodes = "\n".join(
        f'graph.add_node("{name}", read(owner=state.q, repo="b"))' for name in steps
    )
    edges = "\n".join(
        f"graph.add_edge({first}, {second})"
        for first, second in zip(
            ["START", *map(repr, steps)], [*map(repr, steps), "END"]
        )
    )
    compiled = compile_source(f"""from orcheo import END, START, StateGraph, state, tool
read = tool("github.get_latest_release")
graph = StateGraph(inputs={{"q": str}})
{nodes}
{edges}
workflow = graph.compile(name="limits", output={{}})
""")
    assert len(preview(compiled, {"q": "x" * 1000})["calls"]) == 20
    with pytest.raises(Diagnostic) as refused:
        preview(compiled, {"q": "x" * 1_000_000})
    assert refused.value.data == {"code": "PAYLOAD_LIMIT", "path": "/inputs"}


def test_source_positions_count_characters():
    source = 'a = "é€🎈"; b = f("x", "ü")\r\nc = 1\rd = ("ß", c)\n'
    compiler = Compiler(source)
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nodes = [
        node for node in ast.walk(ast.parse(source)) if hasattr(node, "col_offset")
    ]
    assert len(nodes) > 10
    for node in nodes:
        before = lines[node.lineno - 1].encode()[: node.col_offset].decode()
        assert compiler.location(node)["column"] == len(before) + 1


def test_compiling_many_inputs_does_not_split_the_source_for_each():
    inputs = ",\n".join(f'"input_{i}": str' for i in range(30_000))
    source = recipe(inputs)
    assert len(source) < MAX_BYTES
    started = time.monotonic()
    compile_source(source)
    # Splitting once for each input takes over a minute.
    assert time.monotonic() - started < 10


PATTERNED = SOURCE.replace(
    '"repo": Input(str, min_length=1),',
    '"repo": Input(str, min_length=1, pattern="^[a-z-]+$"),',
)


def patterned(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service, PATTERNED)
    compatibility(service)
    reviewed = approval(
        service.workspace, RECIPE, published["revision"], published["planDigest"]
    )
    schemas.VERDICTS.clear()
    return service, published, reviewed


@pytest.fixture
def served(tmp_path):
    service, published, reviewed = patterned(tmp_path)
    server = create_server(service, port=0, synthetic=True)
    server.api.scheduling = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield service, published, reviewed, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def hook(service, published, reviewed):
    return service.triggers.create(
        TOKEN,
        {
            "recipe": RECIPE,
            "revision": published["revision"],
            "approval": reviewed,
            "inputs": {"owner": "acme"},
            "webhook": GITHUB,
        },
    )


def daily(service, published, reviewed, repo):
    return service.triggers.create(
        TOKEN,
        {
            "recipe": RECIPE,
            "revision": published["revision"],
            "approval": reviewed,
            "inputs": {"owner": "acme", "repo": repo},
            "schedule": {"cron": "0 9 * * *", "timezone": "UTC"},
        },
    )


def released(repo):
    return {"action": "published", "repository": {"name": repo}}


@needs_database
def test_mcp_over_http_accepts_only_locks_the_service_signed(served):
    service, published, _, server = served
    lock = published["lock"]

    def codes(sent):
        failed, result = tool(
            server, "preview_recipe", {"source": PATTERNED, "lock": sent}
        )
        return failed, [item["code"] for item in result.get("diagnostics", [])]

    assert codes(lock)[0] is False  # with its warnings
    refused = (True, ["LOCK_NOT_ISSUED_BY_SERVICE"])
    unsigned = {key: value for key, value in lock.items() if key != "serviceSignature"}
    assert codes(unsigned) == refused
    changed = {**lock, "plan": {**lock["plan"], "inputs": {"type": "object"}}}
    assert codes(changed) == refused
    assert codes({**lock, "serviceSignature": "é" * 64}) == refused


@needs_database
def test_inputs_are_matched_before_the_workspace_lock(tmp_path, monkeypatch):
    service, published, reviewed = patterned(tmp_path)
    held = []
    check = schemas.check_in_process

    def observing(request, seconds):
        try:
            with service.storage.lock(timeout=0):
                held.append(False)
        except Diagnostic:
            held.append(True)
        return check(request, seconds)

    monkeypatch.setattr(schemas, "check_in_process", observing)
    service.triggers.clock = Clock("2026-07-01T08:00:00+00:00")

    submit(service, published, inputs={**INPUTS, "repo": "submitted"})
    schedule = daily(service, published, reviewed, "created")
    service.triggers.update(
        TOKEN, schedule["id"], {"inputs": {"owner": "acme", "repo": "updated"}}
    )
    schemas.VERDICTS.clear()
    assert service.triggers.fire_due(
        Clock("2026-07-01T09:00:10+00:00").moment
    )
    webhook = hook(service, published, reviewed)
    status, _ = service.triggers.deliver(
        webhook["id"], *signed(webhook["secret"], released("delivered"))
    )
    assert status == 202
    # One process for each: the check made under the lock reuses the verdict.
    assert held == [False] * 5


def signed(secret, payload):
    body = json.dumps(payload).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": "sha256=" + signature}, body


@needs_database
def test_a_busy_checker_loses_no_delivery_or_due_time(served, monkeypatch):
    service, published, reviewed, server = served
    service.triggers.clock = Clock("2026-07-01T08:00:00+00:00")
    webhook = hook(service, published, reviewed)
    schedule = daily(service, published, reviewed, "scheduled")
    schemas.VERDICTS.clear()
    monkeypatch.setattr(schemas, "CHECK_SECONDS", 0.2)
    due = Clock("2026-07-01T09:00:10+00:00").moment

    with schemas.SLOTS, schemas.SLOTS:
        status, _ = deliver(
            server, webhook["id"], released("widget-two"), webhook["secret"], "d-1"
        )
        assert status == 503
        assert service.triggers.fire_due(due) == []
        with pytest.raises(Diagnostic, match="SERVICE_BUSY"):
            submit(service, published, inputs={**INPUTS, "repo": "busy"})
        # Over HTTP, a client is told to come back.
        assert post_run(server, service, published) == (503, "5", "SERVICE_BUSY")
        # Pausing and resuming match nothing, so they don't wait for a place.
        for paused in (True, False):
            service.triggers.update(TOKEN, schedule["id"], {"paused": paused})
    for trigger in (webhook, schedule):
        assert service.triggers.firings(TOKEN, trigger["id"])["firings"] == []

    monkeypatch.setattr(schemas, "CHECK_SECONDS", 5)
    status, data = deliver(
        server, webhook["id"], released("widget-two"), webhook["secret"], "d-1"
    )
    assert (status, data["outcome"]) == (202, "started")
    assert [item["outcome"] for item in service.triggers.fire_due(due)] == ["started"]


def post_run(server, service, published):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    connection.request(
        "POST",
        "/runs",
        json.dumps(
            {
                "recipe": RECIPE,
                "revision": published["revision"],
                "inputs": {**INPUTS, "repo": "over-http"},
                "writes": ["save"],
                "approval": approval(
                    service.workspace,
                    RECIPE,
                    published["revision"],
                    published["planDigest"],
                ),
                "key": service.epoch(TOKEN)["epoch"] + ":" + new_id(),
            }
        ),
        {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    response = connection.getresponse()
    data = json.loads(response.read())
    connection.close()
    return (
        response.status,
        response.getheader("Retry-After"),
        data["diagnostics"][0]["code"],
    )
