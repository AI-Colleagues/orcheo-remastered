# Orcheo workflow dialect

Read this resource with `resources/read` at `orcheo://dialect`. It applies
to both MCP transports and requires no workspace access. Use `search_nodes`
to find tools and `show_node` to inspect their exact arguments, result
schemas, effects and versions. Use `list_connections` when available to
find the workspace's reviewed connection aliases. Remote tools have no
version in their selector; a lock pins their contract and connection.

## Structure and primitives

A workflow is one Python source file. Import only from `orcheo`, without
aliases. Declare tools and optional typed `@node` functions, declare a
`StateGraph`, add nodes and edges, then assign the root as
`workflow = graph.compile(name="workflow-id", output=...)`. The name is a
lowercase workflow ID of at most 64 letters, digits and hyphens, starting with
a letter or digit. The compiler parses the file; it never imports or runs
it as host Python. Only custom node bodies execute, in a bounded MicroPython
sandbox during fixture tests or runs.

* `tool("package.name", version="...", connection="alias")` declares a
  callable tool selector. Use the version from `show_node` for curated
  packages; omit it for remote tools. The connection is an alias, not a
  credential. Reuse a definition in multiple steps if needed.
* `StateGraph(inputs={"owner": Input(str, min_length=1)})` declares inputs.
  Types are `str`, `int`, `float`, `bool`, `dict` and `list[<type>]`.
  `Input` supports `min_length`, `max_length`, `pattern`, `minimum`,
  `maximum`, `min_items` and `max_items` where applicable.
* `graph.add_node("step", operation(arg=state.owner))` binds a stable step
  ID and arguments. Names for inputs and steps must be distinct lowercase
  ASCII identifiers, start with a letter, contain at most 64 characters
  and not be Python keywords. Arguments may be JSON literals, lists,
  dictionaries with string keys, or references like `state.fetch.body`.
  Literal subscripts select keys or nonnegative indices. Use an inline
  dictionary for argument names Python cannot write:
  `operation(**{"reply-to": state.sender})`. Do not unpack variables.
* `graph.add_edge(START, "step")` and `graph.add_edge("step", END)`
  define execution order. Data references do not create edges. A node may
  read only inputs or results guaranteed on every route to that node.
* Two outgoing edges fork. `graph.add_edge(["a", "b"], "join")` waits
  for both. Separate incoming edges are only valid when their routes are
  mutually exclusive. Writes must run alone in their graph step; join
  parallel reads before a dependent write.
* `graph.add_conditional_edges("step", state.step.status == "ready",
  {True: "next", False: END})` uses only `==` or `!=` between a
  state reference and a literal, with both Boolean destinations. A router
  may read the step that just completed. Do not pass a Python router.
* For iteration, compile a child graph first as `child = graph.compile(
  output=...)`, then bind `each(child, over=state.rows,
  inputs={"row": item}, concurrency=3)` as a node in the parent. Only
  explicit child inputs cross the boundary; `item` is legal only in that
  mapping. Results retain input order; an empty list yields an empty list.
  Each collection allows at most 100 items and concurrency 1 to 100. A run
  allows 10,000 child invocations, five nested collections and 100 expanded
  graph steps.
* `@node` defines a custom function with typed positional parameters and
  a return annotation. Use JSON types or `list[<type>]`; no imports,
  external names, defaults, host calls or arbitrary Python APIs. Its
  result must match the annotation. Fixtures cannot override custom
  results. Keep network and filesystem operations in MCP steps.

## Trigger declarations

Import `schedule` and `webhook` from `orcheo` and call them at module scope
anywhere in the file, including after `workflow = graph.compile(...)`. Each
call takes a unique name within the workflow. Arguments must be JSON literals.
Declarations are stored with the revision and remain inactive until an
operator activates them.

```python
schedule("daily", cron="0 9 * * *", timezone="UTC",
         inputs={"owner": "acme", "repo": "product"})
webhook("releases", inputs={"owner": "acme"},
        from_payload={"repo": "/repository/name"}, delivery_header="X-Delivery-ID",
        rate_limit={"requests": 20, "window_seconds": 60})
```

Schedules also accept `dtstart`, `timezone` and an optional `rrule` for
calendar schedules. Use either `cron` or `dtstart`. Webhook `from_payload`
maps workflow input names to JSON pointers. Fixed and mapped names cannot
overlap. The compiler checks names and fixed values against the input schema.
At delivery time Orcheo validates the mapped values before starting a run.
An optional `delivery_header="X-Delivery-ID"` identifies a logical delivery for deduplication.
Send the same value on retries and a fresh value for each new delivery. Without
the header, Orcheo uses the request body digest.
The optional rate limit counts new runs per trigger in a rolling window.
Requests must be 1–100,000 and window seconds 1–86,400. Started delivery
retries do not consume another slot; a limited delivery can retry after the
`Retry-After` delay. Omitting the limit leaves the queue limit in force.

Declared webhooks accept workspace API keys with execute permission in the
Authorization bearer header. The trigger runs as its owner with the stored
revision approval. Activate or promote declarations from the workflow's
Triggers tab. Promotion preserves the trigger URL and its active or paused
state. Publishing alone leaves live triggers on their previous revisions.

## Differences from LangGraph

This is a static dialect, not the LangGraph Python API. There is no
arbitrary Python execution, mutable shared state, loops, reducers,
callable routers, general `Send` or dynamic graph construction in a
workflow. Graphs must be acyclic; each step runs at most once per graph
invocation. A list-source join must not wait on a possibly skipped
predecessor. Only the named output projection is returned. Orcheo generates
private LangGraph state keys and adapts each step to a partial update;
author names remain visible in diagnostics, previews and run records.

## Example: read and export

Use the versions and aliases shown by your catalog and connections. The
release example needs the hosted GitHub tool in the workspace catalog or an
offline catalog snapshot.

```python
from orcheo import END, START, Input, StateGraph, state, tool

read = tool("github_oauth.get_latest_release", connection="source")
write = tool("filesystem.write_file", version="1.0.0", connection="docs")
graph = StateGraph(inputs={"owner": Input(str, min_length=1), "repo": Input(str, min_length=1)})
graph.add_node("fetch", read(owner=state.owner, repo=state.repo))
graph.add_node("save", write(path="/exports/latest.md", content=state.fetch.body))
graph.add_edge(START, "fetch")
graph.add_edge("fetch", "save")
graph.add_edge("save", END)
workflow = graph.compile(name="release-notes", output={"tag": state.fetch.tag_name})
```

Pass source to `validate_workflow`; use its input schema and write set.
`preview_workflow` with inputs shows calls and destinations. Test with
`test_workflow` using a named fixture object such as
`{"success.json": <fixture>}`, where the fixture is:

```json
{
  "inputs": {"owner": "acme", "repo": "widget"},
  "steps": {
    "fetch": {
      "expectTarget": {"tool": "github_oauth.get_latest_release", "connection": "source"},
      "expectArgs": {"owner": "acme", "repo": "widget"},
      "returns": {"tag_name": "v2.1.0", "body": "Notes"}
    },
    "save": {
      "expectTarget": {"tool": "filesystem.write_file", "version": "1.0.0", "connection": "docs"},
      "expectArgs": {"path": "/exports/latest.md", "content": "Notes"},
      "returns": "File written"
    }
  },
  "expectCalls": ["fetch", "save"],
  "expectOutputs": {"tag": "v2.1.0"}
}
```

For a missing body, supply only the fetch step, set `expectCalls` to
["fetch"] and replace `expectOutputs` with
`"expectFailure": {"code": "MISSING_STATE_VALUE", "step": "save",
"path": "/steps/save/args/content"}`. No write should occur. A fixture
can also expect a failure; check each fixture's `ok` and
`workflowOutcome`. With a lock, expected targets include connection IDs
when pinned; obtain those IDs from reviewed connections.

## Example: custom logic, branching and iteration

This example has no provider calls. The child selects a label for each
integer; the parent collects the labels in input order.

```python
from orcheo import END, START, StateGraph, each, item, node, state

@node
def classify(value: int) -> str:
    if value == 0:
        return "zero"
    return "nonzero"

@node
def identity(value: str) -> str:
    return value

child = StateGraph(inputs={"value": int})
child.add_node("classify", classify(value=state.value))
child.add_node("label", identity(value="zero"))
child.add_conditional_edges("classify", state.classify == "zero", {True: "label", False: END})
child.add_edge(START, "classify")
child.add_edge("label", END)
sub = child.compile(output=state.classify)

graph = StateGraph(inputs={"values": list[int]})
graph.add_node("rows", each(sub, over=state.values, inputs={"value": item}, concurrency=3))
graph.add_edge(START, "rows")
graph.add_edge("rows", END)
workflow = graph.compile(name="classify-values", output=state.rows)
```

```json
{"inputs": {"values": [0, 2]}, "steps": {}, "expectCalls": [], "expectOutputs": ["zero", "nonzero"]}
```

## Validate, edit and run

Use `validate_workflow` before previewing or testing. Diagnostics include
codes and, when available, a source location, step, path and repair hint.
Fix unknown tools or arguments using `show_node`; fix unavailable state
references by checking edges and branch paths. Fixture mismatches report
the target, arguments, calls or outputs to correct. Tests use synthetic
responses and never contact providers.

To publish, call `resolve_workflow` with base "new" or the current revision,
review the pins and plan digest, then test with the returned lock and
publish with that lock and the reviewed digest. To edit, start with
`get_revision` source and lock; retain unchanged pins and update the
fixtures. A stale base requires fetching the new head and reapplying the
edit. Publishing does not run the workflow.

For a published revision, call `preview_revision` with inputs. Show the
user the write steps and destinations and obtain authorization before
calling `new_request_key` and `submit_run` with the exact write set and
preview approval. Repeated writes use graph qualified paths and invocation
limits from the preview. Follow with `get_run`. A write with an unknown
outcome may have happened: inspect the destination before any new run.
Reuse a request key only for an identical submission. Permissions govern
workspace operations; offline tools need no grant.
