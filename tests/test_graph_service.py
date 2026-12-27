"""Exercise a fork and join through publication and the live worker."""

import os

import pytest

from orcheo.compiler import approval
from orcheo.core import new_id
from test_service import INPUTS, TOKEN, compatibility, environment, work

pytestmark = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)

SOURCE = """
from orcheo import END, START, StateGraph, state, tool
read = tool("sample.get_latest_release", version="1.0.0", connection="source")
write = tool("filesystem.write_file", version="1.0.0", connection="docs")
graph = StateGraph(inputs={"owner": str, "repo": str})
graph.add_node("a", read(owner=state.owner, repo=state.repo))
graph.add_node("b", read(owner=state.owner, repo=state.repo))
graph.add_node("save", write(path="/exports/join.md", content=state.a.body))
graph.add_edge(START, "a")
graph.add_edge(START, "b")
graph.add_edge(["a", "b"], "save")
graph.add_edge("save", END)
workflow = graph.compile(name="joined-release", output=state.b.tag_name)
"""


def test_joined_reads_publish_and_run_before_write(tmp_path):
    service, _, exports = environment(tmp_path)
    resolved = service.resolve(TOKEN, "joined-release", SOURCE, "new")
    lock = resolved["lock"]
    steps = lock["plan"]["steps"]

    def target(step, tool, version, connection):
        return {
            "tool": tool,
            "version": version,
            "connection": connection,
            "connectionId": steps[step]["pin"]["connectionId"],
        }

    read = {
        "expectArgs": INPUTS,
        "returns": {"tag_name": "v2.1.0", "body": "Improved search."},
    }
    fixture = {
        "inputs": INPUTS,
        "steps": {
            step: {
                **read,
                "expectTarget": target(
                    step, "sample.get_latest_release", "1.0.0", "source"
                ),
            }
            for step in ("a", "b")
        },
        "expectCalls": ["a", "b", "save"],
        "expectOutputs": "v2.1.0",
    }
    fixture["steps"]["save"] = {
        "expectTarget": target("save", "filesystem.write_file", "1.0.0", "docs"),
        "expectArgs": {"path": "/exports/join.md", "content": "Improved search."},
        "returns": "File written",
    }
    published = service.publish(
        TOKEN,
        "joined-release",
        SOURCE,
        "new",
        lock,
        resolved["planDigest"],
        {"success.json": fixture},
        resolved["planDigest"],
    )
    compatibility(service)
    reviewed = approval(
        service.workspace,
        "joined-release",
        published["revision"],
        published["planDigest"],
    )
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    run = service.submit(
        TOKEN, "joined-release", published["revision"], INPUTS, ["save"], reviewed, key
    )
    work(service)
    result = service.get_run(TOKEN, run["id"])
    assert result["state"] == "succeeded"
    assert result["outputs"] == "v2.1.0"
    assert (exports / "join.md").read_text() == "Improved search."
