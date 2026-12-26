from orcheo import END, START, Input, StateGraph, state, tool

# Definitions
read_release = tool("github_oauth.get_latest_release", connection="github")
create_issue = tool("linear.CreateIssue", connection="tracker")

# Inputs and nodes
graph = StateGraph(inputs={
    "owner": Input(str, min_length=1),
    "repo": Input(str, min_length=1),
    "title": Input(str, min_length=1),
})
graph.add_node("fetch", read_release(owner=state.owner, repo=state.repo))
graph.add_node("record", create_issue(
    title=state.title, description=state.fetch.body, team={"key": "ORCH"}))

# Edges and exported result
graph.add_edge(START, "fetch")
graph.add_edge("fetch", "record")
graph.add_edge("record", END)

workflow = graph.compile(name="release-to-issue", output={"tag": state.fetch.tag_name})
