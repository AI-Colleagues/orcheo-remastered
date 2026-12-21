# Orcheo technical design

**Status** Private MVP accepted · [Acceptance report](acceptance.md) · [Product requirements](requirements.md) · [Delivery plan](plan.md)

Orcheo uses **LangGraph as its graph engine**. A recipe is a single Python
file using a small dialect of the [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api).
An author defines operations, binds their arguments in `add_node`, then wires
them with `add_edge` and `add_conditional_edges`. Edges determine execution
order. A data reference never adds an edge.

The recipe imports names from `orcheo`. The compiler reads the declarations
from the Python abstract syntax tree (AST). Only the trusted backend constructs
and runs a native LangGraph `StateGraph`. The two APIs differ where Orcheo
provides tool discovery, state generation and static checks.

## A complete recipe

In [release.py](examples/release.py), the operator binds `source` to a
read-only GitHub connection and `docs` to a confined export directory.
The versions identify proposed Orcheo package releases.

```python
from orcheo import END, START, Input, StateGraph, state, tool

# Definitions
read_release = tool("github.get_latest_release", version="1.0.0", connection="source")
write_file = tool("filesystem.write_file", version="1.0.0", connection="docs")

# Inputs and nodes
graph = StateGraph(inputs={
    "owner": Input(str, min_length=1),
    "repo": Input(str, min_length=1),
})
graph.add_node("fetch", read_release(owner=state.owner, repo=state.repo))
graph.add_node("save", write_file(path="/exports/latest.md", content=state.fetch.body))

# Edges and exported result
graph.add_edge(START, "fetch")
graph.add_edge("fetch", "save")
graph.add_edge("save", END)

workflow = graph.compile(name="release-notes", output={"tag": state.fetch.tag_name})
```

The graph reads the release and then exports its notes. The string `"fetch"`
is both the node ID in edges and the result key in `state.fetch.body`.
Reversing the edges to run `save` first is a compile error. Moving the two
`add_node` declarations alone does not change the execution order.

The author keeps one fixture per case in a directory, here
[`fixtures`](examples/fixtures). The following `success.json` fixture
supplies the workflow inputs and normalized node results, and asserts the
exact target and arguments of each call. All names and values are
illustrative.

```json
{
  "inputs": { "owner": "acme", "repo": "widget" },
  "steps": {
    "fetch": {
      "expectTarget": {
        "tool": "github.get_latest_release",
        "version": "1.0.0",
        "connection": "source"
      },
      "expectArgs": { "owner": "acme", "repo": "widget" },
      "returns": { "tag_name": "v2.1.0", "body": "Improved search." }
    },
    "save": {
      "expectTarget": {
        "tool": "filesystem.write_file",
        "version": "1.0.0",
        "connection": "docs"
      },
      "expectArgs": { "path": "/exports/latest.md", "content": "Improved search." },
      "returns": "File written"
    }
  },
  "expectCalls": ["fetch", "save"],
  "expectOutputs": { "tag": "v2.1.0" }
}
```

The preview shows `fetch → save`, both connection aliases, the destination,
the potential overwrite and the unresolved source of `content`. The fixture
test resolves that value. The following `missing-body.json` fixture tests a
missing release body. It expects an error before any call to the fixture
writer.

```json
{
  "inputs": { "owner": "acme", "repo": "widget" },
  "steps": {
    "fetch": {
      "expectTarget": {
        "tool": "github.get_latest_release",
        "version": "1.0.0",
        "connection": "source"
      },
      "expectArgs": { "owner": "acme", "repo": "widget" },
      "returns": { "tag_name": "v2.1.0" }
    }
  },
  "expectCalls": ["fetch"],
  "expectFailure": {
    "code": "MISSING_STATE_VALUE",
    "step": "save",
    "path": "/steps/save/args/content"
  }
}
```

The other invalid bodies use the same call expectation, one fixture each.

| Fixture | Body | Expected failure code | Step | Diagnostic path |
| --- | --- | --- | --- | --- |
| `missing-body.json` | Absent | `MISSING_STATE_VALUE` | `save` | `/steps/save/args/content` |
| `null-body.json` | `null` | `INVALID_NODE_RESULT` | `fetch` | `/steps/fetch/result/body` |
| `empty-body.json`, `whitespace-body.json` | Empty or whitespace-only string | `INVALID_ARGUMENT_VALUE` | `save` | `/steps/save/args/content` |

The normalized release contract allows an absent body or a string. The
current GitHub server's structured result omits an empty body, and a
decoder for any other representation maps a provider's `null` body to an
absent one, so a release without notes normally ends with
`MISSING_STATE_VALUE`. A normalized `null` can come only from a faulty
decoder or fixture, so it fails result validation. Missing bindings and
blank content fail validation before dispatch. All of these cases leave
the file untouched.

## What changes from LangGraph

| Author writes | Orcheo compiles | LangGraph runs |
| --- | --- | --- |
| `StateGraph(inputs={...})` | Check input names and generate a state schema with one generated key per input and per node result. | A [native StateGraph](https://reference.langchain.com/python/langgraph/graph/state/StateGraph) whose keys never use author-chosen names. |
| `graph.add_node("fetch", read_release(...))` | Resolve the tool contract and create a callable that binds and validates arguments. | A node with a generated name, such as `s1`, that returns a partial state update under the same key, such as `{"s1": result}`. |
| `graph.add_edge(START, "fetch")` | Check endpoints and preserve the declared edge. | The same edge, including the native start and end sentinels. |
| `graph.add_conditional_edges(source, predicate, routes)` | Turn a restricted state comparison into a trusted routing function. Check both destinations. | A [conditional edge](https://reference.langchain.com/python/langgraph/graph/state/StateGraph/add_conditional_edges) with a callable and path map. |
| `workflow = graph.compile(name=..., output=...)` | Mark the root and record its output projection. | A compiled graph. Orcheo returns only the named projection to the caller. |

Author-chosen names never reach LangGraph. LangGraph keeps its own routing
state in channels such as `__start__` and `branch:to:save`, and a state key
with the same name shares that channel. In a probe, an input named
`branch:to:save` started `save` before `fetch` finished and then ran it a
second time. The adapter therefore generates every LangGraph node name and
state key from the canonical IR, such as `i1` for an input and `s1` for a
step's node and result key. Diagnostics, fixtures, previews and run records
use the author's names, and the mapping stays inside the adapter.

The only operations specific to an integration are catalog entries.
`tool("server.tool")` splits at the first dot. The first segment names a
registered server package, such as `github`, and the remainder is its exact
tool name.
Publishing pins the tool contract, package version and connection.
Multiple nodes can use one definition with different argument bindings.

### State and routing rules

- The first argument to `add_node` is the stable ID within its graph.
  Input and node names must be distinct. Both must be lowercase ASCII
  identifiers of at most 64 characters that start with a letter and are not
  Python keywords, so `state.<name>` always parses. Renaming a Python tool
  variable leaves node IDs and routing intact. Exactly one `compile`
  declaration assigns the named root to `workflow`. Its literal `name`,
  made of lowercase letters, digits and hyphens, is the recipe ID within
  the workspace. Other compiled graphs are local subgraphs that can be
  referenced by later declarations in the same file.
- `state` is a symbolic reference local to the graph receiving the declaration.
  `state.pulls.items` means the JSON field named `items`. A literal subscript
  can select a non-identifier key or array index. There is no method dispatch.
  Every input declares a type, either a plain type such as `str` or an
  `Input` that adds constraints.
- A node may read only inputs and results guaranteed available on every
  route to it.
- The MVP supports one acyclic path from `START` to `END`. Reject duplicate
  IDs, unknown endpoints, disconnected nodes, unsupported graph shapes and
  output references unavailable at termination. Complete registration of
  all nodes before checking edges and references.
- After the MVP, a router may additionally read the node that just
  completed. Start with predicates comparing a state path to a literal
  using `==` or `!=` and an explicit destination for each Boolean outcome.
  A multi-source join guarantees all named predecessors. An exclusive branch
  guarantees only values common to the possible paths after they rejoin.
  Whenever a successful route enables any predecessor of a multi-source
  join, it must enable all of them. Reject joins that could wait for a
  skipped predecessor.
- After the MVP, each step must execute at most once per invocation of its
  graph. If multiple incoming triggers for a step can activate on the same
  route, require an explicit list-source join. Separate incoming edges may
  converge at a step only when the compiler can prove their triggers are
  mutually exclusive. Reject ambiguous convergence and competing triggers
  into a multi-source join.

### Branches, joins and iteration

The [PR triage recipe](examples/pr_triage.py) illustrates the next stage.
Its provider contracts are illustrative. The current GitHub server, for
example, reads check runs and reviews through methods of one
`pull_request_read` tool, which [M5](plan.md#graph-extensions) adapts. This
is the entire routing block for a single PR.

```python
review.add_edge(START, "checks")
review.add_edge(START, "reviews")
review.add_edge(["checks", "reviews"], "verdict")
review.add_conditional_edges(
    "verdict",
    state.verdict.status == "ci_failed",
    {True: "ticket", False: END},
)
review.add_edge("ticket", END)
```

Two outgoing edges make both reads eligible. The [list-source edge](https://reference.langchain.com/python/langgraph/graph/state/StateGraph/add_edge)
waits for both. Two individual edges into `verdict` would not express that
barrier. When concurrent paths have different lengths, individual incoming
edges can activate the destination more than once. Reject such a graph
during compilation, even if the destination does not perform a write.
Each adapter updates just its own state key. The subgraph returns
`state.verdict` on either successful route. Returning `state.ticket` would
be invalid because a passing PR skips that node.

The batch graph binds `each(review_pr, over=state.pulls.items, ...)` to
the node `rows`. This is Orcheo's one collection helper. It generates an
internal [map-reduce graph using Send](https://reference.langchain.com/python/langgraph/types/Send).
Each invocation gets its ordinal and only the explicitly bound child inputs.
`item` is legal only inside that input mapping. Keep child state private.
Collect indexed results with a reducer and restore input order before
emitting `rows`. An empty list bypasses dispatch and produces `[]`. The
batch's conditional edge then bypasses both digest and notification.

Enforce `each(concurrency=...)` at the child invocation boundary and reject a
list that exceeds the configured item limit before starting any child.
A separate workspace limit controls tool calls. LangGraph's inherited
concurrency setting can also constrain parallel steps inside the child.

Use the path of step IDs through the graph as the stable write authorization
identity, expressed as a JSON array. For example, `["rows", "ticket"]`
identifies the conditional ticket step. Each step invocation also records the
zero-based ordinal at every enclosing `each` boundary. The first two ticket
invocations have paths `["rows", 0, "ticket"]` and
`["rows", 1, "ticket"]`. Reusing a subgraph at another step gives it a
different path.

Preview each conditional write with its potential invocation count, using
the configured item bound when the collection is unresolved. A live request
must explicitly authorize each potentially executed write path, with a
maximum number of invocations per run for repeated writes. Include these
limits in the request digest. In the dispatch transaction, check the grant
and serialize reservations for each run and write path. Count every committed
dispatch reservation against the limit, including unresolved attempts.
Exceeding the limit fails before the next write request. Root-level MVP
write approvals such as `--allow-write save` map to `["save"]` with a
limit of one. Reject a second dispatch reservation for the same invocation
path before sending any request, even if its graph-qualified write path
still has unused approved invocations.

When any child fails, immediately close the run's in-memory dispatch gate
and recheck it before each transport send, using the synchronization
described below. Settle calls already sent, recording their individual
outcomes. LangGraph cancels sibling tasks when one fails, so settling relies
on dispatches that run outside its cancellation scope, as described in
[worker and failure semantics](#worker-and-failure-semantics). Mark any
unresolved dispatched write and the run `unknown`. Preserve completed writes
and skip dependent steps, including the batch digest and notification.
Never replay a partial batch automatically.

### Python sandbox for custom nodes

Run each `@node` in a fresh [`micropython-wasm` WASI instance](https://github.com/simonw/micropython-wasm#api).
LangGraph, recipe compilation and MCP clients stay on the host. Functions
target the [MicroPython language subset](https://docs.micropython.org/en/latest/genrst/index.html).
Keep the single-file authoring syntax in [pr_triage.py](examples/pr_triage.py).

1. Extract the function definition without its decorator using the AST.
   Only the function reaches the guest, so validation rejects references
   to names other than its parameters, locals and MicroPython builtins, and
   imports outside an allowlist. Compile it with the pinned MicroPython
   runtime without calling it, so unsupported syntax fails before
   publication. Record its typed signature and source hash in the plan,
   and its runtime versions and WASI artifact digest as provenance.
   Validation and preview never call the function. Every fixture test calls
   it in the sandbox with its resolved arguments, so publication and upgrade
   checks exercise the logic that selects a route. A fixture supplies
   results only for MCP steps. One that supplies a custom node's result is
   rejected.
2. At execution, pass only the selected definition and its bounded JSON
   arguments to a disposable worker. A generated guest wrapper decodes
   the arguments as data and calls the function. Leave host callbacks and
   directory mounts disabled. Provide no network, credentials or graph
   context. Discard the instance after every call, including failures.
3. Require a single JSON envelope on stdout, such as `{"result": "ready"}`.
   Validate the result against the declared return type before updating
   LangGraph state. Reject extra output, malformed JSON and schema mismatches.
   Report a safe step error for unsupported code, traps and timeouts.
   Never retry the function in host Python.

The [compatibility check](checks/micropython_nodes.py) uses the package
defaults: a 16 MiB guest memory limit, 20 million units of Wasmtime fuel and
a one-second timeout. These are test settings. For live runs, enforce worker
CPU, memory and deadline limits externally and bound stdout and stderr
**during capture**. `micropython_wasm.run()` collects both streams in memory
without a limit, which suits the check but not live runs. Use a runner that
stops capturing at the output budget, and keep the worker memory limit as a
backstop. The [package security notes](https://github.com/simonw/micropython-wasm#security-notes)
explain the host limits. The package's `host_result_bytes` controls callback
responses, so it cannot enforce the guest output budget.

`micropython-wasm` is an experimental alpha release, and its README says it
is not a complete security boundary by itself. Keep it behind an Orcheo
interface that takes a definition and JSON arguments and returns a JSON
result, so the runtime can be replaced without changing recipes.

### Compilation and execution

1. **Parse.** Read the Python AST. Accept the Orcheo import, documented
   declarations, literal bindings and supported builder calls. Never import
   the recipe, evaluate module expressions or execute recipe code to build
   a graph. Reject arbitrary calls. Treat future `@node` bodies as opaque.
2. **Resolve.** Look up literal tool names in a local catalog snapshot.
   For a new recipe, an omitted version selects the single recommended
   version and an omitted connection alias defaults to the server name,
   such as `github`. When
   reviewing or editing a published revision, use its exported lock file
   and preserve existing pins. Check argument names, types, routing and
   state availability. Flag optional paths for runtime checks.
3. **Record.** Emit a versioned JSON intermediate representation (IR)
   containing the resolved nodes, arguments, state paths, edges and output
   projections. Store the original source, source map, compiler version
   and tested backend version with the revision as provenance. The IR also
   powers offline preview without starting a graph or contacting an MCP
   server. Pins are the resolved facts that the source does not determine:
   each step's package version, manifest digest and upstream contract
   fingerprints, and its connection ID and policy version. Hash the
   canonical execution plan together with its pins. The plan part covers
   the IR version, declared input schema including constraints, qualified
   tool names, arguments, routes, output projections and any custom-node
   source hashes. Adding or changing a pin, including a policy version on
   an otherwise unchanged binding, changes
   the digest and needs explicit acceptance at publication. Changing only
   the plan part also changes the digest but needs no acceptance. Keep
   source locations, registration order and provenance out of the digest.
   [Upgrades and patches](#upgrades-and-patches) explains how compiler,
   runtime and server-build changes are verified.
4. **Execute.** A trusted adapter constructs a native graph from the IR,
   using only generated node names and state keys, and calls LangGraph's
   `compile` and `ainvoke`. Both fixture and live runs use
   this adapter with different node executors. Validate actual inputs,
   resolved arguments and results. Missing values differ from null.

LangGraph owns graph scheduling, branch selection and joins. Orcheo owns
workflow revisions, the run queue, tenant context, permissions, connection
resolution, tool calls and the durable record of external writes. Avoid
implementing a second scheduler for individual steps. The MVP's single path
needs little scheduling. Running it through LangGraph from the start still
gives fixture and live runs one execution path, and proves the adapter's
naming and dispatch rules on the simplest graph before M5 relies on
branches, joins and `Send`. The semantics check below guards the LangGraph
behaviors that these rules assume.

### Prototype evidence

A temporary adapter parsed both examples and ran their graphs against
LangGraph 1.2.15 with offline MCP fixtures. The PR workflow ran the actual
`classify` and `render` functions using `micropython-wasm` 0.1a2 with
Wasmtime 51.0.0. The release example returned the expected tag and suppressed
the write on a missing body. Empty, single-PR and multi-PR batches covered
both ticket routes.
A separate concurrency test forced out-of-order completion. Five active
PRs reached ten concurrent reads. The 13-PR run collected results in order,
created four simulated tickets and sent one simulated digest.
Later probes against LangGraph 1.2.15 confirmed four behaviors these rules
account for. Separate incoming edges from paths of unequal length run their
destination twice. A join waiting for a skipped node never runs and raises
no error. A failing task cancels sibling tasks while they await replies. A
state key spelled like an internal channel, such as an input named
`branch:to:save`, triggers that node out of order.

Run `uv run --script project/checks/micropython_nodes.py` from the repository
root to repeat the custom-node checks on the trusted example. They cover
classification, rendering, fresh instances and fuel exhaustion. The
[LangGraph check](checks/langgraph_semantics.py) repeats the probes,
including cancellation of pending `Send` children, and checks that
LangGraph's internal names cannot match generated ones, with
`uv run --script project/checks/langgraph_semantics.py`. Full grammar
validation, production worker isolation, durable recovery and live MCP
integrations remain implementation work.

## The agent interface

These are proposed commands. The first group uses only a bundled catalog
and local files, so it also works in a clean CI environment.

```sh
orcheo schema release.py --json
orcheo nodes search release --json
orcheo nodes show github.get_latest_release --json
orcheo nodes show filesystem.write_file --json
orcheo validate release.py --json
orcheo preview release.py --input input.json --json
orcheo test release.py --fixture fixtures --json
```

Schema returns the generated input contract. Search returns a bounded page
of IDs, summaries and effects. Show returns one contract, a copyable step
example and policy requirements. Preview emits an
ordered call list and marks unresolved bindings. It cannot certify current
access. Preview and run read their inputs from a file such as `input.json`,
here `{"owner":"acme","repo":"widget"}`. A test takes its inputs from the
fixture instead, so a stored fixture reproduces the test exactly.
`--fixture` accepts a fixture file or a directory of them and can be
repeated. Tests
inject a fixture executor with no live fallback. The same argument checks
and result validation apply to fixture and live execution. Provider
contract tests separately exercise raw MCP replies.

Each MVP fixture declares its workflow `inputs`, the exact ordered
`expectCalls` and either `expectOutputs` or `expectFailure`. The inputs must
satisfy the recipe's input schema, or the test fails before the graph
starts. Each MCP step fixture also declares
`expectTarget` with the qualified tool name, exact package version and
connection alias after applying defaults, as well as `expectArgs` with the
exact resolved arguments.
When testing with a lock file, require the additional `connectionId` field
inside `expectTarget` and compare it with the step's pinned connection ID.
For a standalone recipe the connection is unresolved and the field is
absent. Take expected IDs from connections the author or operator has
reviewed. Never fill them automatically from the plan under test.

Instrument entry to the fixture executor before looking up the step fixture
or comparing its target and arguments, and record every attempted step ID.
Even a rejected fixture call appears in the observed call list. At
termination, including on an error, compare the observed calls to
`expectCalls` and check that all declared step fixtures were consumed.
An expected workflow failure must match the specified code, step and path.
Missing fixtures, mismatched targets or arguments, unexpected calls and
other fixture assertion failures always fail the test independently of the
workflow diagnostic.

For `test --json`, return `observedCalls`, `workflowOutcome` and
`workflowDiagnostics` in `data`, including for a failed assertion. With
several fixtures, `data.fixtures` lists one such result per file, and the
test passes only when every fixture does. The top-level `ok` and exit code
describe the test result. A matching expected
failure with all assertions satisfied returns `ok: true` and exit code
`0`. An assertion mismatch returns `ok: false` and exit code `2`.
Keep fixture arguments and raw results out of routine diagnostics.

The missing-body fixture produces a response of this form.

```json
{
  "version": 1,
  "ok": true,
  "data": {
    "observedCalls": ["fetch"],
    "workflowOutcome": "failed",
    "workflowDiagnostics": [
      {
        "code": "MISSING_STATE_VALUE",
        "step": "save",
        "path": "/steps/save/args/content"
      }
    ]
  },
  "diagnostics": []
}
```

Every `--json` response is one versioned object on stdout. Progress belongs
on stderr. Exit codes are `0` for success, `2` for invalid input or a failed
assertion, `3` for access or version conflicts and `1` for operational failure.
A command that waits for a run also reports how the run ended: `4` when it
`failed` or was `cancelled`, `5` when its outcome is `unknown` and `6` when
the wait timed out while the run continues. `data.state` always carries the
run's state. An example response after an agent types `contents` is shown
below.

```json
{
  "version": 1,
  "ok": false,
  "data": null,
  "diagnostics": [
    {
      "severity": "error",
      "code": "UNKNOWN_ARGUMENT",
      "step": "save",
      "path": "/steps/save/args/contents",
      "source": { "file": "release.py", "line": 13, "column": 62 },
      "expected": ["path", "content"],
      "hint": "Rename contents to content."
    }
  ]
}
```

Source locations use 1-based lines and columns, with columns counted in
Unicode code points. Python's AST reports 1-based lines but 0-based UTF-8
byte offsets for columns, so the compiler converts the columns.

The second group uses the private service. Every publication starts from a
lock file that the service resolves, so connections are reviewed before any
revision exists. Assume the first publication returns `r1` and submission
returns `run_42`. Clients use the actual IDs returned.

```sh
orcheo connections list --json
orcheo recipes resolve release.py --base new --lock-out release.candidate.lock.json --json
orcheo preview release.py --lock release.candidate.lock.json --input input.json --json
```

Resolve returns a candidate lock, its plan digest and the pins it adds or
changes. The versioned lock file distinguishes candidate and published
revision locks. It carries the workspace and recipe IDs, base or revision ID,
source and plan digests, compiled IR, compiler and backend versions, exact
catalog manifests and their digests, and pins indexed by step path with the
literal tool selector, connection ID and policy version. Include only public
package metadata and authorized connection summaries. Omit credentials,
secret handles, launch settings and run
payloads.

After reviewing the connection summaries, copy the `fixtures` directory to
`release.fixtures` and add each step's reviewed connection ID to every
`expectTarget`. For example, if the approved export connection has ID
`conn_docs_42`, the writer's expected target becomes

```json
{
  "tool": "filesystem.write_file",
  "version": "1.0.0",
  "connection": "docs",
  "connectionId": "conn_docs_42"
}
```

Use each step's own reviewed ID. Set `reviewed_plan_digest` to the digest
you reviewed, then test the candidate and publish it with its fixtures.

```sh
orcheo test release.py --lock release.candidate.lock.json --fixture release.fixtures --json
orcheo publish release.py --base new --lock release.candidate.lock.json --accept-pin-changes "$reviewed_plan_digest" --fixture release.fixtures --json
```

Publication requires `--accept-pin-changes` with the exact candidate digest
whenever it adds or changes pins, which includes every pin of a new recipe.
Every publication needs at least one fixture that ends successfully, and
the successful fixtures together must reach every write step. Expected
failures, such as the invalid release bodies, are further evidence that
later upgrades must preserve. The service validates each fixture's inputs
against the recipe's input schema, reruns every fixture, rejects the
publication if any fails and stores each fixture with its inputs. Later
checks rerun them from the revision record alone. On success the CLI writes
the new revision's lock to the source's companion lock path,
`release.lock.json` here, or to `--lock-out`.

An operator reviews the published revision offline before authorizing its
writes. Set `approval` to the write approval that preview reports for the
fetched revision. It combines the workspace, recipe and revision IDs with
the plan digest. Preview reports an approval only from a published revision
lock whose recipe name, exact source digest (including comments and
registration order) and plan digest all match the reviewed file. Candidate
locks and edited copies do not yield an approval, even with an unchanged
plan digest.

```sh
orcheo recipes history release-notes --json
orcheo recipes get release-notes@r1 --out review.py --json
orcheo preview review.py --lock review.lock.json --input input.json --json
orcheo test review.py --lock review.lock.json --fixture review.fixtures --json
orcheo runs new-key --json
orcheo run release-notes@r1 --input input.json --allow-write save --approval "$approval" --key "$request_key" --wait --json
orcheo runs get run_42 --json
```

Running a revision that was already reviewed needs no local copy.
`orcheo recipes preview release-notes@r1 --input input.json --approval-out
approval.json` calls the API's revision preview, as the console and MCP
server do, and writes the revision's approval for
`orcheo run ... --approval-file approval.json`. It exits with code `3` and
the blocking diagnostic when the revision can't run now. The approval names
the revision, not its inputs, so one approval serves every run of that
revision.

Set `request_key` to the complete key returned in `data.key` by
`runs new-key` and save it with the submission before invoking
`orcheo run`. Reuse that exact key for retries, including from another machine.
Generate a new key only for a deliberate new submission. See
[backup and restore](#backup-and-restore).

With `--out`, the caller gets the original recipe in `review.py`, a
companion lock file named `review.lock.json` and the stored fixtures in
`review.fixtures` by default. Use `--lock-out` and `--fixtures-out` to
choose other locations. The JSON response on stdout identifies the revision
and every exported file. Testing the exported fixtures repeats the evidence
that publication stored. A run that authorizes writes must pass the write
approval in `--approval`. The service checks that it names the workspace,
recipe and revision being run and that revision's plan digest. An approval
prepared for one revision therefore cannot authorize another, even when a
comment-only edit, reordered registrations or a copy under another recipe
name leaves the plan digest unchanged. Submission returns a run ID
immediately. `--wait` blocks until the run reaches a final state or its
`--timeout` expires, 10 minutes by default. Without it, inspect the
returned state to determine the final outcome.

The recipe remains a single Python file. The lock file provides the saved
resolution context for offline review and editing. With unchanged source,
preview uses the saved IR and fixture execution uses the pinned plan. With
edited source, the compiler matches each step by its stable graph-qualified
path and checks that its literal tool selector (qualified name, version and
connection as written, including omissions) is unchanged before reusing its
saved pins. Two steps using the same selector may have different pins after
a targeted refresh. Preserve each independently. A new step or a changed
selector requires a candidate resolution from the service. Current catalog
defaults and current alias mappings never replace saved pins during an
ordinary edit. Offline schema, validation, preview and test
commands discover the companion lock, `review.lock.json` for `review.py`,
automatically. `--lock` selects a different file, and `--no-lock` checks the
source alone against the bundled catalog, with fixtures that omit
`connectionId`. Verify the saved plan and manifest digests before using the
lock. Fail with a diagnostic if a required pinned manifest is unavailable,
the IR version is unsupported or the lock is inconsistent. A new standalone
recipe without a lock uses the bundled catalog.

A filename change requires just this edit.

```diff
-graph.add_node("save", write_file(path="/exports/latest.md", content=state.fetch.body))
+graph.add_node("save", write_file(path="/exports/release.md", content=state.fetch.body))
```

Update the expected path in `review.fixtures/success.json`, repeat the
offline checks with `--lock review.lock.json` and publish the edit.

```sh
orcheo publish review.py --base r1 --lock review.lock.json --fixture review.fixtures --json
```

An argument-only edit keeps every pin, so it needs no accepted digest. Any
run that authorizes its writes still needs a write approval for the new
revision.
Publishing an edit requires the expected base and a lock file associated
with that recipe and base. The source's `name` must match the lock's
recipe, so a renamed source fails with a conflict and is published as a
new recipe with `--base new`. The client sends its resolved pins and
execution plan digest. The service uses the authoritative base revision,
verifies the requested pins against its catalog and connection records,
recompiles the source in that context and compares the resulting digest.
If an unchanged binding becomes unavailable, or its policy version changes,
return a conflict. A stale base returns the current revision ID for a
refetch and merge.

To add a new tool selector or deliberately update a pinned contract or
connection, obtain a candidate lock file from the service.

```sh
orcheo recipes resolve review.py --base r1 --refresh-pins --lock-out candidate.lock.json --json
orcheo preview review.py --lock candidate.lock.json --input input.json --json
```

The resolve command preserves existing step pins by default and fills in
pins for new steps and changed selectors. `--refresh-pins` resolves every tool
step in the source against current package recommendations and connection
bindings, respecting
explicit tool versions and aliases in the source. Naming steps, as in
`--refresh-pins save`, limits the refresh to those steps, leaving other
unchanged steps using the same selector pinned to their original values.
`--refresh-policies` adopts the current policy version of each pinned
connection and changes nothing else. Resolve returns the candidate plan
digest and the differences from the base, including any changed versions,
connection IDs and policies. Review those differences and copy
`review.fixtures` to `candidate.fixtures`. Update expected targets and
arguments for the changes that have been reviewed. Set
`reviewed_plan_digest` to the reviewed candidate's plan digest.

```sh
orcheo test review.py --lock candidate.lock.json --fixture candidate.fixtures --json
orcheo publish review.py --base r1 --lock candidate.lock.json --accept-pin-changes "$reviewed_plan_digest" --fixture candidate.fixtures --json
```

The server verifies the requested bindings, including their current policy
versions, and the accepted digest in the publication transaction. It
rejects any intervening change that makes the candidate invalid. A freshly
resolved candidate with a changed policy version must also require
acceptance of its new digest.

### MCP server

The MCP server offers the same steps to agents as MCP tools, for clients that
work through tools rather than a shell. It is a thin layer over the CLI's
code. Offline tools call the shared compiler and fixture executor, and every
other tool makes one API operation call, so the API authorizes every call as
it does for the CLI. It has two transports:

- `orcheo mcp` runs over stdio and calls the API with the token in
  `ORCHEO_TOKEN`. It has no database access and keeps no state beyond lock
  handles.
- The API serves it at `/mcp` over stateless Streamable HTTP: each POST
  carries one message and gets one JSON answer, with no event stream. Callers
  authorize with OAuth or a grant token, and each tool call runs the API
  operation in process as the caller. Requests from another browser origin
  are refused. Lock handles are kept in memory for each actor.

| Tools | Equivalent |
| --- | --- |
| `search_nodes`, `show_node` | `orcheo nodes search`, `orcheo nodes show` |
| `validate_recipe`, `preview_recipe`, `test_recipe` | `orcheo validate`, `orcheo preview`, `orcheo test` |
| `workspace_status`, `list_connections` | `GET /workspace`, `GET /connections` |
| `list_recipes`, `list_revisions`, `get_revision`, `preview_revision` | `GET /recipes`, `GET /recipes/{id}/revisions`, `GET /recipes/{id}/revisions/{revision}`, its `POST .../preview` |
| `list_runs`, `get_run`, `cancel_run` | `GET /runs`, `GET /runs/{id}` with an optional wait of up to 60 seconds, `POST /runs/{id}/cancel` |
| `resolve_recipe`, `publish_recipe` | `orcheo recipes resolve`, `orcheo publish` |
| `new_request_key`, `submit_run` | `orcheo runs new-key`, `orcheo run` |
| `pause_execution`, `resume_execution`, `check_runtime` | `orcheo workspace pause`, `orcheo workspace resume`, `orcheo runtime check` |

Tools exchange content instead of paths. Recipe source and fixtures travel
in the arguments. A lock returned by resolve, get or publish becomes a handle
derived from its digest, which later calls accept in place of the lock file
for as long as the server runs. The complete lock is accepted too. Errors are
tool results that carry the CLI's diagnostic codes, each with a hint toward
the next step. The tool list follows the caller's permissions, so a
read-only agent never sees publish or execute tools. The stdio server computes
it once at startup, and the endpoint on each request. Fixture guidance tells
agents to take expected connection IDs from the reviewed connections, never
from the lock under test. Grant and connection changes, server approval, loss
acknowledgment, installation and migration stay in the CLI.

The server implements the stateless 2026-07-28 revision of the protocol,
including `server/discover`, and serves clients of earlier revisions after
`initialize`. Over HTTP, a client of an earlier revision names it in the
`MCP-Protocol-Version` header. Requests run concurrently, a cancellation
notification ends a run wait without a reply, and the stdio process exits
when its client closes stdin.

## Components and trust boundaries

Use a shared Python AST compiler for local and service-side validation.
The typed JSON plan is the interface to the runtime. Start with a private
API and a supervised sequential worker on one host. The API remains available
for inspection when worker execution is paused. PostgreSQL holds the durable
queue and run history. This keeps local checks database-free and avoids a
second queue service. The tradeoff is that a live installation requires
PostgreSQL and a trusted host for the selected MCP servers. The live service
targets Linux with cgroup v2. Offline commands run wherever Python does.

```mermaid
flowchart LR
    A[Agent or maintainer] --> B[CLI]
    A --> Q[MCP server]
    B --> C[Local compiler and catalog]
    Q --> C
    C --> D[Preview or fixture test]
    B -->|Authenticated requests| E[Private API]
    Q -->|Authenticated requests| E
    E --> F[(PostgreSQL)]
    P[Local supervisor] -->|Manages worker and tool processes| G
    F -->|Queued run| G[Worker]
    G -->|Dispatch records and outcomes| F
    G --> L[Compiled LangGraph]
    L --> M[Orcheo node adapter]
    M -->|MCP tool| H[Connection resolver]
    M -->|Custom node after MVP| N[Isolated worker]
    N --> O[micropython-wasm]
    H --> I[MCP client]
    I --> J[GitHub server]
    I --> K[Filesystem server]
```

Bind the service to loopback by default. Operator-issued credentials grant
read, publish, execute or administer access independently. Keep credentials
outside recipes and command arguments. An editing agent can work offline or
receive read and publish access alone, and never needs administer access.
The server checks authorization on every operation. The write flag and the
write approval record intent and grant no permissions.

| API operation | Responsibility |
| --- | --- |
| `GET /connections` | List accessible aliases, connection IDs, package IDs and capabilities. Omit credential references and launch settings. |
| `POST /recipes/{id}/resolve` | Check publish access and prepare a candidate lock and plan digest against the expected base, including `new`. Refresh every selector, named steps or only policy versions on request. Return the proposed pin changes for review. |
| `POST /recipes/{id}/revisions` | Check base revision and that the source's name matches the recipe, recompile source, compare the resolved plan digest and verify the requested pins against current connection records. Require the accepted digest when pins are added or changed, including every pin of a new recipe. Require at least one successful fixture, with the successful fixtures together reaching every write step. Validate each fixture's inputs, run every fixture, reject the publication if any fails and store each fixture with its inputs. Return revision ID, plan digest and write set. |
| `GET /recipes/{id}/revisions` | List revision IDs, parents, timestamps and authors, newest first. |
| `GET /recipes/{id}/revisions/{revision}` | Return source, the stored fixtures with their inputs and the pinned resolution context for offline review, including the IR and safe connection summaries. |
| `GET /recipes` | List each recipe with its head revision, revision count, head author and time, step count, write set and most recent run. |
| `POST /recipes/{id}/revisions/{revision}/preview` | Preview a published revision from its stored source and lock as `orcheo preview` would, with optional inputs. Return the calls with resolved arguments, the write set and the revision's approval, whether it is the recipe head and whether it is currently executable or what blocks it. |
| `GET /workspace/epoch` | With execute access and verified, unpaused history, return the current restore epoch for creating request keys. |
| `GET /workspace` | Return the caller's actor and permissions and whether execution is paused and history verified. While history is unverified, only administer access may read it, as a snapshot. |
| `POST /runs` | With verified, unpaused history, look up the complete request key before checking revision executability. An identical request returns its run after an access check, even if the revision has since been blocked, and a different payload conflicts. Otherwise check the epoch encoded in the key, check that the write approval names the workspace, recipe and revision being run and that revision's plan digest, and check that the revision is executable with compatibility evidence for the active runtime and server builds. Authorize inputs and the exact write set, then durably enqueue. |
| `GET /runs/{id}` | Return state, step history, safe diagnostics and authorized named outputs. Each settled step records whether its call began sending, so a step that failed before dispatch reads as not sent. When the run did not succeed, list completed and unresolved writes first. |
| `GET /runs` | List safe run summaries newest first, without inputs or outputs, optionally filtered by recipe and state. Page with `limit` (1 to 200, default 50) and `before`, the last run ID of the previous page. While history is unverified, only administer access may read it, as a snapshot. |
| `POST /runs/{id}/cancel` | Cancel a queued run, or durably record the cancellation of a running run under the same lock used for dispatch and transport send. Acknowledgment guarantees that no new request will be sent for the run. Calls already sent still settle and record their outcomes. |

The API also serves a web console at `/ui/` for operators. It is a set of
static JavaScript modules with no build step or third-party code, served with
a restrictive content security policy. People sign in with an emailed code or
a grant token. It calls the operations above with that token or the session's
access token, which it keeps in the browser tab's session storage and renews
before it expires, and shows only the controls the grant allows. It hosts the
consent page for agents and lists and disconnects connected agents. It inspects recipes, revisions,
runs, the catalog and connections. It submits runs after their write steps
are authorized, cancels runs, pauses and resumes execution and runs the
compatibility check. Publishing,
connection and grant changes, server approval and loss acknowledgment remain
CLI operations.

### Sign-in and agent authorization

A grant identifies its actor by a token, an email address, or both. People
can sign in to the console with a one-time code sent to the grant's address,
and agents can be authorized with OAuth 2.1 to use the MCP endpoint as a
person. Both are implemented in the API with the standard library and the
existing database, and follow the same rules.

- Codes and tokens are random, and the database keeps only their digests. A
  code has six digits, expires after 15 minutes, works once and allows five
  tries. Requests for codes are limited per address and per client address,
  and their answer doesn't reveal whether an address has a grant.
- A session pairs a 15-minute access token with a refresh token that changes
  on every use. Replaying a used refresh token ends the session. Console
  sessions last 12 hours and agent sessions 30 days.
- A session belongs to an actor and acts with the grant's current
  permissions. It ends when it is signed out or disconnected, when the grant's
  email or token changes, or when the restore epoch changes. Sessions sit
  outside the fenced history, so signing in never advances the history head.
- The API is the agents' protected resource and authorization server. It
  publishes RFC 9728 and RFC 8414 metadata, registers clients dynamically,
  requires PKCE with S256, and accepts only `/mcp` as the resource. A
  redirect must use HTTPS, loopback HTTP or a private-use scheme. A person
  approves each authorization on the console's consent page. They can grant
  only scopes that the client requested and their own grant includes, so an
  agent's permissions are the intersection of the two. The scopes are the
  four permissions.
- Tokens issued to agents work only at `/mcp`, and only first-party sign-ins,
  never an agent's token, can approve agents or list and disconnect them.
  A reused authorization code ends the session it started.
- `ORCHEO_PUBLIC_URL` names the origin that browsers and agents use. Plain
  HTTP is accepted only for loopback.

| API operation | Responsibility |
| --- | --- |
| `POST /auth/email/start`, `POST /auth/email/verify` | Email a code to an address that has a grant; exchange the code for a session. |
| `POST /auth/refresh`, `POST /auth/logout` | Rotate a console session's tokens; end the session. |
| `GET /auth/agents`, `POST /auth/agents/{id}/disconnect` | List and end agent sessions: the caller's own, or any for administer access. |
| `GET /oauth/requests/{id}`, `POST /oauth/requests/{id}/decision` | Describe a pending authorization and approve it with chosen scopes, or deny it. |
| `/oauth/register`, `/oauth/authorize`, `/oauth/token`, `/oauth/revoke` | The OAuth 2.1 endpoints, in their RFC formats. |
| `POST /mcp` | The MCP server over stateless Streamable HTTP. |

### Administration

Administrative operations change what revisions may run, so each needs
administer access, records its actor and time, and has a matching API
operation.

| Operation | Command | Rules |
| --- | --- | --- |
| Change connections | `orcheo connections apply connections.toml --dry-run` | Create connections, change secret handles, retarget aliases, enable or disable connections and issue policy versions from a reviewed file that holds no secrets. The dry run lists each change and the recipe heads and revisions it would block, with an impact digest. Applying a change that blocks anything requires `--accept-impact` with that digest, and the service rejects it if the impact has changed since. |
| Approve a server build | `orcheo servers approve <profile> --build <digest>` | Requires passing package contract tests with the active runtime against the candidate build and, for a profile that verifies once per process, a recorded fixed-list finding for that build. Rerun affected revisions' stored fixtures and report any that would be blocked before activation. |
| Check a runtime | `orcheo runtime check` | Run from a candidate installation. Reruns stored fixtures and package contract tests with its runtime and the selected server builds, records passing evidence for that combination and lists the revisions that would be blocked. |
| Pause or resume execution | `orcheo workspace pause`, `orcheo workspace resume` | Pause closes dispatch under the send lock and remains set across restarts. The worker keeps running while paused, without claiming runs or recovering interrupted ones, and resumes claiming when execution resumes, so neither operation needs a restart. Unverified history still stops the worker. Resuming requires the database's history head to match the external state exactly, with no pending transaction. |
| Acknowledge a loss | `orcheo workspace acknowledge-loss --reason <text>` | Allowed only while paused with incomplete history, as [backup and restore](#backup-and-restore) describes. |

Cancelling a run with `orcheo runs cancel run_42` needs execute access, not
administer access. `orcheo runs list` and `orcheo recipes list` page through
`GET /runs` and list `GET /recipes` with read access.

Administrators can also review access and past administrative actions.
`GET /grants` (`orcheo grants list`) lists each actor's permissions, email
address and whether it has a token, never a token or its digest.
`GET /audit` (`orcheo audit list`) lists recorded administrative actions
newest first with their actor, time and details, filtered by action and paged
like `GET /runs`. Both read a marked snapshot while history is unverified.
The console shows both on its Workspace page.

`orcheo doctor` is a host preflight for manual installation and upgrades.
Run on the service host as the service account with the workspace's
environment file loaded, it checks what the API and worker need before they
start: Linux with systemd and cgroup v2, a bubblewrap sandbox that this user
can create, the configuration, PostgreSQL 17 or later with UTF8 encoding,
fsync and full page writes, the schema version, the workspace and its
history against the state volume, that volume's independence and
permissions, that the payload key matches the newest published lock and run
inputs, each server profile's command, artifacts, mounts and export
directories, each enabled connection's approved build and credential, the
API port and which recipe heads can run now. It reads only: it takes no
lock, writes no state, runs no migration and never repairs or pauses
history, so it is safe beside running services. It sends no credential to
whatever holds the port. Each check passes, warns, fails or is skipped; a
failure carries the diagnostic code the services would raise later and a
repair hint, and any failure exits with code `1`.

## Turning an MCP tool into a node

1. **Curate.** A maintainer starts a pinned, trusted server build with an
   explicit configuration. Discover its supported protocol, enumerate every
   page of `tools/list` and select tools. Record the server build used for
   curation, protocol, tool names, input and optional output schemas,
   result decoder, example, effect and restrictions. For a write tool,
   record which error replies guarantee that nothing was written. Record
   whether the tool list stays fixed for this build and its launch
   settings. Review metadata as untrusted input. An annotation alone
   cannot grant read-only status. Exclude unclassified tools.
2. **Publish a package.** Ship immutable manifests keyed by server and
   exact version. Hash the canonical manifest and keep a separate
   fingerprint of each upstream contract for drift checks. The curated
   descriptions and examples contain no customer data. A changed schema,
   decoder or bundled restriction needs a new package version. Adopting
   the change requires a new reviewed recipe revision. A new server build
   with unchanged contracts keeps the package version, as described in
   [upgrades and patches](#upgrades-and-patches).
3. **Connect.** An operator maps an alias to an approved server profile,
   restricted environment, credential handle and permitted nodes. Start a
   separate [stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio)
   process per connection per run, with fixed arguments,
   minimal filesystem access and no inherited application secrets. Never
   accept launch commands, endpoints or secret values from recipe fields.
   Confine each server with a sandbox that the worker starts as a child,
   such as bubblewrap or nsjail, so the server stays inside the worker's
   execution group. A container started through a daemon, as with
   `docker run`, runs outside that group, and cleanup could not confirm
   that it stopped. Orcheo's client does not advertise the MCP `roots`
   capability, so a server cannot replace its configured directories with
   client roots.
4. **Invoke.** Establish tool-list notification handling, then verify the
   selected tools once per server process under the connection's
   credentials. Follow every page of `tools/list`, and restart from the
   first page if pages repeat or disagree, because pagination has no
   cross-page consistency guarantee. Compare names and schema fingerprints
   to the revision. Reject drift and missing capabilities. Before every
   `tools/call`, check current access and argument policy, and check that
   the verification still holds: no tool-list change notification has
   arrived and no required subscription has ended. Synchronize this check
   with sending the request so an already processed invalidation cannot be
   ignored. Fail the step before sending the request if the check fails. A
   profile whose tool list can change without a notification also re-lists
   before every call, bypassing caches, and compares the affected tool
   again. Validate structured results against any declared output
   schema, then decode and validate the node output. Stop on protocol
   errors, `isError`, unsupported interaction requests or invalid content.
   For a read, any of these fails the step. For a write, any of them after
   dispatch leaves the outcome `unknown`, unless the package contract lists
   the reply as one that guarantees no effect. Close child processes on
   exit.

Use the [MCP tools contract](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)
and [versioning rules](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning).
Select a tested protocol profile for each build. A legacy profile uses its
[initialization handshake](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
and handles its `notifications/tools/list_changed` messages directly.
For the 2026-07-28 profile with the `tools.listChanged` capability,
open a [subscription](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/subscriptions)
using `subscriptions/listen` with the notification filter
`toolsListChanged: true`. Wait for `notifications/subscriptions/acknowledged`
with the matching subscription ID before verifying contracts, and check that
the filter the server agreed to honor includes tool-list changes. Correlate
subsequent notifications with that ID. A missing acknowledgment, omitted
filter or interrupted subscription invalidates verification and prevents
further tool dispatch. A new transport session for this profile must
establish its own subscription and perform fresh checks.

A profile without notification support verifies once per process only when
curation shows that its tool list is fixed for the pinned build and launch
settings, such as a GitHub server launched with a fixed toolset. Otherwise
it re-lists before every call. Protocol conformance alone never shows that a
list is fixed. The 2026-07-28 tools contract lets a server's list change
over time and vary with the authorization presented on each request. It
forbids only a list that varies per connection or changes as a side effect
of other requests on the connection. A fixed-list finding is therefore
evidence about one build and its launch settings, and a new build needs a
fresh finding before it serves the profile. The MVP implements only the
profiles that its pinned builds need.

Keep these differences inside the adapter. The fingerprint verifies the
declared contract at the last successful check. MCP discovery and invocation
are separate requests, so a change can still race with dispatch. A pinned
server build, restricted access and conservative write outcome handling
remain necessary.

### First package contracts

Enforce the bundled contract before invoking either a fixture or a live tool.
Live connections can further restrict access.

MVP acceptance used the verified upstream MCP binaries in the Linux sandbox,
authentic public GitHub release data through a route-scoped synthetic-credential
gateway, and a disposable export volume. The project owner accepted this
provider verification on 2026-12-18. See the
[release evidence](acceptance.md). Production GitHub connections use reviewed
repository-scoped read-only credentials.

| Node | Bundled contract | Live connection policy |
| --- | --- | --- |
| [GitHub](https://github.com/github/github-mcp-server) `get_latest_release` | Pass `owner` and `repo`. Project the [release result](https://pkg.go.dev/github.com/github/github-mcp-server/pkg/github#MinimalRelease) to required string `tag_name` and optional string `body`. | Read only. Restrict access to approved repositories. |
| [Filesystem](https://github.com/modelcontextprotocol/servers/blob/main/src/filesystem/README.md) `write_file` | Require a literal `path` directly under `/exports` and a nonblank `content` string. May overwrite a file. Return text confirmation. Only error replies that M0 shows leave the file unchanged count as having no effect. | Allow only approved extensions. Mount only the dedicated export volume as writable. Launch with fixed directories that client roots cannot replace. |

Treat the release notes as untrusted data. The example allows them to
populate file content only. Run the file server without network access or
GitHub credentials. Keep the export directory separate from source,
configuration and executable paths. Use a disposable volume for live tests.
The [MCP security guidance](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices)
informs server review and credential handling.

The Filesystem server's README describes overwrites as in place and not
atomic. A
process stopped mid-write can leave the file holding parts of its old and
new content, so an `unknown` write outcome includes a possibly damaged
destination. M0 records the pinned build's behavior, and the operator guide
covers checking and restoring the file. The exported file is also untrusted
input to the documentation build. An MDX-based build can run JavaScript
embedded in it, so build exports as plain Markdown or review them first.

## Publishing and running

### Persisted state

Every private table carries `workspace_id`. Use composite keys and foreign
keys that include it, including those between a run and its revision. An
explicit workspace context is required for every repository operation.
Public, immutable package manifests can be shared.
Use never-reused identifiers for revisions, runs, connections and policy
versions, including after an acknowledged loss. The example IDs in these
documents stand for actual identifiers returned by the service.

| Record | Data and invariants |
| --- | --- |
| Connection | Stable connection ID, server profile and approved build, grant, secret handle, policy version and enabled state. An active alias names one connection in the workspace. Credential rotation preserves the connection ID. Changing reviewed connection restrictions requires a new, never-reused policy version for that connection. Retargeting points the alias at another connection ID. Retain the old connection record for referenced revisions. |
| Recipe and revisions | Head pointer plus immutable source and source digest, compiled IR and plan digest, parent revision, compiler and backend versions, tool selector resolutions indexed by step path, retained package manifests and digests, each step's connection ID and policy version, safe connection summaries, stored fixtures with their inputs, author and time. Compatibility evidence records the tested runtime and server build combinations. |
| Run | ID, revision, write approval, actor, request key and the restore epoch in which it was accepted, payload digest, authorized write set, protected inputs and named results, runtime ID and server builds used, state and timestamps. |
| Step run | Run ID, step ID, node, order, dispatch state, timestamps, safe error code and diagnostic path. Unique per run and step in the MVP. |
| History head | Workspace ID, restore epoch, consecutive transaction number and unique transaction ID. Updated atomically with every workspace mutation and verified against the external state before use. |

Before enabling subgraphs and iteration, migrate step runs to a unique
`(workspace_id, run_id, invocation_path)` key, using the typed JSON array
paths defined above. Backfill MVP records with their single root step ID
as an array. Keep the graph-qualified step path separately for write
authorization and aggregate invocation counts. Extend fixture keys, call
traces, diagnostics and inspection to use distinct invocation paths. For
parallel fixture execution, assert exact invocation identities and required
precedence without assuming a total order among concurrent calls.

Advance the recipe head and insert a revision in one transaction using the
expected base, checking the reviewed pin set and plan digest in the same
transaction. Retain the source text separately from the compiled plan so
agents can fetch it without reformatting. Retain immutable package manifests
while referenced by any revision. Pin the bindings without copying
credentials. If a pinned policy version is no longer current or the
connection is disabled, reject new submissions, fail queued runs at claim
and explain what needs review.
Otherwise, re-running an older revision uses current credentials and access
grants with its pinned contracts and connection IDs.

Deduplicate submissions with a unique `(workspace_id, actor_id, request_key)`.
Hash the recipe ID, revision ID, canonical inputs, sorted write set and
normalized write approval (including explicit absence). Reject malformed
approvals before comparing digests.
When repeated writes are supported, include their graph-qualified paths and
approved limits in the canonical write set.
When history is verified and execution is unpaused, an identical request
returns the original run after an access check, even if its revision has
since been blocked. A different digest conflicts, including a change to the
approval alone. The key itself carries its original restore epoch, as
[backup and restore](#backup-and-restore) describes. This
prevents duplicate submissions but cannot guarantee exactly-once delivery of
a remote side effect.

### Upgrades and patches

A revision's plan digest covers what its review established: the plan,
contracts, connections and policies. The compiler, the runtime and server
builds are provenance. The runtime ID is a digest of everything in the
worker that executes a revision: the Orcheo build with its adapter,
validators, decoder engine and MCP client, its locked dependencies
including LangGraph, the Python version and the custom-node runtime
artifacts. The revision records the versions that compiled and tested it,
and each run records the runtime ID that executed it. Changing them is a
deployment decision verified against stored evidence, not a new review of
every revision.

- Execution uses the stored IR, so a compiler upgrade affects only new
  compilations. The adapter declares the IR versions it can execute and
  blocks any other. A new IR version changes the digest of later
  compilations without changing any pins. The client and service must
  compile with the same IR version, and publication reports a mismatch as
  a version conflict.
- On a runtime upgrade or server-build change, rerun both kinds of checks.
  Run package contract tests through the candidate runtime's live MCP
  adapter, including raw response decoding and error handling, against the
  selected builds in controlled test connections. Record evidence for each
  runtime, package version, profile and build, including the reviewed
  launch settings. A new build also needs a fresh fixed-list finding for
  a profile that verifies once per process. Only approve builds with
  passing contract tests for the packages they serve.
- Rerun the stored fixtures with their stored inputs for every affected
  revision with still-valid pins and a supported IR, including disabled
  connections and revisions missing compatibility evidence.
  Test against the stored plan and pins and record passing fixture evidence
  for the revision, runtime ID and exact mapping of its pinned connections
  to selected server profile and build digests. A runtime change
  affects all such revisions. A server-build change affects revisions
  using that profile. Postpone activation, or accept that revisions whose
  fixtures fail stay blocked until their checks pass or they are
  republished. Activate the tested runtime and builds while execution is
  paused and the old worker group has stopped.
- Submission and claiming both require passing fixture and contract
  evidence for the active runtime and builds. Publication remains an
  offline fixture check in the service and records the revision's first
  fixture evidence for the tested combination. It can reuse passing
  package contract evidence already recorded for that combination. A
  revision without the required evidence, such as one the upgrade check
  skipped, stays blocked until the missing checks pass. Its runs queued
  before the change fail at claim without a call. Re-enabling a connection
  therefore cannot expose an untested combination. Recheck the evidence
  at activation and before dispatch. Runtime fingerprint checks still
  block any contract drift.
- A compatible new server build can serve the existing package version
  without changing its pins or policy version.
- Before resuming after an upgrade, `orcheo doctor` reports a connection
  whose installed server artifacts differ from its approved build as
  `SERVER_BUILD_MISMATCH`, and lists the recipe heads still missing
  evidence for the installed runtime and builds.
- A connection policy change blocks revisions pinned to the previous policy
  version. Its dry run lists the recipe heads and revisions it would block,
  and applying it requires that list's impact digest, as
  [administration](#administration) describes. To restore a blocked
  revision, resolve its source with `--refresh-policies`, review the new
  digest and publish it. Rolling back to an earlier revision after such a
  change means republishing its source on the current head the same way.

### Worker and failure semantics

In the MVP, run the workspace worker on one designated host under a local
process supervisor. Use a host-local exclusive lock to serialize supervisor
ownership of the workspace. Launch the worker and its tool processes in an
OS-managed execution group that contains all descendants and can be inspected
after a supervisor restart, such as a cgroup v2 hierarchy. A systemd unit per
workspace provides both: it runs at most one instance, keeps every
descendant in the unit's cgroup and reports when the cgroup is empty. Only
the lock-holding supervisor can launch workers for the workspace. It must
confirm that the group is empty before launching a replacement, including
after taking over from a failed supervisor. To stop a group, kill the worker
first so that its tool processes see their input close, then wait a bounded
grace period before killing the rest, so a local write in progress can
finish. If process termination cannot be confirmed, pause execution and
require operator recovery. Moving execution to a different host requires
confirmed shutdown of the old worker group and disabling its supervisor for
that workspace. Automatic cross-host failover is outside the MVP.

The worker also holds a workspace-specific
[PostgreSQL advisory lock](https://www.postgresql.org/docs/current/explicit-locking.html#ADVISORY-LOCKS)
on a dedicated physical session. Use that session for claims, dispatch and
outcome transactions, with automatic reconnection disabled. On detecting
session loss, stop dispatch and have the supervisor terminate and reap the
whole worker group. The advisory lock may be released while the old worker
is still alive, so acquiring it alone cannot authorize recovery or new
dispatch. The supervisor must first confirm cleanup. A replacement then
acquires the lock, recovers interrupted runs and begins taking queued work.

1. With verified history and execution unpaused, claim the oldest queued
   run in a short transaction. If the actor's grant, a pinned binding, the
   IR version or compatibility evidence for the active runtime and server
   builds no longer allows it, mark it `failed` with a
   diagnostic that names the blocker and claim the next. Otherwise mark it
   `running`. Never hold a transaction open across a tool call.
2. Verify the inputs and live tool contracts. Invoke the compiled graph
   once. As LangGraph schedules each step, its adapter resolves arguments
   and checks the affected tool contract. Acquire the workspace's external
   state lock (see [backup and restore](#backup-and-restore)) before the
   dispatch transaction and hold it through the transport send-or-withhold
   decision. In the transaction, lock the run's row, check that execution is
   unpaused and that the run's dispatch gate, grant, binding, compatibility
   evidence and write allowance still permit the call, then commit a
   `dispatching` record using the advisory-lock session and finalize the
   external history head. Abort the send on a failed or uncertain commit
   or external state update.

   Before beginning the send, synchronize the final tool-verification
   and in-memory dispatch gate checks with the transport's notification
   handling and send boundary. Keep the workspace
   lock until the request has been handed to the transport without any
   deferred send, or until sending has been definitively withheld or
   the transport has been closed with no pending sends. Bound this
   handoff by a deadline. An interrupted or partial send with uncertain
   effects is a dispatched call. Release the lock before awaiting the
   reply.

   Cancellation, access revocation, connection disabling and workspace
   pause acquire the same lock before recording their changes. A
   cancellation arriving during a send waits for the send-or-withhold
   decision before it can commit and be acknowledged. Later sends see
   the closed gate. If the lock cannot be obtained within the operation's
   deadline, return a failure without acknowledging the change. Closing
   the in-memory gate after a child fails prevents subsequent sends,
   including those waiting for the workspace lock. A send already begun
   is allowed to settle.
   A known pre-send invalidation can be recorded as a failure without a
   write. If interrupted before that outcome commits, recovery treats
   the unresolved dispatch conservatively.
   A paused worker could still send a request after its database session was
   lost but before it detects the loss. The execution slot prevents any
   replacement from starting while that worker or its tool processes remain.
3. Keep intermediate graph state in memory. Commit each step outcome before
   returning its state update to LangGraph. On success, store the selected
   outputs and mark the run `succeeded` in one transaction. If output
   evaluation fails, mark the run `failed` with an output diagnostic and
   preserve all completed step records, including successful writes.
4. On failure, stop the run and mark unstarted steps `skipped`. There is no
   automatic replay or rollback. The operator can inspect the external
   destination before deliberately submitting a new run with a new key.

| Observation | Run outcome | Recovery |
| --- | --- | --- |
| Validation or access fails before dispatch, including at claim | `failed` | Repair the input, grant, binding or recipe, then submit a new run. |
| A read fails, times out or returns invalid data | `failed` | Inspect the failing step. No subsequent write occurs. |
| A write returns an error that its package contract lists as having no effect | `failed` | Repair the cause. Nothing was written. |
| A custom node traps, exceeds a budget or returns invalid data | `failed` | Destroy the guest and block dependent steps. Preserve prior write records. |
| A write was dispatched and its effect cannot be established, including a lost or invalid reply, or an error reply that its package contract does not list as having no effect | `unknown` | Check the external system before deciding whether to repeat it. For a local file, also check that the destination is intact. |
| An operator cancels the run | `cancelled`, or `unknown` if a dispatched write stays unresolved | Calls already sent settle and record their outcomes. Unstarted steps are skipped. |
| Worker restarts with current durable history | Queued work remains queued. An interrupted run with an unresolved write becomes `unknown`, including a committed dispatch record whose request may never have been sent. Other interrupted runs become `failed`. | Recover only after confirming the old worker group's termination. Preserve completed steps, including successful writes. Never silently restart from the beginning. |
| Database restored from backup | The snapshot may omit dispatch records, cancellations and entire runs accepted after the backup. Execution stays paused until the restored history matches the external history head or an operator acknowledges the loss. | Use the restore procedure below before allowing claims or new submissions. |

A run is `queued`, `running`, `succeeded`, `failed`, `unknown` or
`cancelled`. `unknown` takes precedence whenever a dispatched write is
unresolved. A step is `dispatching`, `succeeded`, `failed`, `unknown` or
`skipped`.

LangGraph cancels the other tasks of a superstep when one task raises. A
probe with LangGraph 1.2.15 showed a failing task cancelling two sibling
writes while they awaited their replies. A run deadline or worker shutdown
that cancels tasks has the same effect. The adapter therefore runs each
dispatch, its reply and the commit of its outcome in an Orcheo-owned task
that LangGraph cancellation cannot interrupt, bounded by the call deadline.
Cancelling a node stops it waiting, not the dispatch. When the graph stops,
the worker closes the run's dispatch gate and waits for every dispatch to
settle or reach its deadline before recording the run outcome.

The MVP disables automatic replay and node retries. A [LangGraph retry](https://docs.langchain.com/oss/python/langgraph/fault-tolerance)
can re-enter a node that already sent a write. If durable [graph checkpoints](https://docs.langchain.com/oss/python/langgraph/persistence)
are added later, scope each thread to its workspace and run, protect stored
state, load the pinned revision and reconcile the dispatch record before
any resumption. A missing checkpoint cannot establish whether a write happened.
Terminating a local process prevents future dispatch by that process. An
already accepted remote request may still complete, so its outcome remains
uncertain until reconciled with the external system.

Bound step count, payload sizes, subprocess lifetime and call duration in
deployment configuration. Reject excess work with an actionable diagnostic.
Record run and step IDs, durations, outcome codes and counts. Keep raw
provider errors, stderr, headers, arguments and results out of logs. Protect
stored inputs and outputs with encryption at rest and a configured retention
period. Expiring payloads leaves a minimal run record for inspection,
including the request key and payload digest required for deduplication.

### Backup and restore

The normal worker restart rules assume PostgreSQL contains the latest
durable execution history. A restored snapshot can show a run as queued
even if, after the snapshot was taken, its write was dispatched or an
operator cancelled it. It may also omit accepted request keys, allowing
client retries to create duplicate runs.

Keep a small execution state outside the database, where neither a database
restore nor a host snapshot can roll it back. It contains the restore pause,
the committed history head and, while a transaction is in progress, a
pending history head. A head is the workspace ID, restore epoch, consecutive
transaction number and randomly generated, never-reused transaction ID.
Store the same head in a single database row. Every transaction that changes
workspace state advances that row, including claims, dispatch reservations,
cancellations, step outcomes, publication, compatibility evidence and access
changes. A counter alone cannot identify history: two backups may contain
different changes at the same transaction number.

For the private installation, put the state in a file on a dedicated local
volume excluded from database backups and host snapshots. Use a separate,
stable lock file on that volume to serialize the API and worker's access
across processes, and serialize callers within each process as well.
Always acquire the lock before opening a workspace transaction. Keep
transactions short, performing lengthy fixture or contract checks
before the final transaction and revalidating their evidence inside it.
Replace the state file atomically by writing and flushing a
new copy, renaming it over the old one and flushing the directory. All
workspace mutations use this protocol under the lock:

1. Verify that there is no unresolved reservation and that the database
   head in the transaction matches the external committed head exactly.
   If verification fails, pause without committing a change.
2. Perform the mutation and update the database head to the next transaction
   number with a fresh transaction ID in the same transaction. Before
   attempting the database commit, durably reserve that exact new head
   as pending in the external file, retaining the preceding committed head.
3. Commit PostgreSQL durably. On confirmed success, finalize the external
   head to the reserved value and clear the reservation. Only then may the
   API confirm the mutation or the worker send a tool request. A known
   rollback before attempting commit can clear the reservation after
   verifying the preceding head. Otherwise retain it on an uncertain
   commit, rollback or external update.

If a process stops with a reservation pending, another process can finalize
it after acquiring the lock and verifying that a fresh database snapshot
contains the exact reserved head, including the transaction ID. If the
database shows the preceding head or any other value, keep execution
paused. The missing transaction might have committed and then been lost in
a restore. Do not reuse its number to extend that history. Recover the
reserved head from retained WAL or acknowledge the loss. This also handles a
database commit whose result never reached the caller.

The API and supervisor perform the same verification at startup and on
every new database session, including reconnection. Verify the head again
under the lock before each workspace mutation, each dispatch and each
authoritative read response, using the snapshot from which the response is
built. Every committed change has an external reservation, so a response
does not have to advance a separate mark. If the file is absent, the heads
differ or an unresolved reservation remains, execution and submissions
stay paused. Persist that pause whenever the external state is writable.
An unannounced restore cannot advance a different history
past a pending or committed head, even while the API continues running.
Inspection remains available to authorized operators while paused, with
an explicit recovery status marking unverified database records as a
restored snapshot. Initialize the external state only for an explicitly
created, empty workspace or through the loss-acknowledgment procedure.

If the external state cannot be read or durably updated, do not attempt an
unreserved commit or send a request. If the database commit already
succeeded but finalizing its reservation failed, return an operational
failure and revalidate the external state on recovery, including its
durability if replacement was interrupted. Once the state is reachable
again, work can continue if the head is verified, no reservation remains
and the workspace was not paused. A worker that withheld a write can then
record it as not sent and fail the run. If it stops before recording that
outcome, recovery treats the unresolved dispatch conservatively.

A snapshot that includes the external volume could roll both copies of
the head back together, which no comparison can detect. Exclusion of
that volume is an installation invariant tested in M4. For hosted
operation, a separate durable service can provide equivalent reservations
and compare-and-set updates, with workspace-scoped serialization and
fencing of dispatches.

Use an operator-controlled restore procedure. Before replacing the
database, set the pause with `orcheo workspace pause`, which uses the
same lock as dispatch and waits for any ongoing send-or-withhold decision.
Terminate and reap the old worker and tool group, and quiesce in-flight
API mutations and their database sessions. Restore the base backup and
replay retained PostgreSQL WAL to recover the exact committed or pending
head. Retain the referenced revisions and bindings needed to interpret
those records. History is verified only when its head matches the external
committed head exactly, or a matching pending reservation has been
finalized. It then contains every committed change required by the normal
restart rules, including cancellations and dispatch records, and retries
still refer to their original runs. Once the history is verified or its
loss is acknowledged, reconcile connection policies and access grants with
the operator's current configuration, then resume with
`orcheo workspace resume`.

If the restored history cannot be verified, keep execution and new
submissions paused until an operator records an audited loss
acknowledgment with `orcheo workspace acknowledge-loss --reason <text>`.
This is the only database mutation permitted against incomplete history. First
confirm termination of the old worker and tool group and quiesce all
other mutating sessions, including any with an uncertain commit. Under
the external state lock, reserve a new head with a fresh restore epoch and
transaction ID before committing the acknowledgment. This special
reservation replaces any unresolved reservation from the previous history
(or establishes the external state if it was lost). In the same database
transaction, record the acknowledgment, mark every queued, running or
unresolved run in the restored data `unknown` with a history-loss
diagnostic and record the new head. Preserve completed step records and
mark unresolved dispatched writes unknown. Finalize the reserved head
after commit and leave the pause set. If interrupted, a matching pending
head can be finalized as usual. Otherwise remain paused and require an
explicit recovery or renewed loss acknowledgment after confirming all
old mutating sessions have ended. A backup from an earlier epoch or
another transaction history then fails the head check, even at the same
transaction number.

A request key has the form `<restore-epoch>:<random-id>`. Both components
are random identifiers. `orcheo runs new-key --json` fetches the verified
current epoch from the service and returns a key with a fresh random ID.
The caller must save the full key with the intended submission before
sending it. The CLI and API require a complete key on every submission,
reject bare labels and never replace the epoch inside a key. After recovery,
look up the entire key first, within the actor and workspace scope. If it
matches an existing run, compare the full payload digest and recheck
access. If it matches no run and encodes an earlier epoch, reject it with a
recovery diagnostic, regardless of the client that sent it. A retry from
a fresh CLI installation therefore works the same as a retry from the
original installation. A caller that loses its key must reconcile the
original operation before deliberately creating a new one. Never mint a
replacement key automatically when a request fails or is lost.

## From one workspace to shared SaaS

The MVP obtains workspace identity from deployment configuration. Neither
the recipe nor a request body can choose a tenant. Test the same repositories
and service methods with two workspace contexts before shipping the MVP.

For hosted operation keep the recipe and node contracts unchanged. Introduce
the following controls before accepting a second independent customer.

| Boundary | Hosted design |
| --- | --- |
| Identity | Authenticate humans and service accounts. Resolve the requested workspace against membership. Apply viewer, publisher, executor and administrator grants. Recheck on dequeue and before dispatch. |
| Database | Add [PostgreSQL row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html) with transaction-local workspace context, default deny and a non-owner application role without bypass privileges. Verify context reset on pooled connections. |
| Scheduling | Split API and workers. A dispatcher sees only job routing metadata, leases work under per-workspace quotas and hands out scoped run IDs. Use fencing tokens for state updates. Before enabling replacement dispatch, confirm old execution groups have terminated or use a dispatch mechanism that rejects stale ownership at the tool boundary. Pause dispatch for the affected workspace if neither guarantee is available. Expired leases follow the same uncertain-write rules. |
| Execution | Use isolated runtimes, scoped secret access, restricted egress and tenant-specific volumes. Never share a local server process or a writable mount across tenants. Disable packages lacking a safe hosted profile. |
| Operations | Partition caches, logs, artifacts and usage records by workspace. Audit access and policy changes. Enforce retention and support isolated export, deletion and recovery. Scope the restore pause, history head, pending reservation and loss acknowledgment to each affected workspace. |

The same connection alias can exist in many workspaces. Moving a recipe
requires the receiving workspace to bind its own connections and publish
its own revision. No run history, provider credentials or permissions travel
with the file.
