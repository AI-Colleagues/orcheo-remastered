"""Verify the curated GitHub PR reads with the sequential recipe dialect."""

from orcheo import END, START, Input, StateGraph, state, tool

list_pulls = tool("github.list_pull_requests", version="1.1.0", connection="source")
get_checks = tool("github.get_checks", version="1.1.0", connection="source")
get_reviews = tool("github.get_reviews", version="1.1.0", connection="source")

graph = StateGraph(
    inputs={
        "owner": Input(str, min_length=1),
        "repo": Input(str, min_length=1),
        "number": Input(int, minimum=1),
    }
)
graph.add_node("pulls", list_pulls(owner=state.owner, repo=state.repo))
graph.add_node(
    "checks", get_checks(owner=state.owner, repo=state.repo, number=state.number)
)
graph.add_node(
    "reviews", get_reviews(owner=state.owner, repo=state.repo, number=state.number)
)
graph.add_edge(START, "pulls")
graph.add_edge("pulls", "checks")
graph.add_edge("checks", "reviews")
graph.add_edge("reviews", END)
workflow = graph.compile(
    name="github-pr-reads",
    output={"pulls": state.pulls, "checks": state.checks, "reviews": state.reviews},
)
