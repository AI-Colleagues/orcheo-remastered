"""Exercise M7 reservations and failures against disposable PostgreSQL."""
import os
import threading
import time

import pytest
from fixture_assertions import publish_checked
from psycopg.types.json import Jsonb

from orcheo.compiler import approval, invocation_key
from orcheo.core import Diagnostic, new_id
from orcheo.worker import LiveExecutor, Worker, authorize_reservation
from test_service import TOKEN, compatibility, environment, work

SOURCE = """from orcheo import StateGraph, START, END, each, item, state, tool
read = tool("github.get_latest_release", version="1.0.0", connection="source")
write = tool("filesystem.write_file", version="1.0.0", connection="docs")
child = StateGraph(inputs={"repo": str})
child.add_node("fetch", read(owner="acme", repo=state.repo))
child.add_node("ticket", write(path="/exports/ticket.md", content=state.fetch.body))
child.add_edge(START, "fetch")
child.add_edge("fetch", "ticket")
child.add_edge("ticket", END)
review = child.compile(output=state.ticket)
graph = StateGraph(inputs={"repos": list[str]})
graph.add_node("rows", each(review, over=state.repos, inputs={"repo": item}, concurrency=2))
graph.add_node("notify", write(path="/exports/digest.md", content="done"))
graph.add_edge(START, "rows")
graph.add_edge("rows", "notify")
graph.add_edge("notify", END)
workflow = graph.compile(name="batch-test", output=state.rows)
"""


def test_reservations_reject_duplicate_and_wrong_path_and_exhaustion():
    run = {"writeSet": [{"path": ["rows", "ticket"], "limit": 2}], "steps": {}}
    first = invocation_key(("rows", 0, "ticket"))
    assert authorize_reservation(run, first, "write") == ["rows", 0, "ticket"]
    run["steps"][first] = {"path": ["rows", 0, "ticket"], "state": "unknown"}
    for key in (first, invocation_key(("other", 0, "ticket"))):
        with pytest.raises(Diagnostic) as exc:
            authorize_reservation(run, key, "write")
        assert exc.value.data["code"] == "DISPATCH_NOT_AUTHORIZED"
    second = invocation_key(("rows", 1, "ticket"))
    authorize_reservation(run, second, "write")
    run["steps"][second] = {"path": ["rows", 1, "ticket"], "state": "succeeded"}
    with pytest.raises(Diagnostic):
        authorize_reservation(run, invocation_key(("rows", 2, "ticket")), "write")


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_custom_node_publishes_and_runs_without_a_connection(tmp_path, monkeypatch):
    source = """from orcheo import StateGraph, START, END, node, state, tool
@node
def render(text: str) -> str:
    return text.upper()
write = tool("filesystem.write_file", version="1.0.0", connection="docs")
graph = StateGraph(inputs={"text": str})
graph.add_node("render", render(text=state.text))
graph.add_node("save", write(path="/exports/custom.md", content=state.render))
graph.add_edge(START, "render")
graph.add_edge("render", "save")
graph.add_edge("save", END)
workflow = graph.compile(name="custom-test", output=state.save)
"""
    service, _, exports = environment(tmp_path)
    resolved = service.resolve(TOKEN, "custom-test", source, "new")
    lock = resolved["lock"]
    assert "builtin_micropython" not in lock["connections"]
    pin = lock["plan"]["steps"]["save"]["pin"]
    fixture = {"inputs": {"text": "hello"}, "steps": {"save": {
        "expectTarget": {"tool": "filesystem.write_file", "version": "1.0.0",
                         "connection": "docs", "connectionId": pin["connectionId"]},
        "expectArgs": {"path": "/exports/custom.md", "content": "HELLO"},
        "returns": "File written"}}, "expectCalls": ["save"], "expectOutputs": "File written"}
    published = publish_checked(
        lock["plan"], service.publish, TOKEN, "custom-test", source, "new", lock,
        resolved["planDigest"], {"success.json": fixture}, resolved["planDigest"],
    )
    compatibility(service)
    reviewed = approval(service.workspace, "custom-test", published["revision"], published["planDigest"])
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    run = service.submit(TOKEN, "custom-test", published["revision"], {"text": "hello"}, ["save"], reviewed, key)
    work(service)
    result = service.get_run(TOKEN, run["id"])
    assert result["state"] == "succeeded"
    assert (exports / "custom.md").read_text() == "HELLO"
    assert next(step for step in result["steps"] if step["step"] == "render")["sent"] is False

    from orcheo import nodes

    monkeypatch.setattr(nodes, "invoke", lambda *_: 42)
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    run = service.submit(TOKEN, "custom-test", published["revision"], {"text": "hello"}, ["save"], reviewed, key)
    work(service)
    result = service.get_run(TOKEN, run["id"])
    assert result["state"] == "failed"
    step = next(step for step in result["steps"] if step["step"] == "render")
    assert step["state"] == "failed"
    assert step["diagnostic"]["code"] == "INVALID_NODE_RESULT"


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
@pytest.mark.parametrize("failure", ["lost", "sibling", "limit"])
def test_worker_settles_siblings_and_never_replays(tmp_path, monkeypatch, failure):
    service, _, _ = environment(tmp_path)
    resolved = service.resolve(TOKEN, "batch-test", SOURCE, "new")
    lock = resolved["lock"]
    child = lock["plan"]["steps"]["rows"]["each"]["plan"]["steps"]
    root = lock["plan"]["steps"]
    def target(step, tool):
        pin = step["pin"]
        return {"tool": tool, "version": pin["version"], "connection": pin["connection"],
                "connectionId": pin["connectionId"]}
    fixture = {
        "inputs": {"repos": ["widget"]},
        "steps": {
            invocation_key(("rows", 0, "fetch")): {
                "expectTarget": target(child["fetch"], "github.get_latest_release"),
                "expectArgs": {"owner": "acme", "repo": "widget"},
                "returns": {"tag_name": "v2.1.0", "body": "widget"},
            },
            invocation_key(("rows", 0, "ticket")): {
                "expectTarget": target(child["ticket"], "filesystem.write_file"),
                "expectArgs": {"path": "/exports/ticket.md", "content": "widget"},
                "returns": "File written",
            },
            "notify": {"expectTarget": target(root["notify"], "filesystem.write_file"),
                       "expectArgs": {"path": "/exports/digest.md", "content": "done"},
                       "returns": "File written"},
        },
        "expectCalls": [invocation_key(("rows", 0, "fetch")),
                        invocation_key(("rows", 0, "ticket")), "notify"],
        "expectOutputs": ["File written"],
    }
    published = service.publish(TOKEN, "batch-test", SOURCE, "new", lock, resolved["planDigest"],
                                {"success.json": fixture}, resolved["planDigest"])
    compatibility(service)
    started = threading.Event()
    failed = threading.Event()
    both = threading.Barrier(2)
    sent = []
    mutex = threading.Lock()

    class Session:
        def validate_call(self, *_):
            pass

        def send_call(self, tool, args):
            with mutex:
                sent.append((tool, args.copy()))
            if tool == "filesystem.write_file":
                started.set()
            return args

        def call_result(self, args, tool, _contract):
            if tool == "github.get_latest_release":
                if failure == "sibling" and args["repo"] == "empty":
                    assert started.wait(10)
                    failed.set()
                    raise Diagnostic("MCP_TOOL_ERROR")
                return {"tag_name": "v2.1.0", "body": args["repo"]}
            if failure == "lost":
                both.wait(timeout=10)
                if args["content"] == "empty":
                    raise Diagnostic("SERVICE_UNAVAILABLE")
            elif failure == "sibling":
                assert failed.wait(10)
                time.sleep(0.1)
            return "File written"

        def close(self):
            pass

    monkeypatch.setattr(LiveExecutor, "prepare", lambda self, definition, args: Session())
    writes = [{"path": ["rows", "ticket"], "limit": 1 if failure == "limit" else 2}, "notify"]
    reviewed = approval(service.workspace, "batch-test", published["revision"], published["planDigest"])
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    with pytest.raises(Diagnostic) as wrong_path:
        service.submit(TOKEN, "batch-test", published["revision"], {"repos": ["widget", "empty"]},
                       [{"path": ["other", "ticket"], "limit": 2}, "notify"], reviewed, key)
    assert wrong_path.value.data["code"] == "WRITE_SET_NOT_AUTHORIZED"
    assert not sent
    run = service.submit(TOKEN, "batch-test", published["revision"],
                         {"repos": ["widget", "empty"] + (["widget"] if failure == "sibling" else [])},
                         writes, reviewed, key)
    work(service)
    result = service.get_run(TOKEN, run["id"])
    by_path = {tuple(step["path"]): step for step in result["steps"]}
    if failure == "limit":
        tickets = [step for path, step in by_path.items() if path[-1] == "ticket" and step.get("sent")]
        assert len(tickets) == 1 and tickets[0]["state"] == "succeeded"
        assert result["state"] == "failed"
        assert sum(tool == "filesystem.write_file" for tool, _ in sent) == 1
    elif failure == "lost":
        assert by_path[("rows", 0, "ticket")]["state"] == "succeeded"
        assert by_path[("rows", 1, "ticket")]["state"] == "unknown"
        assert result["state"] == "unknown"
    else:
        assert by_path[("rows", 0, "ticket")]["state"] == "succeeded"
        assert result["state"] == "failed"
        assert sum(tool == "github.get_latest_release" for tool, _ in sent) == 2
    assert not any(args.get("path") == "/exports/digest.md" for _, args in sent)
    previous = list(sent)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert not worker.run_once()
    assert sent == previous
    with service.storage.transaction(write=True) as (conn, _, _):
        record = service.run_record(conn, run["id"])
        for step in record["steps"].values():
            del step["path"]
        conn.execute("UPDATE runs SET record=%s WHERE workspace_id=%s AND id=%s",
                     (Jsonb(record), service.workspace, run["id"]))
    service.storage.migrate()
    migrated = service.get_run(TOKEN, run["id"])
    assert {tuple(step["path"]) for step in migrated["steps"]} == set(by_path)
    head = service.storage.state()["committed"]
    service.storage.migrate()
    assert service.storage.state()["committed"] == head
