# Orcheo technical design

**Status** Proposed · [Product requirements](requirements.md) · [Delivery plan](plan.md)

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

For `input.json` use `{"owner":"acme","repo":"widget"}`. The following
`success.json` fixture supplies normalized node results and asserts the exact
arguments each node would receive. All names and values are illustrative.

```json
{
  "steps": {
    "fetch": {
      "expectArgs": { "owner": "acme", "repo": "widget" },
      "returns": { "tag_name": "v2.1.0", "body": "Improved search." }
    },
    "save": {
      "expectArgs": { "path": "/exports/latest.md", "content": "Improved search." },
      "returns": "File written"
    }
  },
  "expectOutputs": { "tag": "v2.1.0" }
}
```

The preview shows `fetch → save`, both connection aliases, the destination,
the potential overwrite and the unresolved source of `content`. The fixture
test resolves that value. If `body` is missing, binding fails at
`/steps/save/args/content`. If it contains only whitespace, the bundled
write node rejects it. Both cases leave the file untouched.

## What changes from LangGraph

| Author writes | Orcheo compiles | LangGraph runs |
| --- | --- | --- |
| `StateGraph(inputs={...})` | Generate a state schema from inputs and registered node results. | A [native StateGraph](https://reference.langchain.com/python/langgraph/graph/state/StateGraph) with separate keys for inputs and node outputs. |
| `graph.add_node("fetch", read_release(...))` | Resolve the tool contract and create a callable that binds and validates arguments. | A node that returns a partial state update such as `{"fetch": result}`. |
| `graph.add_edge(START, "fetch")` | Check endpoints and preserve the declared edge. | The same edge, including the native start and end sentinels. |
| `graph.add_conditional_edges(source, predicate, routes)` | Turn a restricted state comparison into a trusted routing function. Check both destinations. | A [conditional edge](https://reference.langchain.com/python/langgraph/graph/state/StateGraph/add_conditional_edges) with a callable and path map. |
| `workflow = graph.compile(name=..., output=...)` | Mark the root and record its output projection. | A compiled graph. Orcheo returns only the named projection to the caller. |

The only operations specific to an integration are catalog entries.
`tool("server.tool")` splits at the first dot. The first segment is a
registered server alias and the remainder is its exact tool name.
Publishing pins the server, tool contract, connection and package version.
Multiple nodes can use one definition with different argument bindings.

### State and routing rules

- The first argument to `add_node` is the stable ID within its graph.
  Input and node names must be distinct. Renaming a Python tool variable
  leaves node IDs and routing intact. Exactly one `compile` declaration
  assigns the named root to `workflow`. Other compiled graphs are local
  subgraphs that can be referenced by later declarations in the same file.
- `state` is a symbolic reference local to the graph receiving the declaration.
  `state.pulls.items` means the JSON field named `items`. A literal subscript
  can select a non-identifier key or array index. There is no method dispatch.
  Plain input types are required. `Input` adds constraints.
- A node may read only inputs and results guaranteed available on every
  route to it. A router may additionally read the node that just completed.
  Start with predicates comparing a state path to a literal using `==` or
  `!=` and an explicit destination for each Boolean outcome.
  A multi-source join guarantees all named predecessors. An exclusive branch
  guarantees only values common to the possible paths after they rejoin.
  Reject a join waiting on mutually exclusive predecessors.
- The MVP supports one acyclic path from `START` to `END`. Reject duplicate
  IDs, unknown endpoints, disconnected nodes, unsupported graph shapes and
  output references unavailable at termination. Complete registration of
  all nodes before checking edges and references.

### Branches, joins and iteration

The [PR triage recipe](examples/pr_triage.py) illustrates the next stage.
Its provider contracts are illustrative. This is the entire routing block
for a single PR.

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
barrier. Each adapter updates just its own state key. The subgraph returns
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

Enforce `each(concurrency=...)` at the child invocation boundary. A separate
workspace limit controls tool calls. LangGraph's inherited concurrency setting
can also constrain parallel steps inside the child. Track each invocation by
run, graph path, item ordinal and node ID. Preview a conditional write inside
a loop as a potential write per item.

### Python sandbox for custom nodes

Run each `@node` in a fresh [`micropython-wasm` WASI instance](https://github.com/simonw/micropython-wasm#api)
using `micropython_wasm.run()`. LangGraph, recipe compilation and MCP
clients stay on the host. Functions target the [MicroPython language subset](https://docs.micropython.org/en/latest/genrst/index.html).
Keep the single-file authoring syntax in [pr_triage.py](examples/pr_triage.py).

1. Extract the function definition without its decorator using the AST.
   Record its typed signature, source hash, runtime versions and WASI
   artifact digest in the revision. Validation and preview never run the
   function. Ordinary fixture tests substitute its recorded result.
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

The [compatibility check](checks/micropython_nodes.py) uses a 16 MiB guest
memory limit, 20 million units of Wasmtime fuel and a one-second timeout.
These are test settings. For live runs, enforce worker CPU, memory and
deadline limits externally and bound stdout and stderr **during capture**.
The [package security notes](https://github.com/simonw/micropython-wasm#security-notes)
explain the host limits. The package's `host_result_bytes` controls callback
responses, so it cannot enforce the guest output budget.

### Compilation and execution

1. **Parse.** Read the Python AST. Accept the Orcheo import, documented
   declarations, literal bindings and supported builder calls. Never import
   the recipe, evaluate module expressions or execute recipe code to build
   a graph. Reject arbitrary calls. Treat future `@node` bodies as opaque.
2. **Resolve.** Look up literal tool names in a local catalog snapshot.
   An omitted version selects the single recommended version. An omitted
   connection defaults to the server alias. Check argument names, types,
   routing and state availability. Flag optional paths for runtime checks.
3. **Record.** Emit a versioned JSON intermediate representation (IR)
   containing the resolved nodes, arguments, state paths, edges and output
   projections. Store the original source, source map, compiler version
   and tested backend version with the revision. The IR also powers offline
   preview without starting a graph or contacting an MCP server.
4. **Execute.** A trusted adapter constructs a native graph from the IR and
   calls LangGraph's `compile` and `ainvoke`. Both fixture and live runs use
   this adapter with different node executors. Validate actual inputs,
   resolved arguments and results. Missing values differ from null.

LangGraph owns graph scheduling, branch selection and joins. Orcheo owns
workflow revisions, the run queue, tenant context, permissions, connection
resolution, tool calls and the durable record of external writes. Avoid
implementing a second scheduler for individual steps.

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

Run `uv run --script project/checks/micropython_nodes.py` from the repository
root to repeat the custom-node checks on the trusted example. They cover
classification, rendering, fresh instances and fuel exhaustion. Full grammar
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
orcheo test release.py --input input.json --fixture success.json --json
```

Schema returns the generated input contract. Search returns a bounded page
of IDs, summaries and effects. Show returns one contract, a copyable step
example and policy requirements. Preview emits an
ordered call list and marks unresolved bindings. It cannot certify current
access. Tests inject a fixture adapter with no live fallback and fail on
missing, unexpected or mismatched calls. Provider contract tests separately
exercise raw MCP replies.

Every `--json` response is one versioned object on stdout. Progress belongs
on stderr. Exit codes are `0` for success, `2` for invalid input or a failed
assertion, `3` for access or version conflicts and `1` for operational failure.
An example response after an agent types `contents` is shown below.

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

The second group uses the private service. Assume publication returned
`r1` and submission returned `run_42`. Clients use the actual IDs returned.

```sh
orcheo connections list --json
orcheo publish release.py --base new --json
orcheo recipes history release-notes --json
orcheo recipes get release-notes@r1 --out review.py --json
orcheo run release-notes@r1 --input input.json --allow-write save --key build-42 --json
orcheo runs get run_42 --json
```

With `--out`, an agent gets the original recipe in `review.py` and a
separate JSON response on stdout with its revision and digest. A filename
change requires just this edit.

```diff
-graph.add_node("save", write_file(path="/exports/latest.md", content=state.fetch.body))
+graph.add_node("save", write_file(path="/exports/release.md", content=state.fetch.body))
```

Update the fixture's expected path, repeat the offline checks on
`review.py` and run `orcheo publish review.py --base r1 --json`.
A stale base returns the current revision ID for a refetch and merge. Run
submission returns a run ID immediately. Inspect the returned state to
determine the final outcome.

## Components and trust boundaries

Use a shared Python AST compiler for local and service-side validation.
The typed JSON plan is the interface to the runtime. Start with one private
service process containing the API and a sequential worker. PostgreSQL holds
the durable queue and run history. This keeps local checks database-free and
avoids a second queue service. The tradeoff is that a live installation
requires PostgreSQL and a trusted host for the selected MCP servers.

```mermaid
flowchart LR
    A[Agent or maintainer] --> B[CLI]
    B --> C[Local compiler and catalog]
    C --> D[Preview or fixture test]
    B -->|Authenticated requests| E[Private API]
    E --> F[(PostgreSQL)]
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
read, publish or execute access independently. Keep credentials outside
recipes and command arguments. An editing agent can work offline or receive
read and publish access alone. The server checks authorization on every
operation. The write flag records intent and grants no permissions.

| API operation | Responsibility |
| --- | --- |
| `GET /connections` | List accessible aliases, package IDs and capabilities. Omit credential references and launch settings. |
| `POST /recipes/{id}/revisions` | Check base revision, recompile source, compare client and server package digests and bind allowed connections. Return revision ID and write set. |
| `GET /recipes/{id}/revisions` | List revision IDs, parents, timestamps and authors, newest first. |
| `GET /recipes/{id}/revisions/{revision}` | Return source, binding summary and contract digests for review. |
| `POST /runs` | Authorize revision, inputs and exact set of write step IDs. Deduplicate and durably enqueue. |
| `GET /runs/{id}` | Return state, step history, safe diagnostics and authorized named outputs. |

## Turning an MCP tool into a node

1. **Curate.** A maintainer starts a pinned, trusted server build with an
   explicit configuration. Discover its supported protocol, enumerate every
   page of `tools/list` and select tools. Record the server build, protocol,
   tool names, input and optional output schemas, result decoder, example,
   effect and restrictions. Review metadata as untrusted input. An annotation
   alone cannot grant read-only status. Exclude unclassified tools.
2. **Publish a package.** Ship immutable manifests keyed by server and
   exact version. Hash the canonical manifest and keep a separate
   fingerprint of each upstream contract for drift checks. The curated
   descriptions and examples contain no customer data. A changed schema,
   decoder or bundled restriction needs a new package version. Adopting
   the change requires a new reviewed recipe revision.
3. **Connect.** An operator maps an alias to an approved server profile,
   restricted environment, credential handle and permitted nodes. Start a
   separate [stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio)
   process per connection per run, with fixed arguments,
   minimal filesystem access and no inherited application secrets. Never
   accept launch commands, endpoints or secret values from recipe fields.
4. **Invoke.** Before the first tool call, verify all selected tools under
   their actual connection credentials. Compare their names and schema
   fingerprints to the revision. Reject drift and missing capabilities.
   Recheck access and argument policy before each `tools/call`. Validate
   structured results against any declared output schema, then decode and
   validate the node output. Stop on protocol errors, `isError`, unsupported
   interaction requests or invalid content. Close child processes on exit.

Use the [MCP tools contract](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)
and [versioning rules](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning).
Select a tested protocol profile for each build. A legacy profile uses its
[initialization handshake](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle).
Keep these differences inside the adapter. A fingerprint protects the
declared contract. It cannot freeze upstream behavior or live data.

### First package contracts

Enforce the bundled contract before invoking either a fixture or a live tool.
Live connections can further restrict access.

| Node | Bundled contract | Live connection policy |
| --- | --- | --- |
| [GitHub](https://github.com/github/github-mcp-server) `get_latest_release` | Pass `owner` and `repo`. Project the [release result](https://pkg.go.dev/github.com/github/github-mcp-server/pkg/github#MinimalRelease) to required string `tag_name` and optional string `body`. | Read only. Restrict access to approved repositories. |
| [Filesystem](https://github.com/modelcontextprotocol/servers/blob/main/src/filesystem/README.md) `write_file` | Require a literal `path` directly under `/exports` and a nonblank `content` string. May overwrite a file. Return text confirmation. | Allow only approved extensions. Mount only the dedicated export volume as writable. |

Treat the release notes as untrusted data. The example allows them to
populate file content only. Run the file server without network access or
GitHub credentials. Keep the export directory separate from source,
configuration and executable paths. Use a disposable volume for live tests.
The [MCP security guidance](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices)
informs server review and credential handling.

## Publishing and running

### Persisted state

Every private table carries `workspace_id`. Use composite keys and foreign
keys that include it, including those between a run and its revision. An
explicit workspace context is required for every repository operation.
Public, immutable package manifests can be shared.

| Record | Data and invariants |
| --- | --- |
| Connection | Stable ID, unique alias, server profile, grant, secret handle, policy version and enabled state. Rotation preserves identity. Retargeting creates a new binding. |
| Recipe and revisions | Head pointer plus immutable source, compiled IR, parent revision, compiler and backend versions, package digests, step-to-connection IDs, policy versions, author and time. |
| Run | ID, revision, actor, request key and payload digest, authorized writes, protected inputs and named results, state and timestamps. |
| Step run | Run ID, step ID, node, order, dispatch state, timestamps, safe error code and diagnostic path. Unique per run and step. |

Advance the recipe head and insert a revision in one transaction using the
expected base. Retain the source text separately from the compiled plan so
agents can fetch it without reformatting. Pin the bindings without copying
credentials. If the connection policy changes or a required build is
unavailable, block execution and explain what needs review. Re-running an
older revision uses current credentials and access policy with the pinned
contracts.

Deduplicate submissions with a unique `(workspace_id, actor_id, request_key)`.
Hash the recipe ID, revision ID, canonical inputs and sorted write set.
An identical request returns the original run after an access check.
A different digest conflicts. This prevents duplicate submissions but
cannot guarantee exactly-once delivery of a remote side effect.

### Worker and failure semantics

In the MVP, one worker holds a workspace-specific
[PostgreSQL advisory lock](https://www.postgresql.org/docs/current/explicit-locking.html#ADVISORY-LOCKS)
on a dedicated session. Only the lock holder recovers interrupted runs and
claims queued work. Losing that session stops dispatch and closes the
worker's tool processes. A replacement recovers interrupted runs before
taking new work.

1. Claim a queued row in a short transaction. Mark it `running`. Never hold
   a transaction open across a tool call.
2. Verify the actor's current grant, revision, bindings, inputs and live tool
   contracts. Invoke the compiled graph once. As LangGraph schedules each
   step, its adapter resolves arguments, checks policy and commits a
   `dispatching` record before sending a request.
3. Keep intermediate graph state in memory. Commit each step outcome before
   returning its state update to LangGraph. On success, store the selected
   outputs and mark the run `succeeded` in one transaction. If output
   evaluation fails, preserve all completed step records.
4. On failure, stop the run and mark unstarted steps `skipped`. There is no
   automatic replay or rollback. The operator can inspect the external
   destination before deliberately submitting a new run with a new key.

| Observation | Run outcome | Recovery |
| --- | --- | --- |
| Validation or access fails before dispatch | `failed` | Repair the input, grant or recipe. |
| A read fails, times out or returns invalid data | `failed` | Inspect the failing step. No subsequent write occurs. |
| A custom node traps, exceeds a budget or returns invalid data | `failed` | Destroy the guest and block dependent steps. Preserve prior write records. |
| A write was dispatched and its effect cannot be established, including a lost or invalid reply | `unknown` | Check the external system before deciding whether to repeat it. |
| Worker restarts | Queued work remains queued. An interrupted run with an unresolved write becomes `unknown`. Other interrupted runs become `failed`. | Preserve completed steps, including successful writes. Never silently restart from the beginning. |

The MVP disables automatic replay and node retries. A [LangGraph retry](https://docs.langchain.com/oss/python/langgraph/fault-tolerance)
can re-enter a node that already sent a write. If durable [graph checkpoints](https://docs.langchain.com/oss/python/langgraph/persistence)
are added later, scope each thread to its workspace and run, protect stored
state, load the pinned revision and reconcile the dispatch record before
any resumption. A missing checkpoint cannot establish whether a write happened.

Bound step count, payload sizes, subprocess lifetime and call duration in
deployment configuration. Reject excess work with an actionable diagnostic.
Record run and step IDs, durations, outcome codes and counts. Keep raw
provider errors, stderr, headers, arguments and results out of logs. Protect
stored inputs and outputs with encryption at rest and a configured retention
period. Expiring payloads leaves a minimal run record for inspection.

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
| Scheduling | Split API and workers. A dispatcher sees only job routing metadata, leases work under per-workspace quotas and hands out scoped run IDs. Fence stale workers from updating state. Expired leases follow the same uncertain-write rules. |
| Execution | Use isolated runtimes, scoped secret access, restricted egress and tenant-specific volumes. Never share a local server process or a writable mount across tenants. Disable packages lacking a safe hosted profile. |
| Operations | Partition caches, logs, artifacts and usage records by workspace. Audit access and policy changes. Enforce retention and support isolated export, deletion and recovery. |

The same connection alias can exist in many workspaces. Moving a recipe
requires the receiving workspace to bind its own connections and publish
its own revision. No run history, provider credentials or permissions travel
with the file.
