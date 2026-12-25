"""Export the latest GitHub release notes through the docs connection.

The required, nonblank write content contract prevents a write when the
release body is absent, empty, or whitespace-only.
"""

from orcheo import END, START, Input, StateGraph, state, tool

read_release = tool("github.get_latest_release", version="1.0.0", connection="source")
write_file = tool("filesystem.write_file", version="1.0.0", connection="docs")

graph = StateGraph(inputs={
    "owner": Input(str, min_length=1),
    "repo": Input(str, min_length=1),
})
graph.add_node("fetch", read_release(owner=state.owner, repo=state.repo))
graph.add_node("save", write_file(path="/exports/latest.md", content=state.fetch.body))
graph.add_edge(START, "fetch")
graph.add_edge("fetch", "save")
graph.add_edge("save", END)
workflow = graph.compile(name="export-latest-release-notes", output={"tag": state.fetch.tag_name})
