"""Review pull requests and file tickets. The Slack binding remains a placeholder."""

from orcheo import END, START, StateGraph, each, item, node, state, tool


# 1. Node definitions

list_pulls = tool("github.list_pull_requests", version="1.1.0", connection="source")
get_checks = tool("github.get_checks", version="1.1.0", connection="source")
get_reviews = tool("github.get_reviews", version="1.1.0", connection="source")
create_issue = tool("linear.CreateIssue", connection="tracker")
post_message = tool("slack.post_message", connection="notifications")


@node
def classify(number: int, checks: dict, reviews: dict) -> dict:
    if checks["failed"]:
        status = "ci_failed"
    elif reviews["changes_requested"]:
        status = "revise"
    elif checks["passed"] and reviews["approved"]:
        status = "ready"
    else:
        status = "pending"
    return {"number": number, "status": status}


@node
def render(rows: list[dict]) -> str:
    return "\n".join(f"#{row['number']} — {row['status']}" for row in rows)


# 2. Review one pull request

review = StateGraph(inputs={"owner": str, "repo": str, "pr": dict, "team": str})
review.add_node("checks", get_checks(owner=state.owner, repo=state.repo, number=state.pr.number))
review.add_node("reviews", get_reviews(owner=state.owner, repo=state.repo, number=state.pr.number))
review.add_node(
    "verdict",
    classify(number=state.pr.number, checks=state.checks, reviews=state.reviews),
)
review.add_node(
    "ticket",
    create_issue(title=state.pr.title, description=state.checks.summary, team={"key": state.team}),
)

review.add_edge(START, "checks")
review.add_edge(START, "reviews")
review.add_edge(["checks", "reviews"], "verdict")
review.add_conditional_edges(
    "verdict",
    state.verdict.status == "ci_failed",
    {True: "ticket", False: END},
)
review.add_edge("ticket", END)

review_pr = review.compile(output=state.verdict)


# 3. Review a batch and send one digest

batch = StateGraph(inputs={"owner": str, "repo": str, "team": str, "channel": str})
batch.add_node("pulls", list_pulls(owner=state.owner, repo=state.repo))
batch.add_node(
    "rows",
    each(
        review_pr,
        over=state.pulls.items,
        inputs={"owner": state.owner, "repo": state.repo, "pr": item, "team": state.team},
        concurrency=5,
    ),
)
batch.add_node("digest", render(rows=state.rows))
batch.add_node("notify", post_message(channel=state.channel, text=state.digest))

batch.add_edge(START, "pulls")
batch.add_edge("pulls", "rows")
batch.add_conditional_edges("rows", state.rows != [], {True: "digest", False: END})
batch.add_edge("digest", "notify")
batch.add_edge("notify", END)

workflow = batch.compile(name="pr-triage", output=state.rows)
