"""Remote MCP servers: snapshots, fingerprints, sign-in and conservative
writes, against a synthetic Streamable HTTP server and OAuth provider."""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from orcheo import remote, schemas
from orcheo.catalog import Catalog
from orcheo.compiler import approval, compile_locked, compile_source, invocation_key
from orcheo.core import Diagnostic, new_id
from orcheo.doctor import Report, check_connections
from orcheo.mcp_server import HINTS
from orcheo.remote import (
    HTTPSession,
    check_provider_url,
    check_tool,
    contract,
    decode,
    fetch,
    fingerprint,
    inline_refs,
    manifest,
)
from orcheo.remotes import GITHUB_ISSUER, GITHUB_SERVER, Remotes, configured_clients, safe_remote
from orcheo.runtime import check_arguments, check_result, resolve_value
from orcheo.schemas import bounded_error, first_error, schema_validator
from orcheo.service import MCPToken, Service, token_hash
from orcheo.storage import Storage
from orcheo.worker import Worker
from remote_server import DEFAULT_TOOLS, TRICKLES, RemoteServer

TOKEN = "operator-token-for-remote-tests"
READER = "reader-token-for-remote-tests-only"
OTHER = "second-administrator-token-for-remote-tests"
RECIPE = "triage"
INPUTS = {"key": "ENG-7", "team": "eng"}
SOURCE = '''from orcheo import END, START, Input, StateGraph, state, tool

get_issue = tool("tracker.get_issue")
create_issue = tool("tracker.create_issue")

graph = StateGraph(inputs={
    "key": Input(str, min_length=1),
    "team": Input(str, min_length=1),
})
graph.add_node("fetch", get_issue(key=state.key))
graph.add_node("file", create_issue(team=state.team, title=state.fetch.title))

graph.add_edge(START, "fetch")
graph.add_edge("fetch", "file")
graph.add_edge("file", END)

workflow = graph.compile(name="triage", output={"issue": state.file.id})
'''
needs_database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)


# Without a database


def test_remote_declaration_rejects_queries_and_legacy_views_hide_them():
    record = {
        "id": "conn_example", "kind": "remote", "package": "example",
        "alias": "example", "url": "https://example.com/mcp?access_token=SYNTHETIC_SECRET",
        "auth": "token", "enabled": True,
    }
    with pytest.raises(Diagnostic, match="INVALID_REMOTE_URL") as error:
        Remotes.declared(None, None, record, {}, {})
    assert "SYNTHETIC_SECRET" not in str(error.value)
    legacy = {**record, "policyVersion": "v1", "disabledTools": []}
    view = safe_remote(legacy)
    assert view["url"] == "https://example.com/mcp"
    assert "SYNTHETIC_SECRET" not in json.dumps(view)
    assert "SYNTHETIC_SECRET" in legacy["url"]


def test_fingerprints_ignore_descriptions_and_follow_hints_and_schemas():
    tool = DEFAULT_TOOLS["get_issue"]
    base = fingerprint(tool)
    assert fingerprint({**tool, "description": "Reworded.", "title": "Other"}) == base
    assert fingerprint({**tool, "annotations": {"readOnlyHint": False}}) != base
    assert fingerprint({**tool, "annotations": {}}) != base
    schema = {**tool["inputSchema"], "required": []}
    assert fingerprint({**tool, "inputSchema": schema}) != base
    assert fingerprint({key: value for key, value in tool.items() if key != "outputSchema"}) != base


def test_generated_packages_classify_by_read_only_hint():
    generated = manifest("tracker", "tracker", DEFAULT_TOOLS)
    tools = generated["tools"]
    assert generated["kind"] == "remote"
    assert generated["version"].startswith("remote-")
    assert tools["get_issue"]["effect"] == "read"
    # No annotations: the protocol's default hint is false, so a write.
    assert tools["create_issue"]["effect"] == "write"
    assert tools["create_issue"]["arguments"]["properties"]["team"] == {
        "type": "string",
        "minLength": 1,
    }
    assert tools["create_issue"]["upstreamFingerprint"] == fingerprint(
        DEFAULT_TOOLS["create_issue"]
    )
    assert tools["search"]["summary"] == "Search issues."
    reworded = {**DEFAULT_TOOLS, "notes": {**DEFAULT_TOOLS["notes"], "description": "New"}}
    assert manifest("tracker", "tracker", reworded)["version"] != generated["version"]


def test_remote_results_decode_by_the_rules():
    assert decode({"content": [], "structuredContent": {"a": 1}}) == {"a": 1}
    assert decode({"content": [{"type": "text", "text": '{"id": "X"}'}]}) == {"id": "X"}
    assert decode({"content": [{"type": "text", "text": "plain"}]}) == "plain"
    assert decode({"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}) == ["a", "b"]
    assert decode({"content": [{"type": "image", "data": "AA=="}]}) is None
    assert decode({"content": []}) is None
    with pytest.raises(Diagnostic, match="MCP_TOOL_ERROR"):
        decode({"content": [{"type": "text", "text": "x"}], "isError": True})


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef", "$recursiveRef"])
def test_a_schema_that_refers_outside_itself_is_refused(keyword):
    for reference in ("http://127.0.0.1:9/schema", "file:///etc/hostname", "other.json"):
        schema = {"type": "object", "properties": {"key": {keyword: reference}}}
        for field in ("inputSchema", "outputSchema"):
            with pytest.raises(ValueError):
                check_tool({**DEFAULT_TOOLS["get_issue"], field: schema})
    within = {
        "type": "object",
        "$defs": {"key": {"type": "string"}},
        "properties": {"key": {"$ref": "#/$defs/key"}},
    }
    assert check_tool({**DEFAULT_TOOLS["get_issue"], "inputSchema": within})


def test_a_ref_that_is_only_a_value_or_a_name_is_kept():
    value = {"$ref": "components/schemas/User"}
    schema = {
        "type": "object",
        "properties": {
            "body": {"type": "object", "examples": [value], "default": value},
            "kind": {"const": value},
            "either": {"enum": [value]},
            "$ref": {"type": "string"},
        },
        "required": ["$ref"],
    }
    tool = check_tool({**DEFAULT_TOOLS["get_issue"], "inputSchema": schema})
    # Nothing is dropped or emptied on the way into the generated contract.
    assert contract(tool, "tracker.get_issue", "tracker")["arguments"] == schema
    assert first_error({"$ref": "x", "kind": value, "either": value}, schema) is None

    # An argument with a keyword's name is still a schema.
    for name in ("default", "examples", "$ref"):
        outside = {"type": "object", "properties": {name: {"$ref": "other.json"}}}
        with pytest.raises(ValueError):
            check_tool({**DEFAULT_TOOLS["get_issue"], "inputSchema": outside})


# What one `$defs` entry can hold to make each copy of it large.
SHARED = {
    "enum": {"enum": [f"v{i:07d}" for i in range(10_000)]},
    "description": {"description": "x" * 150_000},
    "pattern": {"pattern": "x" * 150_000},
    "vendor keyword": {"x-docs": ["x" * 150_000]},
    "property name": {"properties": {"k" * 150_000: {}}},
    "numbers": {"x-limits": [10**4000 - 1] * 40},
}


@pytest.mark.parametrize("shared", SHARED.values(), ids=SHARED)
def test_what_many_refs_share_stays_bounded(shared):
    """Each `$ref` puts another copy in the inlined schema, so whatever is
    shared counts once for each, before the copies are ever serialized."""
    schema = {
        "type": "object",
        "$defs": {"big": shared},
        "properties": {f"p{i}": {"$ref": "#/$defs/big"} for i in range(1000)},
    }
    assert len(json.dumps(schema)) < 250_000  # the listing itself is modest
    tracemalloc.start()
    try:
        assert inline_refs(schema) is None  # too large once all are inlined
        assert tracemalloc.get_traced_memory()[1] < 20_000_000
    finally:
        tracemalloc.stop()


def test_following_a_long_ref_counts_toward_the_limit():
    """A reference that adds nothing still has to be read each time."""
    schema = {
        "type": "object",
        "$defs": {"a": {"$ref": "#/" + "x" * 100_000}},
        "properties": {f"p{i}": {"$ref": "#/$defs/a"} for i in range(100)},
    }
    assert inline_refs(schema) is None


def test_a_listing_is_refused_once_its_package_grows_too_large():
    def tool(name):
        # Inlines to just under the limit for one schema.
        shared = {"type": "string", "description": "x" * 100_000}
        properties = {f"p{i}": {"$ref": "#/$defs/s"} for i in range(19)}
        schema = {"type": "object", "$defs": {"s": shared}, "properties": properties}
        return {"name": name, "inputSchema": schema}

    four = {name: tool(name) for name in "abcd"}
    assert len(manifest("tracker", "tracker", four)["tools"]) == 4
    with pytest.raises(Diagnostic, match="MCP_TOOL_LIST_LIMIT"):
        manifest("tracker", "tracker", {**four, "e": tool("e")})


def doubling():
    """A schema of 2 kB whose inlined copy would be far over the limit."""
    defs = {
        f"d{i}": {
            "type": "object",
            "properties": {name: {"$ref": f"#/$defs/d{i + 1}"} for name in "ab"},
        }
        for i in range(18)
    }
    defs["d18"] = TEXT
    return {"type": "object", "properties": {"v": {"$ref": "#/$defs/d0"}}, "$defs": defs}


def test_copies_that_are_dropped_cost_a_listing_a_bounded_amount():
    """Making a copy that turns out too large takes as long as keeping one, so
    the schemas of a listing can't each have the whole limit to fail in."""
    heavy = doubling()
    tools = {
        name: {"name": name, "inputSchema": heavy}
        for name in (f"a{i:03}" for i in range(100))
    }
    # A copy a few times its schema's size is kept, however much came before.
    shared = {"type": "string", "description": "x" * 1000}
    plain = {
        "type": "object",
        "$defs": {"s": shared},
        "properties": {name: {"$ref": "#/$defs/s"} for name in "pqr"},
    }
    tools["z"] = {"name": "z", "inputSchema": plain}
    start = time.process_time()
    built = manifest("tracker", "tracker", tools)["tools"]
    # Under 2 s here and more on a slow runner; 10 s when each copy had 2 MiB.
    assert time.process_time() - start < 6
    assert built["a000"]["arguments"] == {
        "type": "object",
        "properties": {"v": {}},
        "required": [],
    }
    assert built["z"]["arguments"]["properties"]["p"] == shared


def test_a_declared_output_schema_that_allows_anything_stays_so():
    listed = check_tool(
        {"name": "f", "inputSchema": {"type": "object"}, "outputSchema": {}}
    )
    tool = contract(listed, "t.f", "t")
    assert tool["result"] == {}
    check_result(tool, "created", "one")


@pytest.mark.parametrize(
    "declared_type, value", [("object", {}), ("array", ["x"]), (None, "x")]
)
def test_an_output_schema_too_large_to_inline_keeps_only_its_type(
    declared_type, value
):
    """Anything more could refuse a result after its write."""
    root = {"type": declared_type} if declared_type else {}
    heavy = doubling()
    listed = check_tool(
        {
            "name": "f",
            "inputSchema": {"type": "object"},
            "outputSchema": {**root, "$defs": heavy["$defs"], "not": heavy},
        }
    )
    tool = contract(listed, "t.f", "t")
    assert tool["result"] == root
    check_result(tool, value, "one")


@pytest.mark.parametrize(
    "segment", ["\u00b2", "9" * 5000], ids=["superscript", "huge"]
)
def test_a_reference_to_no_array_item_still_lists(segment):
    schema = {
        "type": "object",
        "allOf": [{}, {}],
        "properties": {"v": {"$ref": f"#/allOf/{segment}"}},
    }
    listed = check_tool({"name": "f", "inputSchema": schema})
    assert contract(listed, "t.f", "t")["arguments"]["properties"] == {"v": {}}


def test_listing_stops_once_the_tools_grow_too_large():
    with RemoteServer() as server:
        server.page_size = 1
        schema = {"type": "object", "description": "x" * 1_800_000}
        server.tools = {
            name: {"name": name, "inputSchema": schema} for name in "abcdefg"
        }
        session = HTTPSession(server.url)
        try:
            with pytest.raises(Diagnostic, match="MCP_TOOL_LIST_LIMIT"):
                session.list_tools()
            # The fifth page passes the limit, so no more are asked for.
            assert len(server.mcp_requests("tools/list")) == 5
            for name in "efg":
                del server.tools[name]
            assert len(session.list_tools()) == 4
        finally:
            session.close()


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef"])
def test_checking_a_value_never_fetches_a_reference(keyword, tmp_path, monkeypatch):
    """A schema stored before such references were refused is never followed."""

    def refuse(*args, **kwargs):
        raise AssertionError("network used")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    local = tmp_path / "schema.json"
    local.write_text("{}")
    for reference in ("http://127.0.0.1:9/schema", local.as_uri()):
        schema = {"type": "object", "properties": {"key": {keyword: reference}}}
        # The file allows anything, so only an unread reference refuses this.
        assert first_error({"key": "x"}, schema) == []
    within = {
        "type": "object",
        "$defs": {"key": {"type": "string"}},
        "properties": {"key": {"$ref": "#/$defs/key"}},
    }
    assert first_error({"key": "x"}, within) is None
    assert first_error({"key": 1}, within) == ["key"]


def chain(depth, combine="allOf", leaf="string"):
    """A small schema whose references double the work at every level."""
    defs = {
        f"d{i}": {combine: [{"$ref": f"#/$defs/d{i + 1}"}] * 2} for i in range(depth)
    }
    defs[f"d{depth}"] = {"type": leaf}
    return {"$defs": defs, "$ref": "#/$defs/d0"}


BACKTRACKING = {"type": "string", "pattern": "^(\\w+)*!$"}
STALLS = "1" * 60
DIALECT = "https://json-schema.org/draft/2020-12/schema"


@pytest.mark.parametrize(
    "value, schema",
    [("x", chain(40)), (1, chain(40, "anyOf")), (STALLS, BACKTRACKING)],
    ids=["references", "failing-anyOf", "pattern"],
)
def test_a_check_against_a_servers_schema_stops_in_time(value, schema):
    start = time.monotonic()
    with pytest.raises(Diagnostic, match="SCHEMA_CHECK_LIMIT"):
        bounded_error(value, schema, seconds=1)
    assert time.monotonic() - start < 10


@pytest.mark.parametrize(
    "value, schema",
    [
        ("x", chain(3)),
        (1, chain(3)),
        ("ab", {"type": "string", "pattern": "^a"}),
        ("ba", {"type": "string", "pattern": "^a"}),
        ({"k": [1, 2]}, {"properties": {"k": {"items": {"const": 1}, "uniqueItems": True}}}),
    ],
)
def test_a_check_in_a_child_process_answers_as_one_in_this_process_does(value, schema):
    assert bounded_error(value, schema) == first_error(value, schema)


def test_a_cheap_check_starts_no_process(monkeypatch):
    monkeypatch.setattr(
        schemas.subprocess, "run", lambda *a, **k: pytest.fail("started a process")
    )
    # Here `pattern` names a property, and the reference is only an example.
    schema = {
        "type": "object",
        "properties": {"pattern": {"type": "string"}},
        "examples": [{"$ref": "x"}],
    }
    assert bounded_error({"pattern": 1}, schema) == ["pattern"]


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux limits address space")
def test_a_check_in_a_child_process_is_held_to_its_memory_limit():
    request = {"value": 1, "schema": chain(40, "anyOf"), "dialect": DIALECT}
    done = subprocess.run(
        [sys.executable, "-I", "-m", "orcheo.schemas", "60"],
        input=json.dumps(request).encode(),
        capture_output=True,
        env={},
        timeout=30,
    )
    assert done.returncode != 0
    assert done.stdout == b""


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux limits address space")
def test_a_verdict_reached_near_the_memory_limit_is_not_used():
    # Raises the process's peak address space, then gives the memory back, so
    # that the check itself runs normally.
    program = (
        "import mmap\n"
        "from orcheo import schemas\n"
        "mmap.mmap(-1, schemas.CHECK_BYTES - schemas.CHECK_MARGIN).close()\n"
        "schemas.check_in_child(30)\n"
    )
    request = {"value": 1, "schema": {"type": "string"}, "dialect": DIALECT}
    done = subprocess.run(
        [sys.executable, "-I", "-c", program],
        input=json.dumps(request).encode(),
        capture_output=True,
        env={},
        timeout=30,
    )
    assert done.returncode != 0
    assert done.stdout == b""
    assert b"ran short of memory" in done.stderr


def test_a_servers_pattern_cannot_stall_a_contract_check(monkeypatch):
    monkeypatch.setattr(schemas, "CHECK_SECONDS", 1)
    found = {
        "name": "find",
        "inputSchema": {"type": "object", "properties": {"q": BACKTRACKING}},
        "outputSchema": BACKTRACKING,
    }
    package = manifest("tracker", "tracker", {"find": found})
    generated = package["tools"]["find"]
    for check, value, path in (
        (check_arguments, {"q": STALLS}, "/steps/one/args"),
        (check_result, STALLS, "/steps/one/result"),
    ):
        with pytest.raises(Diagnostic) as refused:
            check(generated, value, "one")
        assert refused.value.data == {
            "code": "SCHEMA_CHECK_LIMIT",
            "path": path,
            "step": "one",
        }
    # A literal the recipe passes is checked when it compiles.
    source = f"""from orcheo import END, START, StateGraph, state, tool
find = tool("tracker.find")
graph = StateGraph(inputs={{"q": str}})
graph.add_node("one", find(q="{STALLS}"))
graph.add_edge(START, "one")
graph.add_edge("one", END)
workflow = graph.compile(name="search", output={{"found": state.one}})
"""
    with pytest.raises(Diagnostic) as refused:
        compile_source(source, catalog=Catalog([package]))
    assert refused.value.data["code"] == "SCHEMA_CHECK_LIMIT"
    assert refused.value.data["step"] == "one"


DRAFT4 = "http://json-schema.org/draft-04/schema#"
DRAFT7 = "http://json-schema.org/draft-07/schema#"
TEXT = {"type": "string"}


def call_with(schema, value):
    """Compile a step passing `v=value` to a tool with this input schema, then
    check the call's arguments as the runtime would."""
    listed = {"name": "f", "inputSchema": {"type": "object", **schema}}
    package = manifest("t", "t", {"f": check_tool(listed)})
    source = f"""from orcheo import END, START, StateGraph, state, tool
f = tool("t.f")
graph = StateGraph(inputs={{"q": str}})
graph.add_node("one", f(v={value}))
graph.add_edge(START, "one")
graph.add_edge("one", END)
workflow = graph.compile(name="r", output={{"o": state.one}})
"""
    plan = compile_source(source, catalog=Catalog([package])).plan
    args = plan["steps"]["one"]["args"]
    bound = {
        key: resolve_value(expr, {"q": "from state"}, "one", "/")
        for key, expr in args.items()
    }
    check_arguments(package["tools"]["f"], bound, "one")


@pytest.mark.parametrize(
    "schema, value",
    [
        ({"properties": {"v": True}}, '"x"'),
        ({"properties": {"v": True}}, "[state.q]"),
        ({"$schema": DRAFT7, "properties": {"v": {"type": "array", "items": [TEXT, TEXT]}}}, '["a", "b"]'),
        ({"$schema": DRAFT7, "properties": {"v": {"type": "array", "items": [TEXT]}}}, "[state.q, 1]"),
        ({"properties": {"v": {"type": "array", "prefixItems": [TEXT], "items": {"type": "integer"}}}}, "[state.q, 1]"),
        ({"$schema": DRAFT4, "properties": {"v": {"type": "integer", "minimum": 0, "exclusiveMinimum": True}}}, "1"),
        ({"$defs": {"b": {"properties": {"v": TEXT}, "required": ["v"]}}, "$ref": "#/$defs/b", "properties": {"w": TEXT}}, '"x"'),
        ({"allOf": [{"properties": {"v": TEXT}, "required": ["v"]}]}, '"x"'),
        ({"$defs": {"b": {"properties": {"v": TEXT}}}, "allOf": [{"$ref": "#/$defs/b"}]}, "state.q"),
        ({"anyOf": [{"properties": {"v": TEXT}}, {"properties": {"w": TEXT}}]}, '"x"'),
        ({"if": {"properties": {"w": TEXT}}, "then": {"properties": {"v": TEXT}}}, '"x"'),
        ({"required": ["v"]}, '"x"'),
        (
            {
                "$defs": {"b": {"properties": {"a": TEXT}, "additionalProperties": False}},
                "properties": {"v": {"$ref": "#/$defs/b", "type": "object", "properties": {"c": TEXT}}},
            },
            '{"a": state.q}',
        ),
        ({"if": {"properties": {"v": {"$ref": "#"}}}}, '"x"'),
    ],
    ids=[
        "boolean", "boolean-dynamic", "draft-07-tuple", "draft-07-tuple-dynamic",
        "prefix-items", "draft-04-bound", "ref-beside-properties", "allOf",
        "ref-in-allOf", "anyOf", "then", "required-only", "nested-ref",
        "name-only-in-a-recursive-if",
    ],
)
def test_a_valid_schema_shape_compiles_and_can_be_called(schema, value):
    call_with(schema, value)


@pytest.mark.parametrize(
    "schema, value, code",
    [
        ({"properties": {"v": False}}, '"x"', "INVALID_ARGUMENT_VALUE"),
        ({"$schema": DRAFT7, "properties": {"v": {"type": "array", "items": [TEXT]}}}, "[1]", "INVALID_ARGUMENT_VALUE"),
        ({"$schema": DRAFT7, "properties": {"v": {"type": "array", "items": [TEXT]}}}, "[state.q, 1.5]", None),
        ({"$schema": DRAFT7, "properties": {"v": {"type": "array", "items": [TEXT], "additionalItems": {"type": "integer"}}}}, "[state.q, state.q]", "INVALID_ARGUMENT_TYPE"),
        ({"allOf": [{"properties": {"v": TEXT}}]}, "1", "INVALID_ARGUMENT_TYPE"),
        ({"allOf": [{"properties": {"v": TEXT, "w": TEXT}, "required": ["w"]}]}, '"x"', "MISSING_ARGUMENT"),
        # A name declared only for some values is checked by the whole schema.
        ({"anyOf": [{"properties": {"v": TEXT}}]}, "1", "INVALID_ARGUMENT_VALUE"),
    ],
    ids=[
        "false", "tuple-literal", "tuple-rest", "tuple-additional", "allOf-type",
        "allOf-required", "anyOf-whole",
    ],
)
def test_a_schema_shape_still_refuses_what_it_refuses(schema, value, code):
    if code is None:
        return call_with(schema, value)
    with pytest.raises(Diagnostic) as refused:
        call_with(schema, value)
    assert refused.value.data["code"] == code


def test_a_number_may_feed_an_integer_argument_if_it_is_whole():
    """JSON Schema counts a number with no fraction as an integer, so only
    the value can tell, at compilation for a literal and later otherwise."""
    number = {"type": "number"}
    tools = {
        "make": {
            "name": "make",
            "inputSchema": {"type": "object"},
            "outputSchema": {
                "type": "object",
                "properties": {"id": number, "other": {"type": ["number", "null"]}},
                "required": ["id", "other"],
            },
        },
        "take": {
            "name": "take",
            "inputSchema": {
                "type": "object",
                "properties": {"v": {"type": "integer"}},
                "required": ["v"],
            },
        },
    }
    package = manifest("t", "t", {n: check_tool(tool) for n, tool in tools.items()})

    def compiled(value):
        source = f"""from orcheo import END, START, StateGraph, state, tool
make = tool("t.make")
take = tool("t.take")
graph = StateGraph(inputs={{"q": float}})
graph.add_node("a", make())
graph.add_node("b", take(v={value}))
graph.add_edge(START, "a")
graph.add_edge("a", "b")
graph.add_edge("b", END)
workflow = graph.compile(name="r", output={{}})
"""
        return compile_source(source, catalog=Catalog([package]))

    def flagged(value):
        return [
            item
            for item in compiled(value).diagnostics
            if item["code"] == "RUNTIME_STATE_CHECK"
        ]

    for value in ("state.a.id", "state.a.other", "state.q"):
        assert [item["path"] for item in flagged(value)] == ["/steps/b/args/v"]
    check_arguments(package["tools"]["take"], {"v": 2.0}, "b")
    with pytest.raises(Diagnostic, match="INVALID_ARGUMENT_VALUE"):
        check_arguments(package["tools"]["take"], {"v": 2.5}, "b")
    # A literal is known to be whole or not, so nothing is left to check.
    assert flagged("2.0") == []
    with pytest.raises(Diagnostic, match="INVALID_ARGUMENT_TYPE"):
        compiled("2.5")


def held(**properties):
    return {"type": "object", "properties": properties}


SELF = {"$ref": "#/$defs/n"}


def recursive(node, **definitions):
    """A schema whose `v` is a `node`, which may refer to itself as SELF."""
    return {**held(v=SELF), "$defs": {"n": node, **definitions}}


TEXT_KID = {**held(kid=TEXT), "required": ["kid"]}
# Each value fits its schema, but not a copy whose cut reference is just `{}`.
CUT_WHERE_ACCEPTING_MORE_REFUSES_MORE = {
    "oneOf": (
        recursive(held(parent={"oneOf": [SELF, {"type": "null"}]})),
        {"v": {"parent": None}},
    ),
    "oneOf-deeper": (
        recursive(held(kid={"oneOf": [{**held(kid=SELF), "required": ["kid"]}, TEXT_KID]})),
        {"v": {"kid": {"kid": "x"}}},
    ),
    "not": (recursive(held(v={"not": SELF})), {"v": {"v": 1}}),
    "not-anchor": (
        recursive(held(v={"not": {"$ref": "#blank"}}), b={"$anchor": "blank", "const": ""}),
        {"v": {"v": "x"}},
    ),
    "not-false": (recursive(held(v={"not": {"$ref": "#/$defs/no"}}), no=False), {"v": {"v": 1}}),
    "if": (recursive(held(v={"if": SELF, "then": False})), {"v": {"v": 1}}),
    "maxContains": (
        recursive(held(v={"type": "array", "contains": SELF, "maxContains": 1})),
        {"v": {"v": [{}, 1, 2]}},
    ),
    "unevaluated": (
        recursive(held(v={"allOf": [SELF], "unevaluatedProperties": False})),
        {"v": {"v": {"v": {}}}},
    ),
    "dynamicRef": (recursive(held(v={"$dynamicRef": "#/$defs/b"}), b=TEXT), {"v": {"v": "x"}}),
}


@pytest.mark.parametrize(
    "schema, value",
    CUT_WHERE_ACCEPTING_MORE_REFUSES_MORE.values(),
    ids=CUT_WHERE_ACCEPTING_MORE_REFUSES_MORE,
)
def test_a_cut_reference_never_makes_the_copy_refuse_more(schema, value):
    """The live schema checks each call, so the inlined copy that checks
    literals and results may only accept too much."""
    assert first_error(value, schema) is None
    listed = check_tool({"name": "f", "inputSchema": schema, "outputSchema": schema})
    tool = contract(listed, "t.f", "t")
    check_result(tool, value, "one")
    check_arguments(tool, value, "one")


def test_only_what_a_cut_reference_weakens_is_relaxed():
    """An inlined schema is part of its package's version, so where a cut
    can't turn against a value the copy stays as it was."""
    optional = {"anyOf": [SELF, {"type": "null"}]}
    exact = {"oneOf": [TEXT, {"type": "null"}], "not": {"const": ""}}
    node = held(parent=optional, v=exact, kids={"type": "array", "items": SELF})
    inlined = inline_refs(recursive({**node, "unevaluatedProperties": False}))
    assert inlined["properties"]["v"]["unevaluatedProperties"] is False
    assert inlined["properties"]["v"]["properties"] == {
        "parent": {"anyOf": [{}, {"type": "null"}]},
        "v": exact,
        "kids": {"type": "array", "items": {}},
    }
    # A property is only a name, whatever it spells, and so keeps its schema.
    named = inline_refs(recursive(held(**{"not": SELF, "oneOf": SELF, "if": SELF})))
    assert named["properties"]["v"]["properties"] == {"not": {}, "oneOf": {}, "if": {}}


DRAFT201909 = "https://json-schema.org/draft/2019-09/schema"
# A target closed to any name but `k`.
CLOSED = {"type": "object", "properties": {"k": TEXT}, "additionalProperties": False}
NUMBER = {"type": "integer"}


def referring(target, **siblings):
    """A schema whose `v` is a `$ref` to `target` with `siblings` beside it."""
    return {**held(v={"$ref": "#/$defs/t", **siblings}), "$defs": {"t": target}}


# What stands beside each `$ref`, with values of `v` and whether they fit.
BESIDE_A_REF = {
    "closed-target-under-oneOf": (
        {
            **held(
                v={
                    "oneOf": [
                        {"$ref": "#/$defs/t", "properties": {"x": {}}},
                        {"type": "object", "required": ["x"]},
                    ]
                }
            ),
            "$defs": {"t": CLOSED},
        },
        [({"x": 1}, True), ({"k": "a", "x": 1}, True), ({"k": 1}, False)],
    ),
    "closed-target-under-not": (
        {
            **held(v={"not": {"$ref": "#/$defs/t", "properties": {"x": {}}}}),
            "$defs": {"t": CLOSED},
        },
        [({"x": 1}, True), ({"k": "a"}, False)],
    ),
    "closed-sibling": (
        referring(held(x=TEXT), additionalProperties=False),
        [({}, True), ({"x": "a"}, False)],
    ),
    "both-closed": (
        referring(CLOSED, properties={"x": TEXT}, additionalProperties=False),
        [({}, True), ({"k": "a"}, False), ({"x": "a"}, False)],
    ),
    "both-unevaluated": (
        referring(
            {"properties": {"k": TEXT}, "unevaluatedProperties": True},
            unevaluatedProperties=False,
        ),
        [({"k": "a", "x": 1}, True), ({"k": 1}, False)],
    ),
    "closed-unevaluated-target": (
        referring(
            {"properties": {"k": TEXT}, "unevaluatedProperties": False},
            properties={"x": TEXT},
        ),
        [({"k": "a"}, True), ({"x": "a"}, False)],
    ),
    "a-name-in-both": (
        referring(held(x={"minLength": 2}), properties={"x": {"maxLength": 3}}),
        [({"x": "ab"}, True), ({"x": "a"}, False), ({"x": "abcd"}, False)],
    ),
    "a-name-in-both-that-evaluates": (
        referring(
            held(x=held(k=TEXT)),
            properties={"x": {"unevaluatedProperties": False}},
        ),
        [({"x": {}}, True), ({"x": {"k": "a"}}, False)],
    ),
    "a-pattern-in-both": (
        referring(
            {"patternProperties": {"^x": {"minLength": 2}}},
            patternProperties={"^x": {"maxLength": 3}},
        ),
        [({"x": "ab"}, True), ({"x": "a"}, False), ({"x": "abcd"}, False)],
    ),
    "tuple-beside-items": (
        referring(
            {"type": "array", "items": NUMBER},
            prefixItems=[{"minimum": 0}],
        ),
        [([1], True), ([-1], False), (["a"], False)],
    ),
    "lets-through-beside-closed": (
        referring(
            {"additionalProperties": True},
            properties={"x": TEXT},
            additionalProperties=False,
        ),
        [({"x": "a"}, True), ({"k": "a"}, False)],
    ),
    "items-beside-a-tuple": (
        referring({"prefixItems": [NUMBER], "items": True}, items=TEXT),
        [([1], False), (["a", "b"], False)],
    ),
    "additional-items-beside-items": (
        {
            "$schema": DRAFT201909,
            **referring({"type": "array", "items": True}, additionalItems=False),
        },
        [([1], True), ("a", False)],
    ),
    "an-evaluating-items-beside-a-tuple": (
        {
            "$schema": DRAFT201909,
            **referring({"items": [NUMBER]}, items={}, unevaluatedItems=False),
        },
        [([1, "a"], True), (["a"], False)],
    ),
    "additional-items-that-evaluate-nothing": (
        {
            "$schema": DRAFT201909,
            **referring(
                {"items": [NUMBER]}, additionalItems=True, unevaluatedItems=False
            ),
        },
        [([1], True), ([1, "a"], False)],
    ),
    "if-beside-then": (
        referring({"then": False}, **{"if": {"type": "string"}}),
        [("a", True)],
    ),
    "types-that-overlap": (
        referring({"type": ["string", "null"]}, type="string"),
        [("a", True), (None, False)],
    ),
    "equal-as-python-has-it": (
        referring({"const": 1}, const=True),
        [(1, False), (True, False)],
    ),
    "draft-07": (
        {"$schema": DRAFT7, **referring(TEXT, maxLength=1, type="null")},
        [("ab", True), (1, False)],
    ),
    "draft-04": (
        {"$schema": DRAFT4, **referring(TEXT, maxLength=1)},
        [("ab", True), (1, False)],
    ),
    "2019-09": (
        {"$schema": DRAFT201909, **referring(TEXT, maxLength=1)},
        [("a", True), ("ab", False)],
    ),
}


@pytest.mark.parametrize("schema, values", BESIDE_A_REF.values(), ids=BESIDE_A_REF)
def test_what_stands_beside_a_ref_is_combined_without_loss(schema, values):
    copy = inline_refs(schema)
    for value, fits in values:
        for read in (schema, copy):
            found = first_error({"v": value}, read, schema_validator(read))
            assert (found is None) == fits, (value, read)


def test_a_referred_type_stays_where_the_compiler_reads_it():
    target = held(a=TEXT)
    # Annotations, and keywords that change nothing else, join the target's.
    described = referring(target, description="d", type="object", required=["a"])
    assert inline_refs(described)["properties"]["v"] == {
        **target,
        "description": "d",
        "required": ["a"],
    }
    # What would change the target's meaning stands apart, leaving it in place.
    closed = referring(CLOSED, type="object", properties={"x": TEXT})
    assert inline_refs(closed)["properties"]["v"] == {
        **CLOSED,
        "allOf": [{"properties": {"x": TEXT}}],
    }
    for keyword in ("unevaluatedProperties", "unevaluatedItems"):
        wrapped = referring(
            {**target, "required": ["a"], keyword: True}, properties={"x": TEXT}
        )
        found = inline_refs(wrapped)["properties"]["v"]
        assert (found["type"], found["required"]) == ("object", ["a"])
    # The arguments of a tool are still those of both.
    listed = {
        "type": "object",
        "$ref": "#/$defs/t",
        "properties": {"x": TEXT},
        "$defs": {"t": {**CLOSED, "required": ["k"]}},
    }
    arguments = manifest("t", "t", {"f": {"name": "f", "inputSchema": listed}})
    arguments = arguments["tools"]["f"]["arguments"]
    assert arguments["properties"] == {"k": TEXT, "x": TEXT}
    assert arguments["required"] == ["k"]


@pytest.mark.parametrize("anything", [True, {}])
def test_a_keyword_that_lets_anything_through_hides_no_declaration(anything):
    """The compiler reads what stands at the top, so `true` on one side must
    not send what the other declares under `allOf`."""
    open_object = {**held(k=TEXT), "additionalProperties": anything}
    for schema in (
        referring(open_object, properties={"x": NUMBER}),
        referring(held(k=TEXT), properties={"x": NUMBER}, additionalProperties=anything),
    ):
        found = inline_refs(schema)["properties"]["v"]
        assert found["properties"] == {"k": TEXT, "x": NUMBER}
        assert found["additionalProperties"] == anything
    array = {"type": "array"}
    for schema in (
        referring({**array, "items": anything}, items=NUMBER),
        referring({**array, "items": NUMBER}, items=anything),
    ):
        assert inline_refs(schema)["properties"]["v"]["items"] == NUMBER
    both = referring({**array, "items": held(k=TEXT)}, items=held(x=NUMBER))
    found = inline_refs(both)["properties"]["v"]["items"]
    assert found["properties"] == {"k": TEXT, "x": NUMBER}


def test_an_argument_named_beside_a_ref_is_kept_where_the_ref_hides_it():
    """Before 2019-09 nothing beside a `$ref` applies, but a tool may still
    read what it names there."""
    listed = {
        "$schema": DRAFT7,
        "type": "object",
        "$ref": "#/definitions/t",
        "properties": {"x": TEXT},
        "required": ["x"],
        "definitions": {"t": held(k=TEXT)},
    }
    package = manifest("t", "t", {"f": check_tool({"name": "f", "inputSchema": listed})})
    arguments = package["tools"]["f"]["arguments"]
    assert arguments["properties"] == {"k": TEXT, "x": {}}
    assert arguments["type"] == "object"
    assert "required" not in arguments
    check_arguments(package["tools"]["f"], {"k": "a"}, "one")


def test_only_a_composed_schema_changes_the_generated_arguments():
    schema = {
        "type": "object",
        "$defs": {"key": {"type": "string"}},
        "properties": {"key": {"$ref": "#/$defs/key", "description": "The key."}},
        "required": ["key"],
        "anyOf": [{"required": ["key"]}],
    }
    generated = manifest("t", "t", {"f": {"name": "f", "inputSchema": schema}})
    assert generated["tools"]["f"]["arguments"] == inline_refs(schema)
    # Too large to inline: the names still come from the whole schema.
    large = {
        "type": "object",
        "$defs": {"big": {"type": "string", "description": "x" * 3_000_000}},
        "allOf": [{"$ref": "#/$defs/big"}, {"properties": {"v": TEXT}, "required": ["v"]}],
        "properties": {"w": {"$ref": "#/$defs/big"}},
    }
    assert inline_refs(large) is None
    generated = manifest("t", "t", {"f": {"name": "f", "inputSchema": large}})
    arguments = generated["tools"]["f"]["arguments"]
    assert arguments["properties"] == {"w": {}, "v": {}}
    assert arguments["required"] == ["v"]


def test_offline_validation_works_from_a_snapshot_with_the_network_disabled(monkeypatch):
    import socket

    generated = manifest("tracker", "tracker", DEFAULT_TOOLS)
    catalog = Catalog([generated], {"tracker": generated["version"]})

    def refuse(*args, **kwargs):
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    compiled = compile_source(SOURCE, "recipe.py", catalog)
    assert compiled.plan["steps"]["file"]["effect"] == "write"
    assert compiled.plan["steps"]["fetch"]["effect"] == "read"
    with pytest.raises(Diagnostic, match="REMOTE_TOOL_VERSION"):
        compile_source(
            SOURCE.replace('tool("tracker.get_issue")', 'tool("tracker.get_issue", version="1")'),
            "recipe.py",
            catalog,
        )
    with pytest.raises(Diagnostic, match="UNKNOWN_ARGUMENT"):
        compile_source(SOURCE.replace("key=state.key", "id=state.key"), "recipe.py", catalog)


def test_names_python_cannot_write_are_passed_in_a_dictionary():
    names = ["$ref", "filter.status", "from", "reply-to"]
    tool = {
        **DEFAULT_TOOLS["get_issue"],
        "inputSchema": {
            "type": "object",
            "properties": {name: {"type": "string"} for name in names},
            "required": names,
        },
    }
    generated = manifest("tracker", "tracker", {"get_issue": tool})
    catalog = Catalog([generated], {"tracker": generated["version"]})

    def build(arguments):
        source = f"""from orcheo import END, START, StateGraph, state, tool
send = tool("tracker.get_issue")
graph = StateGraph(inputs={{"who": str}})
graph.add_node("send", send({arguments}))
graph.add_edge(START, "send")
graph.add_edge("send", END)
workflow = graph.compile(name="send", output={{}})
"""
        return compile_source(source, "recipe.py", catalog)

    written = build(
        '**{"$ref": "a", "filter.status": "b", "from": "c", "reply-to": state.who}'
    )
    assert list(written.plan["steps"]["send"]["args"]) == names

    # The diagnostics show how to write them.
    with pytest.raises(Diagnostic) as missing:
        build("")
    assert missing.value.data["code"] == "MISSING_ARGUMENT"
    assert (
        "**{'$ref': ..., 'filter.status': ..., 'from': ..., 'reply-to': ...}"
        in missing.value.data["hint"]
    )
    with pytest.raises(Diagnostic) as unknown:
        build('reply_to="a"')
    assert unknown.value.data["code"] == "UNKNOWN_ARGUMENT"
    assert unknown.value.data["hint"].endswith(
        "Rename reply_to to reply-to, written as **{'reply-to': ...}."
    )


def test_nullable_remote_arguments_and_results_compile():
    tools = {
        "get_issue": {
            **DEFAULT_TOOLS["get_issue"],
            "outputSchema": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "title": {"type": ["string", "null"]},
                    "assignee": {
                        "type": ["object", "null"],
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    },
                },
                "required": ["key", "title", "assignee"],
            },
        },
        "create_issue": {
            **DEFAULT_TOOLS["create_issue"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "team": {"type": "string", "minLength": 1},
                    "title": {"type": ["string", "null"]},
                    "owner": {"type": ["string", "null"]},
                    "count": {"type": ["number", "null"]},
                },
                "required": ["team", "title"],
            },
        },
    }
    generated = manifest("tracker", "tracker", tools)
    catalog = Catalog([generated], {"tracker": generated["version"]})
    call = "create_issue(team=state.team, title=state.fetch.title)"

    def compile_with(arguments):
        return compile_source(
            SOURCE.replace(call, f"create_issue({arguments})"), "recipe.py", catalog
        )

    def deferred(compiled):
        """Arguments the runtime checks; the output is always among them,
        because create_issue declares no result schema."""
        return {
            item["path"]
            for item in compiled.diagnostics
            if item["code"] == "RUNTIME_STATE_CHECK" and item["path"].startswith("/steps/")
        }

    # A string literal, a string input and an integer fit nullable arguments,
    # and a field can be read through a nullable object.
    compiled = compile_with(
        'team=state.team, title="Fix it", owner=state.fetch.assignee.name, count=3'
    )
    assert compiled.plan["steps"]["file"]["args"]["title"] == "Fix it"
    assert deferred(compiled) == {"/steps/file/args/owner"}
    assert deferred(compile_with("team=state.team, title=state.key")) == set()
    # A nullable result passed to a string argument is checked at run time.
    compiled = compile_with("team=state.fetch.title, title=state.key")
    assert deferred(compiled) == {"/steps/file/args/team"}
    # A value of no accepted type is still refused.
    with pytest.raises(Diagnostic, match="INVALID_ARGUMENT_TYPE"):
        compile_with("team=state.team, title=7")
    with pytest.raises(Diagnostic, match="INVALID_ARGUMENT_TYPE"):
        compile_with("team=state.team, title=state.key, count=state.key")


def test_both_protocol_revisions_list_every_page_and_call():
    for mode in ("modern", "legacy"):
        with RemoteServer(mode=mode) as server:
            session = HTTPSession(server.url)
            try:
                assert session.version == ("2026-07-28" if mode == "modern" else "2025-11-25")
                tools = session.list_tools()
                assert sorted(tools) == sorted(DEFAULT_TOOLS)
                assert len(server.mcp_requests("tools/list")) == 2
                session.prepare(
                    {"tracker.get_issue": fingerprint(tools["get_issue"])},
                    {"tracker.get_issue": {"key": "A"}},
                )
                session.validate_call("tracker.get_issue", {"key": "A"})
                handle = session.send_call("tracker.get_issue", {"key": "A"})
                assert session.call_result(handle, "tracker.get_issue") == {
                    "key": "A",
                    "title": "Fix it",
                }
            finally:
                session.close()


def timed(expected, action, within=3):
    """Run `action`, which must fail as `expected` within `within` seconds."""
    started = time.monotonic()
    with pytest.raises(Diagnostic, match=expected):
        action()
    assert time.monotonic() - started < within


def get_issue_call(session, tools, args={"key": "A"}):
    session.prepare({"tracker.get_issue": fingerprint(tools["get_issue"])})
    handle = session.send_call("tracker.get_issue", args)
    return session.call_result(handle, "tracker.get_issue")


@pytest.mark.parametrize("limit", ["timeout", "lifetime"])
@pytest.mark.parametrize("kind", sorted(TRICKLES))
def test_a_reply_that_trickles_in_ends_at_the_deadline(kind, limit):
    """Every byte arrives in time, but the reply as a whole must too."""
    with RemoteServer() as server:
        server.subscriptions = False
        session = HTTPSession(server.url, **{"timeout": 30, limit: 1})
        try:
            tools = session.list_tools()
            server.trickles["tools/call"] = kind
            timed("MCP_CALL_TIMEOUT", lambda: get_issue_call(session, tools))
        finally:
            session.close()


@pytest.mark.parametrize("method", ["server/discover", "tools/list"])
def test_a_slow_handshake_or_listing_page_ends_at_the_deadline(method):
    with RemoteServer() as server:
        server.page_size = 1
        server.trickles[method] = "json"
        timed("MCP_CALL_TIMEOUT", lambda: HTTPSession(server.url, timeout=1).list_tools())


def test_a_slow_sign_in_request_ends_at_the_deadline():
    with RemoteServer(auth="oauth") as server:
        path = "/.well-known/oauth-protected-resource"
        for kind in sorted(TRICKLES):
            server.trickles[path] = kind
            url = server.base + path
            timed(
                "PROVIDER_UNAVAILABLE",
                lambda: fetch("GET", url, server=server.url, timeout=1),
            )


def test_every_address_of_a_server_is_tried_within_one_deadline(monkeypatch):
    def connect(sock, address):
        # An address that answers nothing.
        time.sleep(sock.gettimeout())
        raise TimeoutError

    address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [address] * 5)
    monkeypatch.setattr(socket.socket, "connect", connect)
    timed(
        "MCP_CONNECT_FAILED",
        lambda: HTTPSession("https://tracker.test/mcp", timeout=1),
        within=2,
    )


def test_an_address_that_answers_nothing_leaves_time_for_the_next(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def getaddrinfo(host, port, *args, **kwargs):
        dead = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port))
        return [dead, *real_getaddrinfo(host, port, *args, **kwargs)]

    def connect(sock, address):
        if address[0] == "192.0.2.1":
            time.sleep(sock.gettimeout())
            raise TimeoutError
        return real_connect(sock, address)

    with RemoteServer() as server:
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
        monkeypatch.setattr(socket.socket, "connect", connect)
        started = time.monotonic()
        session = HTTPSession(server.url, timeout=2)
        session.close()
        # Every request waits out its share of the first address's silence.
        assert session.version == "2026-07-28"
        assert time.monotonic() - started < 2


@pytest.mark.parametrize("kind", [None, "headers"], ids=["open", "unanswered"])
def test_closing_a_session_ends_its_subscription(kind):
    """The stream ends only when its connection does, so closing must too."""
    with RemoteServer() as server:
        if kind:
            server.trickles["subscriptions/listen"] = kind
        session = HTTPSession(server.url, timeout=1)
        try:
            session.prepare({})
            assert (session.listener is None) == bool(kind)
        finally:
            session.close()
        for thread in threading.enumerate():
            if isinstance(thread, remote.Listener):
                thread.join(timeout=2)
                assert not thread.is_alive()


def mirroring_tool():
    text = {"type": "string"}
    schema = {
        "type": "object",
        "properties": {
            "region": {**text, "x-mcp-header": "Region"},
            "note": {**text, "x-mcp-header": "Note"},
            "shard": {"type": "integer", "x-mcp-header": "Shard"},
            "dry": {"type": "boolean", "x-mcp-header": "Dry-Run"},
            "owner": {"type": ["string", "null"], "x-mcp-header": "Owner"},
            "filter": {
                "type": "object",
                "properties": {"team": {**text, "x-mcp-header": "Team"}},
            },
            # Names and values that only look like annotations.
            "x-mcp-header": {**text, "default": "x-mcp-header"},
        },
    }
    return {"name": "find", "inputSchema": schema}


def sent_call(server, args):
    """Call the server's `find` tool. Returns the headers it was sent."""
    session = HTTPSession(server.url)
    try:
        tools = session.list_tools()
        session.prepare({"p.find": fingerprint(tools["find"])}, {"p.find": args})
        session.validate_call("p.find", args)
        session.call_result(session.send_call("p.find", args), "p.find")
    finally:
        session.close()
    request = server.mcp_requests("tools/call")[-1]
    return {key.lower(): value for key, value in request["headers"].items()}


@pytest.mark.parametrize(
    "value, header",
    [
        ("eu-west", "eu-west"),
        ("two words", "two words"),
        ("", ""),
        ("Zürich", "=?base64?WsO8cmljaA==?="),
        (" padded", "=?base64?IHBhZGRlZA==?="),
        ("padded ", "=?base64?cGFkZGVkIA==?="),
        ("a\r\nX-Other: 1", "=?base64?YQ0KWC1PdGhlcjogMQ==?="),
        ("a\tb", "=?base64?YQli?="),
        ("=?base64?eA==?=", "=?base64?PT9iYXNlNjQ/ZUE9PT89?="),
    ],
)
def test_annotated_arguments_are_mirrored_into_headers(value, header):
    with RemoteServer() as server:
        server.tools = {"find": mirroring_tool()}
        headers = sent_call(server, {"region": value})
        assert headers["mcp-method"] == "tools/call"
        assert headers["mcp-name"] == "find"
        assert headers["mcp-param-region"] == header


def test_headers_follow_the_type_and_presence_of_each_argument():
    with RemoteServer() as server:
        server.tools = {"find": mirroring_tool()}
        args = {"shard": 7.0, "dry": False, "owner": None, "filter": {"team": "eng"}}
        headers = sent_call(server, args)
        mirrored = {k: v for k, v in headers.items() if k.startswith("mcp-param-")}
        assert mirrored == {
            "mcp-param-shard": "7",
            "mcp-param-dry-run": "false",
            "mcp-param-team": "eng",
        }
        # An integer that a JavaScript server can't hold is never sent.
        with pytest.raises(Diagnostic, match="MCP_INVALID_ARGUMENT"):
            sent_call(server, {"shard": 2**53})
        assert len(server.calls) == 1


ANNOTATED = {"type": "string", "x-mcp-header": "A"}
INVALID_ANNOTATIONS = {
    "number": {"a": {"type": "number", "x-mcp-header": "A"}},
    "object": {"a": {"type": "object", "x-mcp-header": "A"}},
    "untyped": {"a": {"x-mcp-header": "A"}},
    "two-types": {"a": {"type": ["string", "integer"], "x-mcp-header": "A"}},
    "empty": {"a": {**ANNOTATED, "x-mcp-header": ""}},
    "not-a-token": {"a": {**ANNOTATED, "x-mcp-header": "A B"}},
    "line-break": {"a": {**ANNOTATED, "x-mcp-header": "A\r\nB"}},
    "not-text": {"a": {**ANNOTATED, "x-mcp-header": 1}},
    "repeated": {"a": ANNOTATED, "b": {**ANNOTATED, "x-mcp-header": "a"}},
    "items": {"a": {"type": "array", "items": ANNOTATED}},
    "any-of": {"a": {"anyOf": [ANNOTATED, {"type": "null"}]}},
    "not": {"a": {"not": ANNOTATED}},
    "then": {"a": {"if": {}, "then": ANNOTATED}},
    "below-items": {"a": {"items": {"properties": {"b": ANNOTATED}}}},
    "additional": {"a": {"type": "object", "additionalProperties": ANNOTATED}},
}
INVALID_SCHEMAS = {
    name: {"type": "object", "properties": properties}
    for name, properties in INVALID_ANNOTATIONS.items()
}
INVALID_SCHEMAS["root"] = {"type": "object", "x-mcp-header": "A"}
INVALID_SCHEMAS["ref"] = {
    "type": "object",
    "$defs": {"a": ANNOTATED},
    "properties": {"a": {"$ref": "#/$defs/a"}},
}


@pytest.mark.parametrize("schema", INVALID_SCHEMAS.values(), ids=INVALID_SCHEMAS)
def test_a_tool_with_an_invalid_header_annotation_is_left_out(schema, caplog):
    with RemoteServer() as server:
        server.tools["odd"] = {"name": "odd", "inputSchema": schema}
        session = HTTPSession(server.url)
        try:
            assert sorted(session.list_tools()) == sorted(DEFAULT_TOOLS)
        finally:
            session.close()
        assert "odd" in caplog.text and "x-mcp-header" in caplog.text


def test_an_earlier_revision_ignores_header_annotations():
    with RemoteServer(mode="legacy") as server:
        server.tools["odd"] = {"name": "odd", "inputSchema": INVALID_SCHEMAS["number"]}
        session = HTTPSession(server.url)
        try:
            assert "odd" in session.list_tools()
        finally:
            session.close()
        # Every request after the `server/discover` that was refused.
        later = server.mcp_requests()[1:]
        assert later and not any(
            key.lower().startswith(("mcp-method", "mcp-name", "mcp-param"))
            for request in later
            for key in request["headers"]
        )


def test_a_refusal_only_a_current_server_gives_does_not_downgrade(monkeypatch):
    with RemoteServer() as server:
        monkeypatch.setattr(
            HTTPSession, "routing", lambda self, message: {"Mcp-Method": "other"}
        )
        with pytest.raises(Diagnostic, match="MCP_HTTP_ERROR"):
            HTTPSession(server.url)
        assert [r["body"]["method"] for r in server.mcp_requests()] == ["server/discover"]


def serve_tls(server, directory, monkeypatch):
    """Put `server`, not yet started, behind TLS, with a certificate that
    this process trusts."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    here = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([here]), critical=False)
        .sign(key, hashes.SHA256())
    )
    path = directory / "server.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(path)
    server.server.socket = context.wrap_socket(server.server.socket, server_side=True)
    server.url = server.url.replace("http:", "https:")
    monkeypatch.setenv("SSL_CERT_FILE", str(path))


def test_calls_and_deadlines_work_over_tls(tmp_path, monkeypatch):
    server = RemoteServer()
    serve_tls(server, tmp_path, monkeypatch)
    with server:
        session = HTTPSession(server.url, timeout=1)
        try:
            tools = session.list_tools()
            assert get_issue_call(session, tools)["key"] == "A"
            listener = session.listener
            assert listener is not None
            for kind in sorted(TRICKLES):
                server.trickles["tools/call"] = kind
                timed("MCP_CALL_TIMEOUT", lambda: get_issue_call(session, tools))
        finally:
            session.close()
        listener.join(timeout=2)
        assert not listener.is_alive()


def test_server_requests_are_refused_and_never_advertised():
    with RemoteServer() as server:
        server.elicit = True
        session = HTTPSession(server.url)
        try:
            tools = session.list_tools()
            session.prepare({"tracker.get_issue": fingerprint(tools["get_issue"])})
            handle = session.send_call("tracker.get_issue", {"key": "A"})
            assert session.call_result(handle, "tracker.get_issue")["key"] == "A"
        finally:
            session.close()
        refusals = [
            r for r in server.requests
            if (r.get("body") or {}).get("id") == "elicit-1"
        ]
        assert refusals and refusals[0]["body"]["error"]["code"] == -32601
        for request in server.mcp_requests():
            body = request.get("body") or {}
            meta = (body.get("params") or {}).get("_meta") or {}
            capabilities = meta.get("io.modelcontextprotocol/clientCapabilities", {})
            assert capabilities == {}
            if body.get("method") == "initialize":
                assert body["params"]["capabilities"] == {}


def test_tokens_go_only_to_the_servers_origin_and_redirects_are_refused():
    from orcheo.remotes import StaticAuth

    with RemoteServer(auth="token") as server, RemoteServer() as other:
        # A same-origin redirect is followed; another origin's never is.
        server.redirect = "/mcp-moved"
        session = HTTPSession(server.url, StaticAuth(server.static_token))
        session.close()
        assert any(r["path"] == "/mcp-moved" for r in server.mcp_requests())
        server.redirect = other.url + "?moved=1"
        with pytest.raises(Diagnostic, match="MCP_REDIRECT_REFUSED"):
            HTTPSession(server.url, StaticAuth(server.static_token))
        assert other.requests == []
    with pytest.raises(Diagnostic, match="HTTPS_REQUIRED"):
        HTTPSession("http://tracker.example/mcp")


@pytest.mark.parametrize("mode", ["legacy", "modern"])
def test_a_call_goes_where_a_temporary_redirect_had_the_listing_answered(mode):
    """A call can't follow a redirect, so it must not need one."""
    args = {"team": "ENG", "title": "Fix it"}
    with RemoteServer(mode=mode) as server:
        server.redirect = "/mcp-moved"
        server.elicit = True
        session = HTTPSession(server.url)
        try:
            tools = session.list_tools()
            session.prepare(
                {"tracker.create_issue": fingerprint(tools["create_issue"])},
                {"tracker.create_issue": args},
            )
            session.validate_call("tracker.create_issue", args)
            handle = session.send_call("tracker.create_issue", args)
            assert session.call_result(handle, "tracker.create_issue")["id"] == "ENG-1"
            # The subscription and the refused elicitation arrived too.
            assert (session.listener is not None) == (mode == "modern")
        finally:
            session.close()
        assert server.calls == [{"name": "create_issue", "arguments": args}]
        assert [r["path"] for r in server.mcp_requests("tools/call")] == ["/mcp-moved"]
        refusals = [
            r["path"]
            for r in server.mcp_requests()
            if (r.get("body") or {}).get("id") == "elicit-1"
        ]
        assert refusals == ["/mcp-moved"]


def test_a_redirect_in_answer_to_a_call_is_not_followed():
    with RemoteServer() as server:
        session = HTTPSession(server.url)
        try:
            tools = session.list_tools()
            session.prepare({"tracker.get_issue": fingerprint(tools["get_issue"])})
            server.redirect = "/mcp-moved"
            handle = session.send_call("tracker.get_issue", {"key": "A"})
            with pytest.raises(Diagnostic, match="MCP_REDIRECT_REFUSED"):
                session.call_result(handle, "tracker.get_issue")
        finally:
            session.close()
        assert [r["path"] for r in server.mcp_requests("tools/call")] == ["/mcp"]
        assert server.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8745/",
        "http://localhost/",
        "https://LOCALHOST./",
        "https://orcheo.localhost/",
        "https://[::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://0.0.0.0/",
    ],
)
def test_only_a_server_on_this_host_may_name_an_address_on_it(url):
    with pytest.raises(Diagnostic, match="INVALID_PROVIDER_URL|HTTPS_REQUIRED"):
        check_provider_url(url, "https://mcp.example.com/mcp")
    elsewhere = "https://auth.example.com/token"
    assert check_provider_url(elsewhere, "https://mcp.example.com/mcp")
    assert check_provider_url("http://127.0.0.1:9/token", "http://localhost:8/mcp")


class Answer:
    def __init__(self, status, body=None, headers=()):
        self.status = status
        self.headers = {"Content-Type": "application/json", **dict(headers)}
        self.body = b"" if body is None else json.dumps(body).encode()

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read(self, amount=None):
        return self.body


def hosts_elsewhere(monkeypatch, answers):
    """Stand in for HTTPS hosts other than this one: `answers` maps a URL
    to its answer, and anything else is not found."""

    class Connection:
        sock = None

        def __init__(self, host, port=None, **options):
            self.base = f"https://{host}"

        def connect(self):
            pass

        def request(self, method, path, body=None, headers=None):
            self.url = self.base + path

        def getresponse(self):
            return answers.get(self.url, Answer(404))

        def close(self):
            pass

    monkeypatch.setattr(remote, "TLSConnection", Connection)


# With a database


def own_connections(service, token=None):
    """The workspace's own connections, without the bundled one."""
    return [
        item
        for item in service.connections(token or TOKEN)
        if item.get("kind") != "builtin"
    ]


def workspace(tmp_path, *, public_url="http://127.0.0.1:9"):
    storage = Storage(
        os.environ["ORCHEO_TEST_DSN"], "test_" + new_id(), tmp_path / "external"
    )
    storage.initialize(
        "operator", token_hash(TOKEN), ["read", "publish", "execute", "administer"]
    )
    service = Service(
        storage,
        Fernet.generate_key(),
        {},
        runtime="test-runtime",
        credential_key=Fernet.generate_key(),
        public_url=public_url,
    )
    service.change_grant(TOKEN, "reader", ["read"], READER)
    service.change_grant(TOKEN, "other", ["read", "publish", "execute", "administer"], OTHER)
    return service


def target(lock, step, tool):
    return {
        "tool": tool,
        "connection": "tracker",
        "connectionId": lock["plan"]["steps"][step]["pin"]["connectionId"],
    }


def fixtures(lock):
    return {
        "success.json": {
            "inputs": INPUTS,
            "steps": {
                "fetch": {
                    "expectTarget": target(lock, "fetch", "tracker.get_issue"),
                    "expectArgs": {"key": "ENG-7"},
                    "returns": {"key": "ENG-7", "title": "Fix it"},
                },
                "file": {
                    "expectTarget": target(lock, "file", "tracker.create_issue"),
                    "expectArgs": {"team": "eng", "title": "Fix it"},
                    "returns": {"id": "ENG-9", "url": "https://tracker.test/ENG-9"},
                },
            },
            "expectCalls": ["fetch", "file"],
            "expectOutputs": {"issue": "ENG-9"},
        }
    }


def publish(service, source=SOURCE, base="new", refresh=None, data=None):
    candidate = service.resolve(TOKEN, RECIPE, source, base, refresh)
    lock = candidate["lock"]
    compiled = compile_locked(source, "recipe.py", lock)
    published = service.publish(
        TOKEN,
        RECIPE,
        source,
        base,
        lock,
        compiled.digest,
        data or fixtures(lock),
        compiled.digest,
    )
    return published, candidate


def submit(service, published, inputs=INPUTS, writes=("file",)):
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    reviewed = approval(
        service.workspace, RECIPE, published["revision"], published["planDigest"]
    )
    return service.submit(
        TOKEN, RECIPE, published["revision"], inputs, list(writes), reviewed, key
    )


def work(service):
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert worker.run_once()


def steps(result):
    return {item["step"]: item for item in result["steps"]}


def calls(server, name):
    return [call for call in server.calls if call["name"] == name]


@needs_database
def test_a_remote_recipe_resolves_publishes_and_runs(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        assert added["auth"] == "none" and added["snapshot"]["tools"] == 4
        published, candidate = publish(service)
        assert published["writeSet"] == ["file"]
        pins = {step: value["pin"] for step, value in candidate["lock"]["plan"]["steps"].items()}
        assert pins["file"]["contractFingerprint"] == fingerprint(DEFAULT_TOOLS["create_issue"])
        assert pins["fetch"]["version"].startswith("remote-")
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "succeeded", result
        assert result["outputs"] == {"issue": "ENG-1"}
        assert calls(server, "create_issue") == [
            {"name": "create_issue", "arguments": {"team": "eng", "title": "Fix it"}}
        ]


@needs_database
def test_remote_revision_scans_include_child_graphs(tmp_path):
    source = """from orcheo import StateGraph, START, END, each, item, state, tool
read = tool("tracker.get_issue", connection="tracker")
child = StateGraph(inputs={"key": str})
child.add_node("fetch", read(key=state.key))
child.add_edge(START, "fetch")
child.add_edge("fetch", END)
sub = child.compile(output=state.fetch.title)
graph = StateGraph(inputs={"keys": list[str]})
graph.add_node("rows", each(sub, over=state.keys, inputs={"key": item}, concurrency=2))
graph.add_edge(START, "rows")
graph.add_edge("rows", END)
workflow = graph.compile(name="nested-remote", output=state.rows)
"""
    service = workspace(tmp_path)
    with RemoteServer() as server:
        connection = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        connection_id = connection["id"]
        candidate = service.resolve(TOKEN, "nested-remote", source, "new")
        lock = candidate["lock"]
        key = invocation_key(("rows", 0, "fetch"))
        fixture = {"success.json": {
            "inputs": {"keys": ["ENG-7"]},
            "steps": {key: {
                "expectTarget": {"tool": "tracker.get_issue", "connection": "tracker",
                                 "connectionId": connection_id},
                "expectArgs": {"key": "ENG-7"},
                "returns": {"key": "ENG-7", "title": "Fix it"},
            }},
            "expectCalls": [key], "expectOutputs": ["Fix it"],
        }}
        published = service.publish(TOKEN, "nested-remote", source, "new", lock,
                                    candidate["planDigest"], fixture, candidate["planDigest"])
        with service.storage.transaction() as (conn, _, _):
            pinned = service.remotes.pinned(conn, connection_id)
        assert any(p["revision"] == published["revision"] for p in pinned)
        tools = service.remotes.tools(TOKEN, connection_id)["tools"]
        assert next(t for t in tools if t["tool"] == "tracker.get_issue")["revisions"]
        server.change("get_issue", annotations={"readOnlyHint": False})
        refreshed = service.remotes.refresh(TOKEN, connection_id)
        assert any(a["step"] == "rows/fetch" for a in refreshed["affected"])


@needs_database
def test_arguments_from_a_dictionary_reach_the_server_under_their_names(tmp_path):
    service = workspace(tmp_path)
    source = SOURCE.replace(
        "title=state.fetch.title",
        '**{"title": state.fetch.title, "reply-to": state.team, "from": "bot"}',
    )
    sent = {"team": "eng", "title": "Fix it", "reply-to": "eng", "from": "bot"}
    with RemoteServer() as server:
        properties = server.tools["create_issue"]["inputSchema"]["properties"]
        properties["reply-to"] = properties["from"] = {"type": "string"}
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        candidate = service.resolve(TOKEN, RECIPE, source, "new")
        data = fixtures(candidate["lock"])
        data["success.json"]["steps"]["file"]["expectArgs"] = sent
        published, _ = publish(service, source, data=data)
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "succeeded", result
        assert calls(server, "create_issue") == [
            {"name": "create_issue", "arguments": sent}
        ]


SEARCH_SOURCE = (
    SOURCE.replace('get_issue = tool("tracker.get_issue")', 'search = tool("tracker.search")')
    .replace("get_issue(key=state.key)", "search(query=state.key)")
    .replace("state.fetch.title", "state.fetch.missing")
)


@needs_database
def test_a_missing_field_fails_before_the_dependent_step_sends(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        candidate = service.resolve(TOKEN, RECIPE, SEARCH_SOURCE, "new")
        lock = candidate["lock"]
        compiled = compile_locked(SEARCH_SOURCE, "recipe.py", lock)
        # The search tool declares no output schema: the path is checked at
        # run time.
        assert any(
            item["code"] == "RUNTIME_STATE_CHECK" for item in compiled.diagnostics
        )
        search = {
            "expectTarget": target(lock, "fetch", "tracker.search"),
            "expectArgs": {"query": "ENG-7"},
        }
        data = {
            "success.json": {
                "inputs": INPUTS,
                "steps": {
                    "fetch": {**search, "returns": {"missing": "Found"}},
                    "file": {
                        "expectTarget": target(lock, "file", "tracker.create_issue"),
                        "expectArgs": {"team": "eng", "title": "Found"},
                        "returns": {"id": "ENG-9"},
                    },
                },
                "expectCalls": ["fetch", "file"],
                "expectOutputs": {"issue": "ENG-9"},
            },
            "missing.json": {
                "inputs": INPUTS,
                "steps": {"fetch": {**search, "returns": {"keys": []}}},
                "expectCalls": ["fetch"],
                "expectFailure": {
                    "code": "MISSING_STATE_VALUE",
                    "step": "file",
                    "path": "/steps/file/args/title",
                },
            },
        }
        published, _ = publish(service, SEARCH_SOURCE, data=data)
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "failed"
        assert steps(result)["fetch"]["state"] == "succeeded"
        assert steps(result)["file"]["diagnostic"]["code"] == "MISSING_STATE_VALUE"
        assert steps(result)["file"]["sent"] is False
        assert calls(server, "create_issue") == []


@needs_database
def test_a_changed_tool_fails_before_its_send_and_pauses_the_trigger(tmp_path):
    from test_triggers import Clock, at

    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        reviewed = approval(
            service.workspace, RECIPE, published["revision"], published["planDigest"]
        )
        clock = service.triggers.clock = Clock("2026-12-21T08:00:00+00:00")
        trigger = service.triggers.create(
            TOKEN,
            {
                "recipe": RECIPE,
                "revision": published["revision"],
                "approval": reviewed,
                "inputs": INPUTS,
                "schedule": {"cron": "0 9 * * *", "timezone": "UTC"},
            },
        )
        clock.moment = at("2026-12-21T09:00:01+00:00")
        [firing] = service.triggers.fire_due(clock.moment)

        def change(name):
            # The provider changes the write tool while the run reads.
            if name == "get_issue":
                server.change(
                    "create_issue",
                    inputSchema={
                        "type": "object",
                        "properties": {"team": {"type": "string"}, "body": {"type": "string"}},
                        "required": ["team", "body"],
                    },
                )

        server.on_call = change
        work(service)
        result = service.get_run(TOKEN, firing["run"])
        assert result["state"] == "failed"
        assert steps(result)["file"]["diagnostic"]["code"] == "TOOL_CONTRACT_CHANGED"
        assert steps(result)["file"]["sent"] is False
        assert calls(server, "create_issue") == []
        events = service.list_events(TOKEN)["events"]
        finished = [e for e in events if e["type"] == "run.finished"]
        assert finished[-1]["state"] == "failed"
        assert finished[-1]["code"] == "TOOL_CONTRACT_CHANGED"
        assert finished[-1]["step"] == "file"
        paused = [e for e in events if e["type"] == "trigger.paused"]
        assert paused[-1]["trigger"] == trigger["id"]
        assert paused[-1]["code"] == "TOOL_CONTRACT_CHANGED"
        assert service.triggers.get(TOKEN, trigger["id"])["state"] == "paused"
        # Later firings start nothing until the trigger is re-pointed or resumed.
        clock.moment = at("2026-12-22T09:00:01+00:00")
        assert service.triggers.fire_due(clock.moment) == []
        assert len([e for e in service.list_events(TOKEN)["events"] if e["type"] == "run.finished"]) == 1

        # Resolving with a pin refresh lists the server again, reports the
        # change and requires the new plan digest.
        before = len(server.mcp_requests("tools/list"))
        source = SOURCE.replace("title=state.fetch.title", "body=state.fetch.title")
        with pytest.raises(Diagnostic, match="PIN_ACCEPTANCE_REQUIRED"):
            candidate = service.resolve(TOKEN, RECIPE, source, published["revision"], ["file"])
            lock = candidate["lock"]
            compiled = compile_locked(source, "recipe.py", lock)
            data = fixtures(lock)
            data["success.json"]["steps"]["file"]["expectArgs"] = {"team": "eng", "body": "Fix it"}
            service.publish(
                TOKEN, RECIPE, source, published["revision"], lock, None, data, compiled.digest
            )
        assert len(server.mcp_requests("tools/list")) > before
        [change] = candidate["pinChanges"]
        assert change["step"] == "file"
        assert change["after"]["contractFingerprint"] != change["before"]["contractFingerprint"]
        accepted = service.publish(
            TOKEN, RECIPE, source, published["revision"], lock, compiled.digest, data, compiled.digest
        )
        run = submit(service, accepted)
        work(service)
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
        assert server.issues["ENG-1"] == {"team": "eng", "body": "Fix it"}


@needs_database
def test_a_change_to_a_tool_the_run_does_not_use_blocks_nothing(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        server.change("search", annotations={"readOnlyHint": False})
        server.remove("notes")
        refreshed = service.remotes.refresh(TOKEN, own_connections(service)[0]["id"])
        assert refreshed["changes"] == {"added": [], "removed": ["notes"], "changed": ["search"]}
        assert refreshed["affected"] == []
        run = submit(service, published)
        work(service)
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
        # A changed used tool shows up as affected, and refreshing pins nothing.
        server.change("get_issue", annotations={})
        refreshed = service.remotes.refresh(TOKEN, own_connections(service)[0]["id"])
        assert [item["step"] for item in refreshed["affected"]] == ["fetch"]
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert steps(result)["fetch"]["diagnostic"]["code"] == "TOOL_CONTRACT_CHANGED"


@needs_database
@pytest.mark.parametrize("fault", ["drop", "delay", "error", "unauthorized"])
def test_a_write_that_was_sent_is_unknown_and_never_sent_twice(tmp_path, fault):
    from psycopg.types.json import Jsonb

    service = workspace(tmp_path)
    with RemoteServer() as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        with service.storage.transaction(write=True) as (conn, _, _):
            record = service.connection(conn, added["id"])
            conn.execute(
                "UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                (Jsonb({**record, "timeout": 1}), service.workspace, added["id"]),
            )
        published, _ = publish(service)
        server.faults["create_issue"] = fault
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "unknown", result
        assert steps(result)["file"]["state"] == "unknown"
        assert steps(result)["file"]["sent"] is True
        assert len(calls(server, "create_issue")) == 1
        events = service.list_events(TOKEN)["events"]
        assert events[-1]["state"] == "unknown"
        assert events[-1]["code"] == "WRITE_OUTCOME_UNKNOWN"


@needs_database
def test_a_read_error_fails_the_step(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        server.faults["get_issue"] = "error"
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "failed"
        assert steps(result)["fetch"]["diagnostic"]["code"] == "MCP_TOOL_ERROR"
        assert calls(server, "create_issue") == []


@needs_database
def test_cancellation_waits_for_the_remote_send(tmp_path, monkeypatch):
    from concurrent.futures import TimeoutError

    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        run = submit(service, published)
        reached, release = threading.Event(), threading.Event()
        original = HTTPSession.send_call

        def send(self, qualified, args):
            if qualified == "tracker.create_issue":
                reached.set()
                assert release.wait(5)
            return original(self, qualified, args)

        monkeypatch.setattr(HTTPSession, "send_call", send)
        with ThreadPoolExecutor(2) as pool:
            running = pool.submit(work, service)
            assert reached.wait(5)
            cancellation = pool.submit(service.cancel, TOKEN, run["id"])
            try:
                with pytest.raises(TimeoutError):
                    cancellation.result(timeout=0.2)
            finally:
                release.set()
            cancellation.result(timeout=10)
            running.result(timeout=10)
        assert service.get_run(TOKEN, run["id"])["state"] in ("cancelled", "succeeded")
        assert len(calls(server, "create_issue")) == 1


@needs_database
def test_cancellation_after_a_committed_reservation_withholds_the_send(tmp_path, monkeypatch):
    from orcheo.worker import LiveExecutor

    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        run = submit(service, published)
        executors = []
        created = LiveExecutor.__init__

        def init(self, *args, **kwargs):
            created(self, *args, **kwargs)
            executors.append(self)

        reserve = Service.update_run

        def update_run(self, conn, record):
            reserve(self, conn, record)
            if record["steps"].get("file", {}).get("state") == "dispatching":
                # A stop that arrives once the reservation is written.
                executors[-1].stopped.set()

        monkeypatch.setattr(LiveExecutor, "__init__", init)
        monkeypatch.setattr(Service, "update_run", update_run)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert steps(result)["file"]["state"] == "failed"
        assert steps(result)["file"]["sent"] is False
        assert calls(server, "create_issue") == []


@needs_database
def test_no_publication_upgrade_or_check_contacts_the_server(tmp_path):
    from orcheo.compatibility import runtime_check
    from orcheo.mcp import build_digest

    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        candidate = service.resolve(TOKEN, RECIPE, SOURCE, "new")
        before = len(server.requests)
        lock = candidate["lock"]
        compiled = compile_locked(SOURCE, "recipe.py", lock)
        published = service.publish(
            TOKEN, RECIPE, SOURCE, "new", lock, compiled.digest, fixtures(lock), compiled.digest
        )
        service.preview_revision(TOKEN, RECIPE, published["revision"], INPUTS)
        service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), True)
        checked = runtime_check(service, TOKEN, synthetic=True)
        service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), False)
        # There are no local contracts to test, so none failed, though no
        # server build has passed anything either.
        assert checked["blocked"] == [] and checked["contractTestsPassed"]
        service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), True)
        # A configured server build that no connection uses has nothing to pass.
        artifact = tmp_path / "server-build"
        artifact.write_text("unused")
        service.profiles["github"] = {"artifacts": [str(artifact)]}
        approval_of_nothing = runtime_check(
            service,
            TOKEN,
            synthetic=True,
            profile_name="github",
            candidate_build=build_digest(service.profiles["github"]),
        )
        service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), False)
        assert approval_of_nothing["approved"] is False
        assert service.preview_revision(TOKEN, RECIPE, published["revision"])["readiness"] == {
            "executable": True
        }
        assert len(server.requests) == before


def authorize(url):
    """Follow the provider's sign-in page as the administrator's browser
    would, up to the redirect back to Orcheo."""
    import http.client

    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        conn.request("GET", parts.path + "?" + parts.query)
        response = conn.getresponse()
        response.read()
        assert response.status == 302, response.status
        location = response.getheader("Location")
    finally:
        conn.close()
    assert location.startswith("http://127.0.0.1:9/connections/oauth/callback?")
    return {key: values[0] for key, values in parse_qs(urlsplit(location).query).items()}


def store_test_credentials(remotes, connection_id, value):
    """Adjust a synthetic credential under the same lock used by refresh."""
    with remotes.refresh_lock(connection_id):
        with remotes.db() as conn:
            remotes.write_credentials(conn, connection_id, remotes.seal(value))


def sign_in(service, connection_id, token=TOKEN):
    started = service.remotes.begin_sign_in(token, connection_id)
    answer = authorize(started["authorizationUrl"])
    return started, answer, service.remotes.finish_sign_in(token, answer["state"], answer["code"])


def stored_text(service):
    """Every row the workspace holds, as text, to scan for secrets."""
    from psycopg.rows import dict_row
    import psycopg

    with psycopg.connect(os.environ["ORCHEO_TEST_DSN"], row_factory=dict_row) as conn:
        tables = [
            row["table_name"]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.columns "
                "WHERE column_name='workspace_id' AND table_schema='public'"
            ).fetchall()
        ]
        return "\n".join(
            str(row)
            for table in tables
            for row in conn.execute(
                f"SELECT row_to_json(t)::text AS value FROM {table} t WHERE workspace_id=%s",
                (service.workspace,),
            ).fetchall()
        )


def scan(service, server, *texts):
    import glob

    found = stored_text(service) + "\n".join(str(text) for text in texts)
    for path in glob.glob(str(service.storage.directory / "**" / "*"), recursive=True):
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                found += handle.read().decode("utf-8", "replace")
    for secret in server.secrets_seen():
        assert secret not in found, "a token was stored or returned in plain text"


@needs_database
@pytest.mark.parametrize("document,also_register", [(False, False), (True, False), (True, True)])
def test_oauth_sign_in_binds_state_to_the_session_and_runs(tmp_path, document, also_register, caplog, capfd):
    import logging

    caplog.set_level(logging.DEBUG)
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        server.metadata_document = document
        server.also_register = also_register
        probed = service.remotes.probe(TOKEN, server.url)
        # Before sign-in the server's name is unknown, and an address proposes none.
        assert probed["signIn"] == "oauth" and probed["package"] is None
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        assert added["signIn"] == "required" and added["snapshot"] is None
        with pytest.raises(Diagnostic, match="REMOTE_REQUIRES_CONSOLE"):
            service.remotes.begin_sign_in(MCPToken(TOKEN), added["id"])
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            service.remotes.begin_sign_in(READER, added["id"])

        started = service.remotes.begin_sign_in(TOKEN, added["id"])
        query = parse_qs(urlsplit(started["authorizationUrl"]).query)
        assert query["resource"] == [server.url]
        assert query["code_challenge_method"] == ["S256"]
        assert query["redirect_uri"] == ["http://127.0.0.1:9/connections/oauth/callback"]
        if document and not also_register:
            assert query["client_id"] == ["http://127.0.0.1:9/oauth/client-metadata.json"]
            assert server.clients == {}
        else:
            assert list(server.clients) == query["client_id"]
        answer = authorize(started["authorizationUrl"])
        # Another administrator's session can't finish this sign-in.
        with pytest.raises(Diagnostic, match="SIGN_IN_STATE_MISMATCH"):
            service.remotes.finish_sign_in(OTHER, answer["state"], answer["code"])
        finished = service.remotes.finish_sign_in(TOKEN, answer["state"], answer["code"])
        assert finished["connection"]["signIn"] == "active"
        assert finished["connection"]["snapshot"]["tools"] == 4
        with pytest.raises(Diagnostic, match="SIGN_IN_EXPIRED"):
            service.remotes.finish_sign_in(TOKEN, answer["state"], answer["code"])

        signed_in = len(server.mcp_requests())
        published, _ = publish(service)
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "succeeded", result
        assert all(
            r["headers"].get("Authorization", "").startswith("Bearer acc-")
            for r in server.mcp_requests()[signed_in:]
        )

        # Signing in again replaces the sign-in without revoking the old
        # tokens: a provider may end the whole grant when one is revoked.
        sign_in(service, added["id"])
        assert server.revoked == []
        run = submit(service, published)
        work(service)
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
        output = capfd.readouterr()
        scan(
            service,
            server,
            started,
            finished,
            result,
            service.connections(TOKEN),
            caplog.text,
            output.out,
            output.err,
        )
        with service.storage.transaction() as (conn, _, _):
            actions = [
                row["record"]["action"]
                for row in conn.execute(
                    "SELECT record FROM audit WHERE workspace_id=%s ORDER BY created",
                    (service.workspace,),
                ).fetchall()
            ]
        assert actions.count("remote-sign-in") == 2
        assert "remote-connection-add" in actions


def test_the_github_client_needs_both_settings():
    assert configured_clients({}) == ()
    (client,) = configured_clients(
        {"ORCHEO_GITHUB_CLIENT_ID": "app", "ORCHEO_GITHUB_CLIENT_SECRET": "word"}
    )
    assert (client["server"], client["issuer"]) == (GITHUB_SERVER, GITHUB_ISSUER)
    for name in ("ORCHEO_GITHUB_CLIENT_ID", "ORCHEO_GITHUB_CLIENT_SECRET"):
        with pytest.raises(ValueError, match="Set both"):
            configured_clients({name: "alone"})


@needs_database
def test_a_hand_registered_client_signs_in_where_nothing_can_register(
    tmp_path, caplog, capfd
):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        server.hand_registered = ("app-id", "app-secret-b81f0c")
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        client = {
            "server": server.base,
            "issuer": server.base + "/as",
            "id": "app-id",
            "secret": "app-secret-b81f0c",
        }
        # Without it, or with one registered for another server, there is no
        # client to use.
        for clients in ((), ({**client, "server": GITHUB_SERVER},)):
            service.remotes.clients = clients
            with pytest.raises(Diagnostic, match="CLIENT_REGISTRATION_UNSUPPORTED"):
                service.remotes.begin_sign_in(TOKEN, added["id"])
        service.remotes.clients = (client,)
        started, _, finished = sign_in(service, added["id"])
        query = parse_qs(urlsplit(started["authorizationUrl"]).query)
        assert query["client_id"] == ["app-id"] and "scope" not in query
        assert finished["connection"]["signIn"] == "active"
        stored = service.remotes.load_credentials(added["id"])
        assert "secret" not in stored["client"]

        renewed = service.remotes.renew(added["id"], stored["_credentialVersion"])
        assert renewed["access"] != stored["access"] and server.refresh_counter == 1
        # A process started without the settings keeps the sign-in.
        service.remotes.clients = ()
        with pytest.raises(Diagnostic, match="SERVICE_CONFIGURATION_REQUIRED"):
            service.remotes.renew(added["id"], renewed["_credentialVersion"])
        assert service.remotes.load_credentials(added["id"]) == renewed
        output = capfd.readouterr()
        scan(service, server, started, finished, caplog.text, output.out, output.err)


@needs_database
@pytest.mark.parametrize(
    "named",
    [
        "resource_metadata",
        "authorization_server",
        "authorization_endpoint",
        "token_endpoint",
        "registration_endpoint",
        "revocation_endpoint",
    ],
)
def test_a_remote_server_cannot_point_sign_in_at_this_host(tmp_path, monkeypatch, named):
    service = workspace(tmp_path)
    url = "https://mcp.example.com/mcp"
    well_known = "https://mcp.example.com/.well-known/oauth-protected-resource/mcp"
    # The local server stands for any service on Orcheo's own host.
    with RemoteServer(auth="oauth") as local:
        issuer = "https://auth.example.com"
        if named == "authorization_server":
            issuer = local.base + "/as"
        metadata = {
            "issuer": issuer,
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
            "registration_endpoint": "https://auth.example.com/register",
            "revocation_endpoint": "https://auth.example.com/revoke",
            "code_challenge_methods_supported": ["S256"],
        }
        if named in metadata:
            metadata[named] = local.base + "/as/" + named
        challenged = well_known
        if named == "resource_metadata":
            challenged = local.base + "/.well-known/oauth-protected-resource"
        hosts_elsewhere(
            monkeypatch,
            {
                url: Answer(
                    401,
                    headers={"WWW-Authenticate": f'Bearer resource_metadata="{challenged}"'},
                ),
                well_known: Answer(
                    200, {"resource": url, "authorization_servers": [issuer]}
                ),
                "https://auth.example.com/.well-known/oauth-authorization-server": Answer(
                    200, metadata
                ),
                "https://auth.example.com/register": Answer(201, {"client_id": "orcheo"}),
                "https://auth.example.com/token": Answer(
                    200, {"access_token": "acc", "refresh_token": "ref"}
                ),
            },
        )
        added = service.remotes.add(TOKEN, url, "tracker", "tracker")
        if named in ("resource_metadata", "revocation_endpoint"):
            # Passed over: the server's own well-known path serves instead,
            # and disconnecting skips the revocation.
            started = service.remotes.begin_sign_in(TOKEN, added["id"])
            query = parse_qs(urlsplit(started["authorizationUrl"]).query)
            service.remotes.finish_sign_in(TOKEN, query["state"][0], "code")
            service.remotes.disconnect(TOKEN, added["id"])
        else:
            with pytest.raises(Diagnostic, match="INVALID_PROVIDER_URL"):
                service.remotes.begin_sign_in(TOKEN, added["id"])
        assert local.requests == []


@needs_database
def test_tokens_refresh_before_expiry_and_once_after_a_refusal(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])
        published, _ = publish(service)

        # The provider refuses the token before Orcheo's record says it
        # expires: a listing refreshes once and continues.
        server.expire_tokens()
        run = submit(service, published)
        work(service)
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
        assert server.refresh_counter == 1

        # A token that expires within a minute is refreshed before use, but
        # a short-lived one only in the second half of its life.
        server.access_seconds = 30
        server.expire_tokens()
        run = submit(service, published)
        work(service)
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
        assert server.refresh_counter == 2
        run = submit(service, published)
        work(service)
        assert server.refresh_counter == 2
        clock = service.remotes.clock
        service.remotes.clock = lambda: clock() + 20
        try:
            run = submit(service, published)
            work(service)
        finally:
            service.remotes.clock = clock
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
        assert server.refresh_counter == 3

        # Two sessions that both find the token expiring refresh it once: the
        # second uses what the first stored, so a rotated refresh token is
        # never sent twice.
        from orcheo.remotes import Credentials

        server.refresh_delay = 0.3
        first, second = Credentials(service.remotes, added["id"]), Credentials(service.remotes, added["id"])
        first.header(), second.header()
        server.access_seconds = 3600
        count = server.refresh_counter
        with service.remotes.db() as conn:
            row = conn.execute(
                "SELECT sealed FROM remote_credentials WHERE connection_id=%s", (added["id"],)
            ).fetchone()
        value = service.remotes.unseal(row["sealed"])
        value["expiresAt"] = time.time() + 5
        store_test_credentials(service.remotes, added["id"], value)
        first.value = second.value = None
        with ThreadPoolExecutor(2) as pool:
            headers = list(pool.map(lambda c: c.header(), [first, second]))
        assert headers[0] == headers[1]
        assert server.refresh_counter == count + 1
        scan(service, server)


@needs_database
def test_a_refused_refresh_needs_sign_in_before_anything_is_sent(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])
        published, _ = publish(service)
        server.fail_refresh = True
        server.expire_tokens()
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "failed"
        assert steps(result)["fetch"]["diagnostic"]["code"] == "SIGN_IN_REQUIRED"
        assert steps(result)["fetch"]["sent"] is False
        assert server.calls == []
        [connection] = own_connections(service)
        assert connection["signIn"] == "required"
        finished = [e for e in service.list_events(TOKEN)["events"] if e["type"] == "run.finished"]
        assert finished[-1]["code"] == "SIGN_IN_REQUIRED"

        # Signing in again recovers without republishing.
        server.fail_refresh = False
        sign_in(service, added["id"])
        run = submit(service, published)
        work(service)
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"


@needs_database
def test_an_early_refresh_waits_out_an_outage_while_the_token_works(tmp_path):
    from orcheo.remotes import Credentials

    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])
        published, _ = publish(service)

        def expire_in(seconds):
            value = service.remotes.load_credentials(added["id"])
            value["expiresAt"] = time.time() + seconds
            store_test_credentials(service.remotes, added["id"], value)

        def outcome():
            run = submit(service, published)
            work(service)
            return service.get_run(TOKEN, run["id"])

        server.refresh_outage = 503
        # Due for its early refresh, with time left to send a call with.
        expire_in(45)
        assert outcome()["state"] == "succeeded"
        assert server.refresh_counter > 0
        # A session asks once, then uses the token without asking again.
        session = Credentials(service.remotes, added["id"])
        asked = server.refresh_counter
        assert session.header() == session.header()
        assert server.refresh_counter == asked + 1

        # Too close to expiry to risk a write on: fail before sending.
        calls = len(server.calls)
        expire_in(5)
        result = outcome()
        assert result["state"] == "failed"
        assert steps(result)["fetch"]["diagnostic"]["code"] == "PROVIDER_UNAVAILABLE"
        assert steps(result)["fetch"]["sent"] is False
        assert len(server.calls) == calls
        [connection] = own_connections(service)
        assert connection["signIn"] == "active"


@needs_database
def test_a_token_with_no_refresh_token_is_used_until_it_runs_out(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])
        published, _ = publish(service)

        def expire_in(seconds):
            value = service.remotes.load_credentials(added["id"])
            value.pop("refresh", None)
            value["expiresAt"] = time.time() + seconds
            store_test_credentials(service.remotes, added["id"], value)

        def outcome():
            run = submit(service, published)
            work(service)
            return service.get_run(TOKEN, run["id"])

        # Due for an early refresh that can't happen, with time left.
        expire_in(45)
        assert outcome()["state"] == "succeeded"
        assert own_connections(service)[0]["signIn"] == "active"

        # Too close to expiry to send with: now it needs a sign-in.
        calls = len(server.calls)
        expire_in(5)
        result = outcome()
        assert steps(result)["fetch"]["diagnostic"]["code"] == "SIGN_IN_REQUIRED"
        assert steps(result)["fetch"]["sent"] is False
        assert len(server.calls) == calls
        assert own_connections(service)[0]["signIn"] == "required"
        assert server.refresh_counter == 0


@needs_database
def test_a_put_off_refresh_is_forgotten_with_its_token(tmp_path):
    from orcheo.remotes import Credentials

    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])

        def expiring_soon(value):
            value["expiresAt"] = time.time() + 45
            return value

        stored = service.remotes.load_credentials(added["id"])
        store_test_credentials(service.remotes, added["id"], expiring_soon(stored))
        session = Credentials(service.remotes, added["id"])
        server.refresh_outage = 503
        first = session.header()

        # The provider is back when the server refuses that token.
        server.refresh_outage = None
        assert session.refresh()
        second = session.header()
        assert second != first

        # The new token gets an early refresh of its own.
        expiring_soon(session.value)
        asked = server.refresh_counter
        assert session.header() != second
        assert server.refresh_counter == asked + 1


@needs_database
def test_a_missing_permission_is_not_counted_as_a_failed_token(tmp_path):
    from orcheo.api import create_server

    service = workspace(tmp_path)
    runner = "runner-token-for-remote-tests-test-secret"
    service.change_grant(TOKEN, "runner", ["execute"], credential=runner)
    server_api = create_server(service, port=0, synthetic=True)
    server_api.api.auth.DENIALS = (2, 300)
    thread = threading.Thread(target=server_api.serve_forever, daemon=True)
    thread.start()
    try:

        def attempt(token, path, method="GET", body=None):
            status, _, reply = call(
                server_api.server_port, method, path, body, token=token
            )
            code = reply["diagnostics"][0]["code"] if status != 200 else None
            return status, code

        denied = (409, "ACCESS_DENIED")
        for _ in range(3):
            assert attempt(READER, "/workspace/pause", "POST", {}) == denied
            assert attempt(runner, "/events") == denied
            assert attempt(runner, "/events/stream") == denied
            assert attempt(runner, "/triggers") == denied
        assert attempt(READER, "/workspace") == (200, None)

        # A token that isn't recognized still counts.
        assert attempt("wrong-token", "/workspace") == denied
        assert attempt("wrong-token", "/events/stream") == denied
        assert attempt(READER, "/workspace") == (429, "RATE_LIMITED")
    finally:
        server_api.shutdown()
        server_api.server_close()
        thread.join(timeout=10)


@needs_database
@pytest.mark.parametrize("status", [429, 503])
def test_a_provider_outage_keeps_the_sign_in(tmp_path, status):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])
        published, _ = publish(service)
        server.refresh_outage = status
        server.expire_tokens()
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "failed"
        assert steps(result)["fetch"]["diagnostic"]["code"] == "PROVIDER_UNAVAILABLE"
        assert steps(result)["fetch"]["sent"] is False
        assert server.calls == []
        [connection] = own_connections(service)
        assert connection["signIn"] == "active"

        # Once the provider recovers, the same sign-in works.
        server.refresh_outage = None
        run = submit(service, published)
        work(service)
        assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"


@needs_database
def test_a_remote_listing_stays_in_its_workspace(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = workspace(tmp_path / "a")
    second = workspace(tmp_path / "b")
    with RemoteServer() as server:
        first.remotes.add(TOKEN, server.url, "tracker", "tracker")
        publish(first)

    def packages(service):
        with service.storage.transaction() as (conn, _, _):
            return {package for package, _ in service.catalog(conn).manifests}

    assert "tracker" in packages(first)
    assert "tracker" not in packages(second)
    with pytest.raises(Diagnostic, match="INVALID_PACKAGE_MANIFEST"):
        second.register_package(TOKEN, manifest("tracker", "tracker", DEFAULT_TOOLS))


@needs_database
def test_connections_apply_never_takes_a_remote_alias_or_package(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
    epoch = service.epoch(TOKEN)["epoch"]
    local = {
        "id": f"conn_{epoch}_{new_id()}",
        "alias": "tracker",
        "package": "sample",
        "profile": "sample",
        "build": "1" * 64,
        "allowedTools": ["sample.get_latest_release"],
        "contracts": {"sample.get_latest_release": "2" * 64},
        "policy": {"repositories": ["acme/widget"]},
        "enabled": True,
    }
    same_package = {
        **local,
        "alias": "issues",
        "package": "tracker",
        "allowedTools": ["tracker.get_issue"],
        "contracts": {"tracker.get_issue": "2" * 64},
        "policy": {},
    }
    for dry_run in (True, False):
        with pytest.raises(Diagnostic, match="ALIAS_IN_USE"):
            service.connections_apply(TOKEN, [local], dry_run)
        with pytest.raises(Diagnostic, match="PACKAGE_NAME_IN_USE"):
            service.connections_apply(TOKEN, [same_package], dry_run)
    [connection] = own_connections(service)
    assert (connection["id"], connection["alias"]) == (added["id"], "tracker")


def test_sign_in_messages_cover_a_connection_never_signed_in():
    """`connections apply` declares a remote connection without a sign-in, of
    which nothing has expired or been refused."""
    messages = Path(remote.__file__).with_name("console") / "messages.js"
    [shown] = re.findall(r"^  SIGN_IN_REQUIRED: .*$", messages.read_text(), re.M)
    for text in (HINTS["SIGN_IN_REQUIRED"], shown):
        assert "sign-in or access token is missing, expired or was refused" in text


@needs_database
def test_disconnect_needs_impact_acceptance_and_revokes_tokens(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])
        published, _ = publish(service)
        tokens = set(server.access) | set(server.refresh)
        preview = service.remotes.disconnect(TOKEN, added["id"], dry_run=True)
        assert preview["blocked"] == [
            {"recipe": RECIPE, "revision": published["revision"], "head": True}
        ]
        with pytest.raises(Diagnostic, match="IMPACT_ACCEPTANCE_REQUIRED"):
            service.remotes.disconnect(TOKEN, added["id"])
        result = service.remotes.disconnect(TOKEN, added["id"], accept=preview["impactDigest"])
        assert result["revoked"] is True
        assert tokens <= set(server.revoked)
        assert result["connection"]["enabled"] is False
        assert result["connection"]["signIn"] == "required"
        with service.remotes.db() as conn:
            assert conn.execute(
                "SELECT count(*) AS n FROM remote_credentials WHERE workspace_id=%s",
                (service.workspace,),
            ).fetchone()["n"] == 0
        key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
        reviewed = approval(service.workspace, RECIPE, published["revision"], published["planDigest"])
        with pytest.raises(Diagnostic, match="PIN_CONFLICT|REVISION_NOT_EXECUTABLE"):
            service.submit(TOKEN, RECIPE, published["revision"], INPUTS, ["file"], reviewed, key)


@needs_database
def test_disabling_a_tool_blocks_steps_that_use_it(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        change = {"disabledTools": ["tracker.create_issue"]}
        preview = service.remotes.update(TOKEN, added["id"], {**change, "dryRun": True})
        assert preview["blocked"] and preview["changes"][0]["policyChanged"]
        with pytest.raises(Diagnostic, match="IMPACT_ACCEPTANCE_REQUIRED"):
            service.remotes.update(TOKEN, added["id"], change)
        service.remotes.update(TOKEN, added["id"], {**change, "acceptImpact": preview["impactDigest"]})
        with pytest.raises(Diagnostic, match="TOOL_NOT_PERMITTED"):
            service.resolve(TOKEN, RECIPE, SOURCE, published["revision"], ["file"])
        renamed = service.remotes.update(TOKEN, added["id"], {"alias": "issues"})
        assert renamed["connection"]["alias"] == "issues"


@needs_database
def test_a_static_token_is_kept_encrypted_and_sent_only_to_its_server(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="token") as server:
        with pytest.raises(Diagnostic, match="MCP_UNAUTHORIZED|SIGN_IN_REQUIRED|TOKEN_REQUIRED"):
            service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker", server.static_token)
        assert added["auth"] == "token" and added["signIn"] == "active"
        published, _ = publish(service)
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "succeeded"
        scan(service, server, added, result, service.connections(TOKEN))


@needs_database
def test_a_static_token_without_a_credential_key_stores_nothing(tmp_path):
    service = workspace(tmp_path)
    key, service.remotes.cipher = service.remotes.cipher, None
    with RemoteServer(auth="token") as server:
        with pytest.raises(Diagnostic, match="CREDENTIAL_KEY_REQUIRED"):
            service.remotes.add(TOKEN, server.url, "tracker", "tracker", server.static_token)
        assert own_connections(service) == []
        assert server.requests == []
        # With the key set, the same connection can be added.
        service.remotes.cipher = key
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker", server.static_token)
        assert added["auth"] == "token" and added["signIn"] == "active"


@needs_database
def test_a_listing_that_refers_outside_itself_stores_and_fetches_nothing(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:

        def refer_outside():
            tool = copy.deepcopy(server.tools["get_issue"])
            tool["inputSchema"]["properties"]["key"] = {"$ref": server.base + "/schema"}
            server.change("get_issue", inputSchema=tool["inputSchema"])

        original = copy.deepcopy(server.tools["get_issue"])
        refer_outside()
        with pytest.raises(Diagnostic, match="MCP_INVALID_TOOL_LIST"):
            service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        assert own_connections(service) == []

        server.tools["get_issue"] = original
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        refer_outside()
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert steps(result)["fetch"]["diagnostic"]["code"] == "MCP_INVALID_TOOL_LIST"
        assert server.calls == []
        assert not any(request["path"] == "/schema" for request in server.requests)


@needs_database
def test_a_replaced_token_brings_published_revisions_back(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="token") as server:
        added = service.remotes.add(
            TOKEN, server.url, "tracker", "tracker", server.static_token
        )
        published, _ = publish(service)

        def outcome():
            run = submit(service, published)
            work(service)
            return service.get_run(TOKEN, run["id"])

        server.static_token = "rotated-at-the-provider"
        assert steps(outcome())["fetch"]["diagnostic"]["code"] == "SIGN_IN_REQUIRED"

        replace = service.remotes.replace_token
        with pytest.raises(Diagnostic, match="INVALID_TOKEN"):
            replace(TOKEN, added["id"], "two words")
        for caller in (READER, MCPToken(TOKEN)):
            with pytest.raises(Diagnostic, match="ACCESS_DENIED|REQUIRES_CONSOLE"):
                replace(caller, added["id"], server.static_token)
        # A token the server refuses replaces nothing.
        with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
            replace(TOKEN, added["id"], "not-the-token-either")
        assert own_connections(service)[0]["signIn"] == "required"

        connection = replace(TOKEN, added["id"], server.static_token)["connection"]
        assert connection["signIn"] == "active"
        assert connection["policyVersion"] == added["policyVersion"]
        result = outcome()
        assert result["state"] == "succeeded", result

        # Replacing the token of a disconnected connection, then enabling it,
        # reconnects it.
        plan = service.remotes.disconnect(TOKEN, added["id"], dry_run=True)
        service.remotes.disconnect(TOKEN, added["id"], accept=plan["impactDigest"])
        replace(TOKEN, added["id"], server.static_token)
        service.remotes.update(TOKEN, added["id"], {"enabled": True})
        result = outcome()
        assert result["state"] == "succeeded", result
        scan(service, server, added, connection, result, service.connections(TOKEN))


@needs_database
def test_only_a_token_connection_takes_a_new_token(tmp_path):
    from orcheo.api import create_server

    service = workspace(tmp_path)
    with RemoteServer() as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        server_api = create_server(service, port=0, synthetic=True)
        thread = threading.Thread(target=server_api.serve_forever, daemon=True)
        thread.start()
        try:
            status, _, reply = call(
                server_api.server_port,
                "POST",
                f"/connections/{added['id']}/token",
                {"token": "abc"},
            )
        finally:
            server_api.shutdown()
            server_api.server_close()
            thread.join(timeout=10)
        assert status == 409
        assert reply["diagnostics"][0]["code"] == "TOKEN_NOT_OFFERED"
        assert not any(
            "Authorization" in request["headers"] for request in server.requests
        )


@needs_database
def test_an_open_server_that_starts_refusing_is_reported_as_refusing(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        server.auth = "token"
        with pytest.raises(Diagnostic, match="MCP_UNAUTHORIZED"):
            service.remotes.refresh(TOKEN, added["id"])
        with pytest.raises(Diagnostic, match="MCP_UNAUTHORIZED"):
            service.resolve(TOKEN, RECIPE, SOURCE, published["revision"], ["*"])
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "failed"
        assert steps(result)["fetch"]["diagnostic"]["code"] == "MCP_UNAUTHORIZED"
        assert server.calls == []


def call(port, method, path, body=None, token=TOKEN):
    import http.client
    import json

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    connection.request(method, path, None if body is None else json.dumps(body), headers)
    response = connection.getresponse()
    raw = response.read()
    connection.close()
    data = raw
    if raw and response.getheader("Content-Type", "").startswith("application/json"):
        data = json.loads(raw)
        if isinstance(data, dict) and "ok" in data and "version" in data:
            # The API's envelope: its data, or its diagnostics.
            data = data["data"] if data["ok"] else {"diagnostics": data["diagnostics"]}
    return response.status, dict(response.getheaders()), data


@needs_database
def test_the_console_signs_in_through_the_api_and_agents_see_remote_tools(tmp_path):
    from orcheo.auth import Auth
    from test_triggers import tool as mcp_tool
    from test_web import start
    from orcheo.web import Limits

    service = workspace(tmp_path, public_url=None)
    auth = Auth(service, "http://127.0.0.1:9")
    instance, thread = start(service, Limits(), auth)
    port = instance.server_port
    try:
        assert service.remotes.public_url == "http://127.0.0.1:9"
        status, _, document = call(port, "GET", "/oauth/client-metadata.json", token=None)
        assert status == 200
        assert document["client_id"] == "http://127.0.0.1:9/oauth/client-metadata.json"
        assert document["redirect_uris"] == ["http://127.0.0.1:9/connections/oauth/callback"]
        with RemoteServer(auth="oauth") as server:
            status, _, probed = call(port, "POST", "/connections/remote/probe", {"url": server.url})
            assert status == 200 and probed["signIn"] == "oauth"
            status, _, added = call(
                port,
                "POST",
                "/connections/remote",
                {"url": server.url, "package": "tracker", "alias": "tracker"},
            )
            assert status == 200, added
            status, _, started = call(port, "POST", f"/connections/{added['id']}/sign-in", {})
            assert status == 200, started
            answer = authorize(started["authorizationUrl"])
            # The provider returns the browser to Orcheo, which hands the
            # answer to the console in the fragment.
            status, headers, _ = call(
                port,
                "GET",
                f"/connections/oauth/callback?code={answer['code']}&state={answer['state']}&extra=1",
                token=None,
            )
            assert status == 302
            location = headers["Location"]
            assert location.startswith("../../ui/index.html#/connections/callback?")
            handed = parse_qs(location.partition("?")[2])
            assert handed == {"code": [answer["code"]], "state": [answer["state"]]}
            # The console finishes with the session that started it.
            status, _, finished = call(
                port, "POST", "/connections/oauth/callback", {"state": answer["state"], "code": answer["code"]}
            )
            assert status == 200 and finished["connection"]["signIn"] == "active"
            status, _, tools = call(port, "GET", f"/connections/{added['id']}/tools")
            effects = {item["tool"]: item["effect"] for item in tools["tools"]}
            assert effects == {
                "tracker.create_issue": "write",
                "tracker.get_issue": "read",
                "tracker.notes": "read",
                "tracker.search": "read",
            }

            # Agents find the remote tools and can't administer the connection.
            failed, found = mcp_tool(instance, "search_nodes", {"query": "issue"}, token=TOKEN)
            assert not failed
            remote = {m["tool"]: m.get("remote") for m in found["matches"]}
            assert remote["tracker.create_issue"] is True
            assert remote["tracker.get_issue"] is True
            failed, shown = mcp_tool(instance, "show_node", {"tool": "tracker.create_issue"}, token=TOKEN)
            assert not failed and shown["effect"] == "write"
            assert 'version=' not in shown["example"]
            status, _, packages = call(port, "GET", "/packages")
            versions = [m["version"] for m in packages["manifests"] if m["package"] == "tracker"]
            assert len(versions) == 1
            status, _, refused = call(port, "POST", f"/connections/{added['id']}/refresh", {}, token=READER)
            assert status == 409 and refused["diagnostics"][0]["code"] == "ACCESS_DENIED"
            status, _, refreshed = call(port, "POST", f"/connections/{added['id']}/refresh", {})
            assert status == 200 and refreshed["changes"]["changed"] == []
            status, _, updated = call(
                port, "PATCH", f"/connections/{added['id']}", {"disabledTools": ["tracker.notes"]}
            )
            assert status == 200 and updated["connection"]["disabledTools"] == ["tracker.notes"]
            status, _, gone = call(port, "POST", f"/connections/{added['id']}/disconnect", {})
            assert status == 200 and gone["revoked"] is True
            remove = f"/connections/{added['id']}/remove"
            status, _, refused = call(port, "POST", remove, {}, token=READER)
            assert status == 409 and refused["diagnostics"][0]["code"] == "ACCESS_DENIED"
            status, _, removed = call(port, "POST", remove, {})
            assert status == 200 and removed["removed"] is True
            status, _, listed = call(port, "GET", "/connections")
            assert status == 200
            assert [(item["alias"], item["kind"]) for item in listed] == [
                ("browser", "builtin"), ("filesystem", "builtin"), ("inference", "builtin")
            ]
            scan(service, server, probed, added, started, finished, tools, refreshed, updated, gone, removed)
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)


@needs_database
def test_a_subscribed_agent_hears_of_a_changed_tool_failure_within_five_seconds(tmp_path):
    from orcheo.api import create_server
    from test_events import listen, messages

    service = workspace(tmp_path)
    with RemoteServer() as remote:
        service.remotes.add(TOKEN, remote.url, "tracker", "tracker")
        published, _ = publish(service)
        server = create_server(service, port=0, synthetic=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert server.api.notifier.connected.wait(10)
            connection, response = listen(server, TOKEN, ["orcheo://events"])
            [acknowledged] = messages(response, 1, 5)
            assert acknowledged["method"] == "notifications/subscriptions/acknowledged"
            remote.change("create_issue", annotations={"readOnlyHint": True})
            run = submit(service, published)
            started = time.monotonic()
            work(service)
            [updated] = messages(response, 1, 10)
            assert time.monotonic() - started < 5
            assert updated["method"] == "notifications/resources/updated"
            assert updated["params"]["uri"] == "orcheo://events"
            [event] = [
                e for e in service.list_events(TOKEN)["events"] if e.get("run") == run["id"]
            ]
            assert event["code"] == "TOOL_CONTRACT_CHANGED" and event["step"] == "file"
            assert "Fix it" not in str(event) and "ENG-7" not in str(event)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)


@needs_database
def test_an_agent_sees_a_changed_tool_as_soon_as_it_resolves_with_a_refresh(tmp_path):
    from test_triggers import tool as mcp_tool
    from test_web import start
    from orcheo.web import Limits

    service = workspace(tmp_path)
    instance, thread = start(service, Limits())
    try:
        with RemoteServer() as remote:
            service.remotes.add(TOKEN, remote.url, "tracker", "tracker")
            published, _ = publish(service)
            failed, shown = mcp_tool(instance, "show_node", {"tool": "tracker.create_issue"}, token=TOKEN)
            assert not failed and shown["arguments"]["required"] == ["team", "title"]
            old_version = shown["version"]
            remote.change(
                "create_issue",
                inputSchema={
                    "type": "object",
                    "properties": {"team": {"type": "string"}, "body": {"type": "string"}},
                    "required": ["team", "body"],
                },
            )
            # Until a refresh lists the server again, agents see the
            # listing that revisions were resolved against.
            failed, shown = mcp_tool(instance, "show_node", {"tool": "tracker.create_issue"}, token=TOKEN)
            assert shown["version"] == old_version
            # The unchanged recipe no longer fits, and the refresh says how.
            failed, resolved = mcp_tool(
                instance,
                "resolve_recipe",
                {"source": SOURCE, "base": published["revision"], "refresh_steps": ["file"]},
                token=TOKEN,
            )
            [detail] = resolved["diagnostics"]
            assert failed and detail["code"] == "UNKNOWN_ARGUMENT"
            assert detail["expected"] == ["body", "team"]
            # The agent's next look at the tool and the corrected recipe agree.
            failed, shown = mcp_tool(instance, "show_node", {"tool": "tracker.create_issue"}, token=TOKEN)
            assert not failed and shown["version"] != old_version
            assert shown["arguments"]["required"] == ["team", "body"]
            fixed = SOURCE.replace("title=state.fetch.title", "body=state.fetch.title")
            failed, validated = mcp_tool(instance, "validate_recipe", {"source": fixed}, token=TOKEN)
            assert not failed, validated
            failed, resolved = mcp_tool(
                instance,
                "resolve_recipe",
                {"source": fixed, "base": published["revision"], "refresh_steps": ["file"]},
                token=TOKEN,
            )
            assert not failed and [c["step"] for c in resolved["pinChanges"]] == ["file"]
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)


@needs_database
@pytest.mark.parametrize("mode", ["modern", "legacy"])
def test_a_server_that_needs_sign_in_only_to_list_offers_it(tmp_path, mode):
    service = workspace(tmp_path)
    with RemoteServer(mode=mode, auth="oauth", open_discovery=True) as server:
        assert service.remotes.probe(TOKEN, server.url)["signIn"] == "oauth"
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        assert added["auth"] == "oauth"
        _, _, finished = sign_in(service, added["id"])
        assert "listing" not in finished
        assert finished["connection"]["snapshot"]["tools"] == 4


@needs_database
def test_a_server_that_needs_a_token_only_to_list_asks_for_one(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="token", open_discovery=True) as server:
        assert service.remotes.probe(TOKEN, server.url)["signIn"] == "token"
        with pytest.raises(Diagnostic, match="TOKEN_REQUIRED"):
            service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        added = service.remotes.add(
            TOKEN, server.url, "tracker", "tracker", server.static_token
        )
        assert added["auth"] == "token" and added["snapshot"]["tools"] == 4


@needs_database
def test_arguments_are_checked_outside_the_workspace_lock(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        run = submit(service, published)
        check = remote.bounded_error

        def cancel_while_checking(*args):
            # Cancelling takes the workspace lock, so it can't be held here.
            with ThreadPoolExecutor(1) as pool:
                pool.submit(service.cancel, TOKEN, run["id"]).result(timeout=5)
            return check(*args)

        monkeypatch.setattr(remote, "bounded_error", cancel_while_checking)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "cancelled", result
        assert server.calls == []


@needs_database
@pytest.mark.parametrize(
    "schema, code",
    [
        # Passing takes every branch; failing stops at the first.
        (chain(40), "SCHEMA_CHECK_LIMIT"),
        (chain(40, leaf="integer"), "MCP_INVALID_ARGUMENT"),
    ],
    ids=["too-costly", "invalid"],
)
def test_the_live_schema_check_fails_a_step_before_its_send(
    tmp_path, monkeypatch, schema, code
):
    monkeypatch.setattr(remote, "CHECK_SECONDS", 1)
    service = workspace(tmp_path)
    with RemoteServer() as server:
        live = server.tools["get_issue"]["inputSchema"]
        live["$defs"] = schema["$defs"]
        live["properties"]["key"] = {"$ref": schema["$ref"]}
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        # Too large to inline, so only the live check sees it.
        published, _ = publish(service)
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "failed", result
        assert steps(result)["fetch"]["diagnostic"]["code"] == code
        assert steps(result)["fetch"]["sent"] is False
        assert server.calls == []


@needs_database
def test_composed_arguments_reach_the_server(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer() as server:
        live = server.tools["get_issue"]["inputSchema"]
        live["$schema"] = DRAFT7
        live["allOf"] = [
            {"properties": live.pop("properties"), "required": live.pop("required")}
        ]
        del live["additionalProperties"]
        service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        published, _ = publish(service)
        run = submit(service, published)
        work(service)
        result = service.get_run(TOKEN, run["id"])
        assert result["state"] == "succeeded", result
        sent = [call["arguments"] for call in calls(server, "get_issue")]
        assert sent == [{"key": "ENG-7"}]


@needs_database
def test_removing_a_connection_is_always_possible_after_accepting_its_impact(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])
        published, _ = publish(service)
        queued = submit(service, published)
        tokens = set(server.access) | set(server.refresh)
        preview = service.remotes.remove(TOKEN, added["id"], dry_run=True)
        assert preview["blocked"] == [
            {"recipe": RECIPE, "revision": published["revision"], "head": True}
        ]
        assert preview["triggers"] == []
        with pytest.raises(Diagnostic, match="IMPACT_ACCEPTANCE_REQUIRED"):
            service.remotes.remove(TOKEN, added["id"])
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            service.remotes.remove(MCPToken(READER), added["id"], accept=preview["impactDigest"])
        result = service.remotes.remove(MCPToken(TOKEN), added["id"], accept=preview["impactDigest"])
        assert result["removed"] is True and result["revoked"] is True
        assert tokens <= set(server.revoked)
        assert own_connections(service) == []
        with service.remotes.db() as conn:
            for table in ("remote_credentials", "remote_sign_ins", "remote_snapshots", "aliases", "connections"):
                assert conn.execute(
                    f"SELECT count(*) AS n FROM {table} WHERE workspace_id=%s",
                    (service.workspace,),
                ).fetchone()["n"] == 0

        # Nothing brings it back.
        for action in (
            lambda: service.remotes.remove(TOKEN, added["id"]),
            lambda: service.remotes.disconnect(TOKEN, added["id"]),
            lambda: service.remotes.update(TOKEN, added["id"], {"enabled": True}),
            lambda: service.remotes.begin_sign_in(TOKEN, added["id"]),
            lambda: service.remotes.refresh(TOKEN, added["id"]),
        ):
            with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
                action()

        # The queued run and every later one fail before sending anything.
        work(service)
        failed = service.get_run(TOKEN, queued["id"])
        assert failed["state"] == "failed"
        assert "CONNECTION_REMOVED" in json.dumps(failed)
        assert not calls(server, "get_issue")
        with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
            submit(service, published)

        # Its alias and package name are free for a new connection, and a
        # recipe moves to it only by refreshing its pins.
        again = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, again["id"])
        with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
            service.resolve(TOKEN, RECIPE, SOURCE, published["revision"])
        with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
            service.resolve(
                TOKEN, RECIPE, SOURCE, published["revision"], refresh_policies=True
            )
        renewed, candidate = publish(
            service, base=published["revision"], refresh=["*"]
        )
        assert {
            step["pin"]["connectionId"]
            for step in candidate["lock"]["plan"]["steps"].values()
        } == {again["id"]}


@needs_database
def test_an_unused_connection_is_removed_without_acceptance(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        preview = service.remotes.remove(TOKEN, added["id"], dry_run=True)
        assert preview["blocked"] == [] and preview["triggers"] == []
        result = service.remotes.remove(TOKEN, added["id"])
        # It never signed in, so there was nothing to revoke.
        assert result["removed"] is True and result["revoked"] is None
        assert own_connections(service) == []
        replaced = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        assert replaced["id"] != added["id"]


@needs_database
def test_refresh_cannot_restore_snapshots_after_removal(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    with RemoteServer(auth="none") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        listed, resume = threading.Event(), threading.Event()
        original = service.remotes.listing

        def delayed(*args, **kwargs):
            snapshot = original(*args, **kwargs)
            listed.set()
            assert resume.wait(10)
            return snapshot

        monkeypatch.setattr(service.remotes, "listing", delayed)
        with ThreadPoolExecutor(1) as pool:
            refresh = pool.submit(service.remotes.refresh, TOKEN, added["id"])
            try:
                assert listed.wait(10)
                service.remotes.remove(TOKEN, added["id"])
            finally:
                resume.set()
            with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
                refresh.result(timeout=10)
        with service.storage.transaction() as (conn, _, _):
            for table, column in (("connections", "id"), ("remote_snapshots", "connection_id")):
                assert conn.execute(
                    f"SELECT 1 FROM {table} WHERE workspace_id=%s AND {column}=%s",
                    (service.workspace, added["id"]),
                ).fetchone() is None


@needs_database
def test_migration_purges_legacy_removed_connections_without_sign_in(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    with RemoteServer(auth="none") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")

        def stop(_):
            raise RuntimeError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(service.remotes, "forget_sign_in", stop)
            with pytest.raises(RuntimeError, match="interrupted"):
                service.remotes.remove(TOKEN, added["id"])
        service.storage.migrate()
        with service.storage.transaction() as (conn, _, _):
            assert conn.execute("SELECT 1 FROM connections WHERE workspace_id=%s AND id=%s",
                                (service.workspace, added["id"])).fetchone() is None
            assert conn.execute("SELECT 1 FROM remote_snapshots WHERE workspace_id=%s AND connection_id=%s",
                                (service.workspace, added["id"])).fetchone() is None
            with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
                service.connection(conn, added["id"])


@needs_database
def test_a_sign_in_finishing_after_removal_stores_nothing(tmp_path):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        started = service.remotes.begin_sign_in(TOKEN, added["id"])
        answer = authorize(started["authorizationUrl"])
        service.remotes.remove(TOKEN, added["id"])
        with pytest.raises(Diagnostic):
            service.remotes.finish_sign_in(TOKEN, answer["state"], answer["code"])
        with service.remotes.db() as conn:
            for table in ("remote_credentials", "remote_sign_ins"):
                assert conn.execute(
                    f"SELECT count(*) AS n FROM {table} WHERE workspace_id=%s",
                    (service.workspace,),
                ).fetchone()["n"] == 0


@needs_database
def test_removing_again_finishes_a_removal_that_stopped(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        sign_in(service, added["id"])
        tokens = set(server.access) | set(server.refresh)

        class Stopped(Exception):
            pass

        def stop(connection_id):
            raise Stopped

        # The process ends once the removal is stored.
        with monkeypatch.context() as patch:
            patch.setattr(service.remotes, "forget_sign_in", stop)
            with pytest.raises(Stopped):
                service.remotes.remove(TOKEN, added["id"])
        assert own_connections(service) == []
        assert not server.revoked

        def held():
            with service.storage.connect() as conn:
                return service.remotes.holds_sign_in(conn, added["id"])

        def doctored():
            report = Report()
            with service.storage.connect() as conn:
                check_connections(report, {}, None, conn, service.workspace)
            return [
                (item["status"], item["code"]) for item in report.checks if "code" in item
            ]

        assert held()
        service.storage.migrate()
        assert held()
        with service.storage.transaction() as (conn, _, _):
            assert service.connection(conn, added["id"])["removed"]
        assert doctored() == [("warn", "CONNECTION_REMOVED")]
        preview = service.remotes.remove(TOKEN, added["id"], dry_run=True)
        assert preview["blocked"] == preview["triggers"] == []
        assert held()
        result = service.remotes.remove(TOKEN, added["id"])
        assert result["removed"] is True and result["revoked"] is True
        assert tokens <= set(server.revoked)
        assert not held() and doctored() == []
        with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
            service.remotes.remove(TOKEN, added["id"])

@needs_database
def test_a_removal_while_the_provider_answers_leaves_no_sign_in(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        added = service.remotes.add(TOKEN, server.url, "tracker", "tracker")
        started = service.remotes.begin_sign_in(TOKEN, added["id"])
        answer = authorize(started["authorizationUrl"])
        issued = service.remotes.tokens
        answered = threading.Event()
        removing = threading.Event()
        resume = threading.Event()
        cleanup = service.remotes.forget_sign_in

        def delayed_tokens(status, body):
            tokens = issued(status, body)
            answered.set()
            assert resume.wait(10)
            return tokens

        def notify_cleanup(*args):
            removing.set()
            return cleanup(*args)

        monkeypatch.setattr(service.remotes, "tokens", delayed_tokens)
        monkeypatch.setattr(service.remotes, "forget_sign_in", notify_cleanup)
        with ThreadPoolExecutor(max_workers=2) as pool:
            callback = pool.submit(
                service.remotes.finish_sign_in, TOKEN, answer["state"], answer["code"]
            )
            try:
                assert answered.wait(10)
                removal = pool.submit(service.remotes.remove, TOKEN, added["id"])
                assert removing.wait(10)
            finally:
                resume.set()
            with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
                callback.result(timeout=10)
            removal.result(timeout=10)
        # The tokens the provider had just issued are revoked, not kept.
        assert set(server.access) | set(server.refresh) <= set(server.revoked)
        with service.remotes.db() as conn:
            assert conn.execute(
                "SELECT count(*) AS n FROM remote_credentials WHERE workspace_id=%s",
                (service.workspace,),
            ).fetchone()["n"] == 0


@needs_database
@pytest.mark.parametrize("change", ["disconnect", "remove", "newer_sign_in"])
@pytest.mark.parametrize("already_signed_in", [False, True])
def test_late_oauth_exchange_cannot_restore_or_replace_credentials(
    tmp_path, monkeypatch, change, already_signed_in
):
    """The provider has issued tokens, but the callback has yet to store them."""
    import orcheo.remotes as remote_module

    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        # Some providers revoke the whole grant when given any one token.
        server.revoke_all = change == "newer_sign_in"
        connection = service.remotes.add(TOKEN, server.url, "tracker", "tracker")["id"]
        if already_signed_in:
            sign_in(service, connection)
        previous_tokens = set(server.access) | set(server.refresh)
        started = service.remotes.begin_sign_in(TOKEN, connection)
        answer = authorize(started["authorizationUrl"])
        issued = threading.Event()
        resume = threading.Event()
        original_fetch = remote_module.fetch

        def delayed_exchange(*args, **kwargs):
            result = original_fetch(*args, **kwargs)
            form = kwargs.get("form") or {}
            if form.get("code") == answer["code"]:
                issued.set()
                assert resume.wait(10)
            return result

        monkeypatch.setattr(remote_module, "fetch", delayed_exchange)
        changed = threading.Event()
        if change in ("disconnect", "remove"):
            method = "forget_disconnected_sign_in" if change == "disconnect" else "forget_sign_in"
            cleanup = getattr(service.remotes, method)

            def notify_cleanup(*args):
                changed.set()
                return cleanup(*args)

            monkeypatch.setattr(service.remotes, method, notify_cleanup)
        with ThreadPoolExecutor(max_workers=2) as pool:
            callback = pool.submit(
                service.remotes.finish_sign_in, TOKEN, answer["state"], answer["code"]
            )
            try:
                assert issued.wait(10)
                issued_tokens = (set(server.access) | set(server.refresh)) - previous_tokens
                assert len(issued_tokens) == 2
                if change in ("disconnect", "remove"):
                    operation = getattr(service.remotes, change)
                    transition = pool.submit(operation, TOKEN, connection)
                    # The connection transition commits before cleanup waits
                    # for the provider exchange's session lock.
                    assert changed.wait(10)
                else:
                    newer = service.remotes.begin_sign_in(TOKEN, connection)
                    newer_answer = authorize(newer["authorizationUrl"])
                    transition = pool.submit(
                        service.remotes.finish_sign_in, TOKEN,
                        newer_answer["state"], newer_answer["code"],
                    )
            finally:
                resume.set()
            with pytest.raises(Diagnostic, match="CONNECTION_REMOVED|SIGN_IN_EXPIRED"):
                callback.result(timeout=10)
            transition.result(timeout=10)

        if change == "newer_sign_in":
            replacement = service.remotes.load_credentials(connection)
            assert replacement["access"] in server.access
            # Revoking the obsolete exchange could revoke the replacement grant.
            assert server.revoked == []
            renewed = service.remotes.renew(connection, replacement["_credentialVersion"])
            assert renewed["access"] in server.access
            assert server.revoked == []
            # Deferred tokens remain protected until the replacement is ended.
            service.remotes.disconnect(TOKEN, connection)
            assert issued_tokens <= set(server.revoked)
        else:
            with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
                service.remotes.load_credentials(connection)
            # The late provider grant is discarded and revoked when possible.
            assert issued_tokens | previous_tokens <= set(server.revoked)
        with service.remotes.db() as conn:
            assert conn.execute(
                "SELECT count(*) AS n FROM remote_sign_ins WHERE workspace_id=%s AND connection_id=%s",
                (service.workspace, connection),
            ).fetchone()["n"] == 0


@needs_database
def test_discovery_started_before_disconnect_cannot_publish_an_attempt(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        connection = service.remotes.add(TOKEN, server.url, "tracker", "tracker")["id"]
        discovered = threading.Event()
        resume = threading.Event()
        original = service.remotes.authorization_server

        def delayed_discovery(*args):
            result = original(*args)
            discovered.set()
            assert resume.wait(10)
            return result

        monkeypatch.setattr(service.remotes, "authorization_server", delayed_discovery)
        with ThreadPoolExecutor(max_workers=1) as pool:
            start = pool.submit(service.remotes.begin_sign_in, TOKEN, connection)
            try:
                assert discovered.wait(10)
                service.remotes.disconnect(TOKEN, connection)
            finally:
                resume.set()
            with pytest.raises(Diagnostic, match="SIGN_IN_EXPIRED"):
                start.result(timeout=10)

        # A fresh sign-in after disconnect is still allowed.
        sign_in(service, connection)
        assert service.remotes.load_credentials(connection)["kind"] == "oauth"
        with service.storage.transaction() as (conn, _, _):
            assert not service.connection(conn, connection)["enabled"]


@needs_database
def test_disconnect_cleanup_preserves_a_later_sign_in(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    with RemoteServer(auth="oauth") as server:
        server.revoke_all = True
        connection = service.remotes.add(TOKEN, server.url, "tracker", "tracker")["id"]
        sign_in(service, connection)
        old_tokens = set(server.access) | set(server.refresh)
        disconnected = threading.Event()
        resume = threading.Event()
        cleanup = service.remotes.forget_disconnected_sign_in

        def delayed_cleanup(*args):
            disconnected.set()
            assert resume.wait(10)
            return cleanup(*args)

        monkeypatch.setattr(service.remotes, "forget_disconnected_sign_in", delayed_cleanup)
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(service.remotes.disconnect, TOKEN, connection)
            try:
                assert disconnected.wait(10)
                # Re-enabling while cleanup waits must not make the old
                # credential usable again.
                service.remotes.update(TOKEN, connection, {"enabled": True})
                with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
                    service.remotes.load_credentials(connection)
                assert service.remotes.renew(connection, None) is None
                sign_in(service, connection)
                replacement = service.remotes.load_credentials(connection)
            finally:
                resume.set()
            assert result.result(timeout=10)["revoked"] is False
        assert service.remotes.load_credentials(connection) == replacement
        assert server.revoked == []
        service.remotes.disconnect(TOKEN, connection)
        assert old_tokens <= set(server.revoked)


@needs_database
def test_token_replacement_started_before_disconnect_cannot_restore_credentials(tmp_path, monkeypatch):
    service = workspace(tmp_path)
    with RemoteServer(auth="token") as server:
        connection = service.remotes.add(
            TOKEN, server.url, "tracker", "tracker", server.static_token
        )["id"]
        listed = threading.Event()
        resume = threading.Event()
        listing = service.remotes.listing

        def delayed_listing(*args):
            result = listing(*args)
            listed.set()
            assert resume.wait(10)
            return result

        monkeypatch.setattr(service.remotes, "listing", delayed_listing)
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(service.remotes.replace_token, TOKEN, connection, server.static_token)
            try:
                assert listed.wait(10)
                service.remotes.disconnect(TOKEN, connection)
            finally:
                resume.set()
            with pytest.raises(Diagnostic, match="SIGN_IN_EXPIRED"):
                result.result(timeout=10)
        with pytest.raises(Diagnostic, match="SIGN_IN_REQUIRED"):
            service.remotes.load_credentials(connection)


@needs_database
def test_mcp_admin_manages_remote_connections_without_receiving_credentials(tmp_path):
    from orcheo.api import dispatch
    from orcheo.mcp_http import RemoteServer as MCPServer

    service = workspace(tmp_path)
    agent = MCPServer(service, dispatch, False)
    agent.caller.token = MCPToken(TOKEN)
    agent.caller.actor = "operator"
    agent.caller.permissions = ["read", "administer"]

    def invoke(name, arguments=None):
        response = agent.process({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": name, "arguments": arguments or {},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        })
        return response

    def result(name, arguments=None):
        response = invoke(name, arguments)["result"]
        assert not response["isError"], response["structuredContent"]
        return response["structuredContent"]

    with RemoteServer() as server:
        assert result("probe_remote_server", {"url": server.url})["signIn"] == "none"
        added = result("add_remote_connection", {
            "url": server.url, "package": "tracker", "alias": "tracker",
        })
        connection_id = added["id"]
        assert any(c["id"] == connection_id for c in result("list_connections")["connections"])
        tools = result("list_connection_tools", {"connection_id": connection_id})["tools"]
        assert {t["tool"] for t in tools} == {"tracker." + name for name in DEFAULT_TOOLS}
        assert result("refresh_remote_connection", {"connection_id": connection_id})["changes"]
        preview = result("update_remote_connection", {
            "connection_id": connection_id, "alias": "issues", "dry_run": True,
        })
        updated = result("update_remote_connection", {
            "connection_id": connection_id, "alias": "issues",
            "accept_impact": preview["impactDigest"],
        })
        assert updated["connection"]["alias"] == "issues"
        preview = result("disconnect_remote_connection", {
            "connection_id": connection_id, "dry_run": True,
        })
        disconnected = result("disconnect_remote_connection", {
            "connection_id": connection_id, "accept_impact": preview["impactDigest"],
        })
        assert disconnected["connection"]["enabled"] is False
        preview = result("remove_remote_connection", {"connection_id": connection_id, "dry_run": True})
        assert result("remove_remote_connection", {
            "connection_id": connection_id, "accept_impact": preview["impactDigest"],
        })["removed"]

    declared = result("add_remote_connection", {
        "url": "https://example.com/mcp", "package": "example",
        "alias": "example", "auth": "token",
    })
    connection_id = declared["changes"][0]["id"]
    connection = next(c for c in result("list_connections")["connections"] if c["id"] == connection_id)
    assert connection["signIn"] == "required" and connection["snapshot"] is None
    with pytest.raises(Diagnostic, match="REMOTE_REQUIRES_CONSOLE"):
        service.remotes.replace_token(MCPToken(TOKEN), connection_id, "secret")
    local = result("list_connections")["connections"][0]
    assert invoke("remove_remote_connection", {"connection_id": local["id"]})["result"]["isError"]
    agent.caller.token = MCPToken(READER)
    agent.caller.permissions = ["read"]
    assert invoke("add_remote_connection", {
        "url": "https://example.com/mcp", "package": "other", "alias": "other",
    })["error"]["code"] == -32602
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.remotes.update(MCPToken(READER), connection_id, {"enabled": False})


@needs_database
def test_oauth_completion_preserves_mailbox_enrollment_and_rejects_retarget(tmp_path, monkeypatch):
    from orcheo import mailbox_integration

    service = workspace(tmp_path)
    authority = {"workspaceId": service.workspace, "mailboxId": "mbx_test",
                 "adapterOrigin": "https://mail.example.invalid", "adapterPolicyVersion": "v1"}
    monkeypatch.setattr(mailbox_integration, "protected", lambda url: authority["adapterOrigin"])
    monkeypatch.setattr(mailbox_integration, "enroll", lambda *args: authority.copy())
    with RemoteServer(auth="oauth") as server:
        connection = service.remotes.add(TOKEN, server.url, "tracker", "tracker")["id"]
        sign_in(service, connection)
        with service.storage.transaction() as (conn, _, _):
            record = service.remotes.remote(conn, connection)
        assert record["mailbox"] == authority
        assert "mailboxPending" not in record
        previous = service.remotes.load_credentials(connection)
        monkeypatch.setattr(mailbox_integration, "enroll", lambda *args: {**authority, "mailboxId": "mbx_other"})
        with pytest.raises(Diagnostic, match="MAILBOX_BINDING_INVALID"):
            sign_in(service, connection)
        assert service.remotes.load_credentials(connection)["access"] == previous["access"]
        with service.storage.transaction() as (conn, _, _):
            assert service.remotes.remote(conn, connection)["mailbox"] == authority
