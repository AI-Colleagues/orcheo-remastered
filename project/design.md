# Orcheo technical design

### Local development processes

`scripts/dev.py` supervises the existing API, worker and Beat commands in
separate process groups. It polls package file metadata and waits for edits
to settle before restarting services. Console changes restart only the API.
Other package changes restart every selected service. The launcher gives
processes time to exit and cleans up remaining processes in their groups.

On first use, the launcher accepts a complete PostgreSQL session URL at a
hidden prompt or through `ORCHEO_DSN`. A password supplied at the prompt is
saved separately as `PGPASSWORD`. Supabase URLs use verified TLS and the
bundled Supabase CA unless the URL specifies TLS options. The launcher
can choose a state directory and generate private local keys and a token.
It checks for existing workspaces before generating keys and asks
before initializing a workspace. Existing configurations can launch without
prompts. Unattended launches require a complete, initialized configuration.

The development and production installation wizards offer optional SMTP
configuration for email sign-in. They collect the host, TLS mode, port,
sender and optional credentials, with password entry hidden. Interactive
development launches offer setup when SMTP is unconfigured or credentials are
missing. Anonymous relays can continue without authentication. Settings are saved to the same protected
environment file used by the services. New
workspaces configured for SMTP also collect the initial administrator's email
and bind it to the bootstrap grant. When enabling SMTP for an existing
development workspace, the launcher updates the configured operator's grant
with the supplied email before saving the SMTP settings.

The API's explicit `serve --dev-reload` option adds a console script and
version asset. The script polls the version and reloads the page when a new
API instance starts. Normal service startup does not add these assets.
Development documents and reload assets use `no-store`. The script URL carries
the API version, and a document URL marker prevents repeated reloads for the
same version if a stale page is served by an intermediary cache.

The launcher selects the local development runtime for the API and worker.
This mode uses the workspace execution lock and normal build and tool
checks, while running local stdio commands on the host without cgroups or
filesystem sandboxing. Custom contract tests require a disposable test
command. When no profile path is configured, the launcher creates a private
`.orcheo-dev/profiles.toml` and supplies it to the services. Development
services also resolve that existing file when launched with an older
environment lacking the setting. Production
startup continues to require the confined runtime.

### Shared workspaces

With `ORCHEO_SHARED_WORKSPACES=1`, one API, worker and Beat serve the
workspaces in the configured database. The root URL continues to address
`ORCHEO_WORKSPACE`, which provides the initial sign-in and bootstrap workspace.
Workspace URLs use `/w/{id}/`, including the console, MCP endpoint, webhooks
and OAuth issuer. OAuth discovery uses the corresponding well-known paths
at the public origin. Each workspace retains its own history file, lock,
grants, sessions and execution state.

The console lists workspaces matching the signed-in email or grant token.
An email user can create a workspace and receives its administrator grant.
A key needs administer access to create a workspace, and retains its scope
in the new workspace. Set `ORCHEO_ALLOW_WORKSPACE_CREATION=0` to disable creation. OAuth
agent sessions cannot create or list workspaces. Email sessions remain scoped
to their workspace, so switching may require another sign-in.

The shared Beat scans workspace hints and publishes IDs to the shared queue.
The solo worker acquires the selected workspace's execution slot for each
task. Existing history fences and run claims remain responsible for deciding
whether work can proceed. Deployments without the shared setting retain the
single workspace behavior.

**Status** Private MVP in progress: M0–M4 verified; remote servers, schedules and webhooks, agent notifications and public access designed below · [Acceptance report](acceptance.md) · [Product requirements](requirements.md) · [Delivery plan](plan.md)

The [legacy email inventory](legacy-email-inventory.md) records source findings
and proposed migration boundaries. It does not describe an implemented integration.

### Hosted database permissions and grant tokens

After creating or migrating tables, Orcheo revokes table privileges from
`PUBLIC` and the hosted web API roles `anon`, `authenticated` and
`service_role` when they exist. Only Orcheo's tables in the active schema
are affected. Doctor checks effective privileges for those roles and explicit
grants to `PUBLIC`. Run migrations as the table owner. Providers using other
role names require the operator to revoke their privileges and verify them
separately. Orcheo does not change default privileges or unrelated tables.

New manually supplied grant tokens must contain 32 to 1024 non-whitespace
characters. Generate them randomly. Existing tokens remain valid until rotated
or removed. Grants represent workspace membership and have no automatic expiry.
Grant tokens also have no automatic expiry, so operators must rotate or remove
them when access changes. Email and OAuth sessions retain their documented
expiration and revocation behavior.

Orcheo uses **LangGraph as its graph engine**. A workflow is a single Python
file using a small dialect of the [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api).
An author defines operations, binds their arguments in `add_node`, then wires
them with `add_edge` and `add_conditional_edges`. Edges determine execution
order. A data reference never adds an edge.

The workflow imports names from `orcheo`. The compiler reads the declarations
from the Python abstract syntax tree (AST). Only the trusted backend constructs
and runs a native LangGraph `StateGraph`. The two APIs differ where Orcheo
provides tool discovery, state generation and static checks.

## A complete workflow

In [release.py](examples/release.py), the operator binds `source` to a
read-only GitHub connection and `docs` to a confined export directory.
The filesystem version identifies its bundled package. The GitHub tool resolves from the hosted connection listing.

```python
from orcheo import END, START, Input, StateGraph, state, tool

# Definitions
read_release = tool("github_oauth.get_latest_release", connection="source")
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
        "tool": "github_oauth.get_latest_release",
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
        "tool": "github_oauth.get_latest_release",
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
| `null-body.json` | `null` | `INVALID_ARGUMENT_VALUE` | `save` | `/steps/save/args/content` |
| `empty-body.json`, `whitespace-body.json` | Empty or whitespace-only string | `INVALID_ARGUMENT_VALUE` | `save` | `/steps/save/args/content` |

The hosted result may omit the body or contain a null or blank value.
Missing bindings and invalid file content fail before the writer is dispatched.
All of these cases leave the file untouched.

### A workflow that uses a remote server

A remote tool is written the same way. Here the operator has connected
Linear's hosted MCP server under the alias `tracker`. The Linear tool name
and its arguments are illustrative; the real ones come from the tool list
the server publishes, which agents read with `search_nodes` and `show_node`.
The CLI's `orcheo nodes show` reads it from a catalog snapshot taken with
`orcheo packages snapshot`.

```python
from orcheo import END, START, Input, StateGraph, state, tool

read_release = tool("github_oauth.get_latest_release", connection="source")
create_issue = tool("linear.create_issue", connection="tracker")

graph = StateGraph(inputs={
    "owner": Input(str, min_length=1),
    "repo": Input(str, min_length=1),
    "team": Input(str, min_length=1),
})
graph.add_node("fetch", read_release(owner=state.owner, repo=state.repo))
graph.add_node("file", create_issue(team=state.team, title=state.fetch.tag_name, description=state.fetch.body))

graph.add_edge(START, "fetch")
graph.add_edge("fetch", "file")
graph.add_edge("file", END)

workflow = graph.compile(name="release-issue", output={"issue": state.file.id})
```

A remote tool has no package version, and selecting one fails with
`REMOTE_TOOL_VERSION`. Its step pins the fingerprint of the tool as the
bound connection lists it, and its fixtures omit `version` from
`expectTarget`. The server marks the issue tool as not read-only, so `file`
is a write and every run that reaches it needs a write approval. If the
server declares no output schema, `state.file.id` is checked when the run
reaches the output projection rather than at compilation.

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
registered server package, such as `filesystem`, and the remainder is its exact
tool name. A remote connection contributes a generated package named when
the connection is added, such as `linear`, holding the tools that server
lists for that connection.
Publishing pins the tool contract, package version and connection, or for
a remote tool its fingerprint and connection.
Multiple nodes can use one definition with different argument bindings.

### State and routing rules

- The first argument to `add_node` is the stable ID within its graph.
  Input and node names must be distinct. Both must be lowercase ASCII
  identifiers of at most 64 characters that start with a letter and are not
  Python keywords, so `state.<name>` always parses. Renaming a Python tool
  variable leaves node IDs and routing intact. Exactly one `compile`
  declaration assigns the named root to `workflow`. Its literal `name`,
  made of lowercase letters, digits and hyphens, is the workflow ID within
  the workspace. Other compiled graphs are local subgraphs that can be
  referenced by later declarations in the same file.
- A step call passes each argument as a keyword under the tool's own name.
  One that Python can't write as a keyword, such as `reply-to`, `from` or
  `$ref`, goes in a dictionary written in place:
  `send(**{"reply-to": state.sender})`. Its keys are literal strings, and
  its values follow the same rules as keyword values. Any argument may be
  written either way, with the same plan, and naming one twice is an error.
  `**` before anything else, or in any other call, is refused.
- `state` is a symbolic reference local to the graph receiving the declaration.
  `state.pulls.items` means the JSON field named `items`. A literal subscript
  can select a non-identifier key or array index. There is no method dispatch.
  Every input declares a type, either a plain type such as `str` or an
  `Input` that adds constraints.
- A node may read only inputs and results guaranteed available on every
  route to it.
- The compiler supports acyclic paths from `START` to `END`. Reject duplicate
  IDs, unknown endpoints, disconnected nodes, unsupported graph shapes and
  output references unavailable at termination. Complete registration of
  all nodes before checking edges and references.
- A router may additionally read the node that just
  completed. Use predicates comparing a state path to a literal
  using `==` or `!=` and an explicit destination for each Boolean outcome.
  A multi-source join guarantees all named predecessors. An exclusive branch
  guarantees only values common to the possible paths after they rejoin.
  Whenever a successful route enables any predecessor of a multi-source
  join, it must enable all of them. Reject joins that could wait for a
  skipped predecessor.
- Each step must execute at most once per invocation of its
  graph. If multiple incoming triggers for a step can activate on the same
  route, require an explicit list-source join. Separate incoming edges may
  converge at a step only when the compiler can prove their triggers are
  mutually exclusive. Reject ambiguous convergence and competing triggers
  into a multi-source join.

The compiler checks all combinations of up to eight Boolean branches. Writes
must run alone in their graph step. Put a list-source join before a write
that depends on parallel reads. State comparisons use canonical JSON values.

### Branches, joins and iteration

The [OAuth triage example](examples/pr_triage_oauth.py) uses a remote
GitHub connection named `source`, with package `github_oauth`. For the
GitHub-hosted OAuth endpoint, Orcheo adds read-only triage aliases to the
listed package when the required upstream tools and parameters are present
and both upstream tools declare a true read-only hint.
The aliases pin the actual upstream fingerprints and apply the same bounded
pagination, head checks and result normalization for the hosted server.
Disabling an upstream tool also disables its aliases. Other remote endpoints
and token connections do not receive these aliases.

The [PR triage workflow](examples/pr_triage.py) uses the curated GitHub reads
and the Linear tool verified in M6. Its Slack binding remains a placeholder.
The [offline harness](checks/m7_triage.py) substitutes a synthetic
notification tool. This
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

The current bounds are 100 items per collection, 10,000 child invocations
per run, five nested collections and 100 expanded graph steps. The worker's
tool-call limit defaults to eight and is configured with
`ORCHEO_TOOL_CONCURRENCY`. Each child has its own state and independent
transport sessions. Indexed `Send` tasks collect results in input order.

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
Exceeding the limit fails before the next write request. A root-level MVP
write set such as `["save"]` has a limit of one for each step it names. Reject a second dispatch reservation for the same invocation
path before sending any request, even if its graph-qualified write path
still has unused approved invocations.

Root writes retain their string IDs. Repeated writes are authorized with
objects such as `{"path":["rows","ticket"],"limit":5}`. The request digest
includes the chosen limits. Run records expose each invocation's path,
including its zero-based collection indices. Schema migration 7 backfills
the path of existing root records under the workspace history fence.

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
LangGraph, workflow compilation and MCP clients stay on the host. Functions
target the [MicroPython language subset](https://docs.micropython.org/en/latest/genrst/index.html).
Keep the single-file authoring syntax in [pr_triage.py](examples/pr_triage.py).

1. Extract the function definition without its decorator using the AST.
   Only the function reaches the guest, so validation rejects references
   to names other than its parameters, locals and the allowed MicroPython
   builtins, and imports and unsupported syntax. Compile it with the pinned MicroPython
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
   base64-encoded UTF-8 JSON as data and calls the function. This preserves
   supplementary Unicode characters that the guest JSON decoder cannot
   combine from escaped surrogate pairs. Leave host callbacks and
   directory mounts disabled. Provide no network, credentials or graph
   context. Discard the instance after every call, including failures.
3. Require a single JSON envelope on stdout, such as `{"result": "ready"}`.
   Reject duplicate keys, non-finite numbers and invalid Unicode on the host.
   Validate the result against the declared return type before updating
   LangGraph state. Reject extra output, malformed JSON and schema mismatches.
   Report a safe step error for unsupported code, traps and timeouts.
   Never retry the function in host Python.

   The guest frames raw UTF-8 strings and escapes the two framing bytes to
   avoid exhausting fuel while JSON escaping large strings. Each framing
   byte needs six bytes in JSON, so the framed stream is no larger than the
   JSON representation. The guest checks a lower bound before escaping
   framing bytes, and the host decodes the frames, strictly parses the
   resulting JSON and counts its bytes, including escapes, the envelope and
   the newline. The combined stream and the decoded JSON each retain the
   64 KiB limit. Either overflow reports `NODE_OUTPUT_LIMIT`. Computation or
   traversal that exhausts fuel, time or memory before producing the result
   still reports `NODE_LIMIT`.

The [compatibility check](checks/micropython_nodes.py) uses a 16 MiB guest
memory limit, 20 million units of Wasmtime fuel and a one-second epoch
timeout. Its standalone runner starts the epoch after compiling the pinned
WASI artifact and before instantiation. These are test settings. The check
collects both streams in memory for trusted fixtures. For live runs, enforce
worker CPU, memory and deadline limits externally and bound stdout and stderr
**during capture**. Use a runner that stops capturing at the output budget,
and keep the worker memory limit as a backstop.
The [package security notes](https://github.com/simonw/micropython-wasm#security-notes)
explain the host limits. The package's `host_result_bytes` controls callback
responses, so it cannot enforce the guest output budget.

`micropython-wasm` is an experimental alpha release, and its README says it
is not a complete security boundary by itself. Keep it behind an Orcheo
interface that takes a definition and JSON arguments and returns a JSON
result, so the runtime can be replaced without changing workflows.

The allowed builtins include `isinstance` for checking JSON values against
`dict`, `list`, `str` and other available types. Type checks run inside the guest.
Existing nodes may bind the name `isinstance` as a function, parameter or
local variable. A call through a shadowed name is rejected.

The runner limits guest memory to 16 MiB. It allocates 20 million fuel
units for inputs up to 4,096 canonical JSON bytes and 80 million for
larger inputs. The larger budget accommodates decoding and formatting
long text fields. Both budgets retain the same time and memory limits.
The worker has a three-second CPU limit, a five-second parent deadline,
a 1.5-second epoch deadline and a 64 KiB combined stream budget. Start the
epoch deadline after compiling the WASM module and before instantiation so
compilation under CPU contention does not consume the guest's time budget.
The CPU and parent deadlines still cover compilation. Linux
also limits address space to 1 GiB. A worker watchdog stops processes
whose peak resident memory exceeds 512 MiB on either platform. No host
callbacks or filesystem preopens are available.

### Compilation and execution

1. **Parse.** Read the Python AST. Accept the Orcheo import, documented
   declarations, literal bindings and supported builder calls. Never import
   the workflow, evaluate module expressions or execute workflow code to build
   a graph. Reject arbitrary calls. Treat future `@node` bodies as opaque.
2. **Resolve.** Look up literal tool names in a local catalog snapshot.
   For a new workflow, an omitted version selects the single recommended
   version and an omitted connection alias defaults to the server name,
   such as `filesystem`. A remote tool resolves against the tool list of the
   connection its alias names, taken from the workspace's catalog snapshot.
   When
   reviewing or editing a published revision, use its exported lock file
   and preserve existing pins. Check argument names, types, routing and
   state availability. A schema may list several types, as a nullable
   remote argument or result does; a value is refused only when none of
   its types is accepted. A `number` read from state may be whole, so an
   `integer` argument takes it. Flag optional paths, paths through a
   nullable object, values that may have a type the argument doesn't
   accept, and every result path of a tool without an output schema, for
   runtime checks.
3. **Record.** Emit a versioned JSON intermediate representation (IR)
   containing the resolved nodes, arguments, state paths, edges and output
   projections. Store the original source, source map, compiler version
   and tested backend version with the revision as provenance. The IR also
   powers offline preview without starting a graph or contacting an MCP
   server. Pins are the resolved facts that the source does not determine:
   each step's package version, manifest digest and upstream contract
   fingerprints, or for a remote tool its tool fingerprint, and its
   connection ID and policy version. Hash the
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
naming and dispatch rules on the simplest graph before M7 relies on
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

People publish, run and manage triggers and users in the web console, and
agents use the [MCP tools](#mcp-server). The CLI sets up and administers a
service, serves MCP over stdio and checks workflows offline. It has no commands
to publish, run or manage triggers (decided 2026-12-25), so a new feature needs
only the console and MCP, and nobody has to reach the host to use it.

The offline commands use only a bundled catalog and local files, so they also
work in a clean CI environment.

```sh
orcheo schema release.py --json
orcheo nodes search release --json
orcheo nodes show github_oauth.get_latest_release --json
orcheo nodes show filesystem.write_file --json
orcheo validate release.py --json
orcheo preview release.py --input input.json --json
orcheo test release.py --fixture fixtures --json
```

Schema returns the generated input contract. Search returns a bounded page
of IDs, summaries and effects. Show returns one contract, a copyable step
example and policy requirements. Preview emits an
ordered call list and marks unresolved bindings. It cannot certify current
access. A call list over 8 MiB, which an input named by many arguments can
reach, is refused with `PAYLOAD_LIMIT`. Preview reads its inputs
from a file such as `input.json`,
here `{"owner":"acme","repo":"widget"}`. A test takes its inputs from the
fixture instead, so a stored fixture reproduces the test exactly.
`--fixture` accepts a fixture file or a directory of them and can be
repeated. Tests
inject a fixture executor with no live fallback. The same argument checks
and result validation apply to fixture and live execution. Provider
contract tests separately exercise raw MCP replies from local servers.
Remote servers have no contract tests. Optional fixtures provide simulated
evidence for remote writes.

The bundled catalog holds only curated packages. With a token and a
reachable API, `nodes search` and `nodes show` cover the workspace's catalog
instead, which adds its registered packages and the generated packages of its
remote connections, and `orcheo packages snapshot` saves it for later offline
work. Without a token or an answering API, or with `ORCHEO_CATALOG` naming a
snapshot, they read the local catalog. A lock file carries the generated
contracts its steps use, so reviewing and editing a revision stays offline.
Search also includes historical local contracts that share a built-in package
name. Each match includes `manifestDigest`; `nodes show --manifest-digest` and
`show_node`'s `manifest_digest` select that exact manifest, with an optional
version checked for agreement. Without a digest, show retains its canonical
version selection. Workflows select the historical contract through the local
connection alias; built-in connections continue to use shipped contracts.

Each MVP fixture declares its workflow `inputs`, the exact ordered
`expectCalls` and either `expectOutputs` or `expectFailure`. The inputs must
satisfy the workflow's input schema, or the test fails before the graph
starts. Each MCP step fixture also declares
`expectTarget` with the qualified tool name, exact package version (absent
for a remote tool) and connection alias after applying defaults, as well
as `expectArgs` with the exact resolved arguments.
When testing with a lock file, require the additional `connectionId` field
inside `expectTarget` and compare it with the step's pinned connection ID.
For a standalone workflow the connection is unresolved and the field is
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
An example response after an agent types `contents` is shown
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

### Publishing and running

Publishing and running use the private service, through the console or the
MCP tools, which call the same API routes. Every publication starts from a
lock that the service resolves, so connections are reviewed before any
revision exists. In the console, **New workflow** takes the source and **Check
workflow** resolves it (`POST /workflows/resolve`, which reads the workflow's name
from the source). For an existing workflow, `POST /workflows/{id}/resolve` takes
the revision it builds on.

Deleting a workflow requires publish access. POST
`/workflows/{id}/delete-preview` returns the counts of revisions, runs and
associated triggers and a signed confirmation. If triggers exist, execute
access is also required. DELETE accepts the confirmation in its JSON body and
atomically removes the workflow, all its revisions, runs, events and associated
triggers. The audit entry remains. Unlinked request-key fences prevent retries
of deleted runs from dispatching writes again. A new publication with base
`new` can reuse the name. The legacy `include_deleted` option has no effect.

Without triggers, DELETE may still be called without confirmation. A changed
trigger set or record, revision set or run set invalidates the confirmation;
preview again before retrying. Queued and running runs block deletion.
Managed mail schedules must first be closed by their creator using signed mail
cancellation. The creator may then include them in a confirmed workflow
deletion with read, execute and publish access. A creator without publish
access can request removal through signed cancellation with `remove: true`,
allowing a publisher to delete the workflow afterward. Foreign schedules or
private runs block deletion without revealing private details. Removal retains
only a private scope record for other historical mail activity.

The private scope record left by removal does not prevent a publisher from
deleting the workflow. It continues to hide the history from other actors.
The workspace write lock serializes deletion with publication, submission and
trigger changes. Previously soft-deleted workflows are purged during the
workspace migration after checking for active work. The purge doesn't ask and
can't be undone, so the operator guide calls for a backup first.

Removing a closed managed mail schedule leaves a private scope record.
Workflow deletion may remove its runs without granting access to their
contents. Active foreign schedules and private runs without a removed
schedule still block deletion.

Resolve returns a candidate lock, its plan digest and the pins it adds or
changes. The versioned lock distinguishes candidate and published revision
locks. It carries the workspace and workflow IDs, base or revision ID, source
and plan digests, compiled IR, compiler and backend versions, exact catalog
manifests and their digests, and pins indexed by step path with the literal
tool selector, connection ID and policy version. Include only public package
metadata and authorized connection summaries. Omit credentials, secret
handles, launch settings and run payloads. A browser reads `1.0` back as `1`,
which would break the lock's signature, so with `lockText` the reply also
carries the lock as text, and publication accepts the lock and each fixture as
text.

After reviewing the connection summaries, add each step's reviewed connection
ID to every `expectTarget` of the fixtures. The console can also write a
starting fixture from the candidate, to be corrected. For example, if the approved export connection has ID
`conn_docs_42`, the writer's expected target becomes

```json
{
  "tool": "filesystem.write_file",
  "version": "1.0.0",
  "connection": "docs",
  "connectionId": "conn_docs_42"
}
```

Use each step's own reviewed ID, then publish the candidate with its fixtures
(`POST /workflows/{id}/revisions`).

Publication requires the exact candidate digest as `accepted` whenever it adds
or changes pins, which includes every pin of a new workflow. The console sends
it once the person accepts the listed pins.
Fixtures are optional at publication. If supplied, at least one must end
successfully, and the successful fixtures together must reach every write step. Expected
failures, such as the invalid release bodies, are further evidence that
later upgrades must preserve. The service validates each fixture's inputs
against the workflow's input schema, reruns every fixture, rejects the
publication if any fails and stores each fixture with its inputs. Later
checks rerun them from the revision record alone.

A run of a published revision starts with its preview
(`POST /workflows/{id}/revisions/{revision}/preview`), which returns the calls
with their resolved arguments, the write set and the revision's write
approval. The approval combines the workspace, workflow and revision IDs with
the plan digest. A run that authorizes writes passes it to `POST /runs` with
the write set, and the service checks that it names the workspace, workflow and
revision being run and that revision's plan digest. An approval prepared for
one revision therefore cannot authorize another, even when a comment-only
edit, reordered registrations or a copy under another workflow name leaves the
plan digest unchanged. The approval names the revision, not its inputs, so one
approval serves every run of that revision. Submission returns a run ID
immediately; the console and `get_run` follow the run to its final state.

Every submission carries a request key made from the restore epoch
(`GET /workspace/epoch`) and a new random ID. The console makes it and keeps
it for a retry of the same inputs; an agent takes it from `new_request_key`.
Reuse the exact key for retries, and generate a new one only for a deliberate
new submission. See [backup and restore](#backup-and-restore).

To review a published revision offline, download its source, lock and fixtures
from its console page (`GET /workflows/{id}/revisions/{revision}?text=1` returns
the lock and fixtures as the service wrote them). Keep the lock beside the
source, named `review.lock.json` for `review.py`, and the fixtures in one
directory.

An optional companion `review.defaults.json` contains a JSON object of
top-level input names and values for `review.py`. The CLI reads it alongside
the source when present, or accepts an explicit `--defaults JSON_FILE`.
The Python declarations remain the authority for types and constraints.
Unknown names and invalid values are rejected during compilation and
resolution. Inputs without defaults remain required.

A direct top-level string input with a default can supply a literal-only
tool argument, including a mail recipient. Compilation substitutes the
default into the reviewed argument and pins the input to that value with
an input schema constraint. A different destination requires a new
revision. Dynamic expressions and inputs without defaults remain invalid
for literal-only arguments.

The resolve API and `resolve_workflow` accept a `defaults` object. The
candidate lock includes it in the plan digest, and publication recompiles
against that lock and stores it in the immutable revision. The revision
export includes the defaults in the lock and provides a companion download.
Omitting defaults preserves the behavior and digest of existing plans.
Editing a local file never changes a published revision. Supply the desired
defaults when resolving each new revision, including when retaining the old
values. An empty object removes them.

Preview, fixture execution, submission and the worker resolve inputs by
overlaying the caller's top-level values on the revision defaults, then
validating the complete object. Explicit false, zero, empty strings and null
are values, subject to the declared schema. Nested objects are replaced
whole. The console sends unchanged defaults using their original JSON text so
large integers and decimal spellings survive browser number conversion.
Runs store the effective inputs encrypted, and retries with the same
request key and effective inputs return the same run. Schedules use their
fixed inputs over defaults. Webhooks additionally apply mapped delivery
values over defaults. An input cannot be both fixed and mapped. Defaults
are visible to revision readers, so keep credentials in connections.

```sh
orcheo preview review.py --lock review.lock.json --input input.json --json
orcheo test review.py --lock review.lock.json --fixture review.fixtures --json
```

Preview reports an approval only from a published revision lock whose workflow
name, exact source digest (including comments and registration order) and plan
digest all match the reviewed file, and it is the same approval the service
gives. Candidate locks and edited copies do not yield one, even with an
unchanged plan digest.

The workflow remains a single Python file. The lock file provides the saved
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
workflow without a lock uses the bundled catalog.

A filename change requires just this edit.

```diff
-graph.add_node("save", write_file(path="/exports/latest.md", content=state.fetch.body))
+graph.add_node("save", write_file(path="/exports/release.md", content=state.fetch.body))
```

In the console, choose **New revision from this one**, make the edit, update
the expected path in `success.json`, check and publish.

An argument-only edit keeps every pin, so it needs no accepted digest. Any
run that authorizes its writes still needs a write approval for the new
revision.
Publishing an edit requires the expected base and a lock associated
with that workflow and base. The source's `name` must match the lock's
workflow, so a renamed source fails with a conflict and is published as a
new workflow, with the base `new`. The client sends its resolved pins and
execution plan digest. The service uses the authoritative base revision,
verifies the requested pins against its catalog and connection records,
recompiles the source in that context and compares the resulting digest.
If an unchanged binding becomes unavailable, or its policy version changes,
return a conflict. A stale base returns the current revision ID for a
refetch and merge.

To add a new tool selector or deliberately update a pinned contract or
connection, resolve a new candidate against the current head. Resolving
preserves existing step pins by default and fills in pins for new steps and
changed selectors. `refresh` with `["*"]` resolves every tool step in the
source against current package recommendations and connection bindings,
respecting explicit tool versions and aliases in the source. Naming steps, as
in `["save"]`, limits the refresh to those steps, leaving other unchanged
steps using the same selector pinned to their original values.
`refreshPolicies` adopts the current policy version of each pinned connection
and changes nothing else. The console offers these as keeping the revision's
pins, taking each connection's current policy, or taking current tool versions
and policies; agents pass them to `resolve_workflow`. Resolve returns the
candidate plan digest and the differences from the base, including any changed
versions, connection IDs and policies. Review those differences and update
the fixtures' expected targets and arguments to match before publishing.

The server verifies the requested bindings, including their current policy
versions, and the accepted digest in the publication transaction. It
rejects any intervening change that makes the candidate invalid. A freshly
resolved candidate with a changed policy version must also require
acceptance of its new digest.

### Workflow terminology and compatibility

The console and MCP descriptions call a published graph a workflow.
The `/workflows` API routes and `#/workflows` console routes are canonical
aliases for the existing `/recipes` and `#/recipes` routes. Both use the same
handlers, authorization checks and response shapes. MCP lists
`validate_workflow`, `preview_workflow`, `test_workflow`, `list_workflows`,
`resolve_workflow` and `publish_workflow`. The corresponding legacy
`*_recipe` and `list_recipes` names are also listed as deprecated and remain
callable with identical schemas and permission checks.

The `recipe` field, lock signatures, diagnostic codes, database tables and
CLI JSON retain their existing names for compatibility. Source filenames
are independent of the workflow ID. CLI diagnostics use the supplied path.
MCP and service diagnostics use `workflow.py` for newly synthesized locations.
Existing signed locks retain their original source maps. Existing revisions
and approvals require no migration.

### MCP server

Both transports advertise the read-only `orcheo://dialect` resource in
`resources/list` and link to it in discovery and initialization instructions.
`resources/read` returns the packaged Markdown reference, including the
supported primitives, differences from LangGraph, constraints and runnable
workflow and fixture examples. It is available without workspace permissions or
an API call. The resource is static and cannot be subscribed to; event
discovery, reads and subscriptions still require read access.
The `validate_workflow` and `test_workflow` tool descriptions also include a
paired workflow and fixture. Their selectors and expected targets must agree,
and the examples are exercised together through the stdio transport.

The MCP server offers the same steps to agents as MCP tools, for clients that
work through tools rather than a shell. It is a thin layer over the compiler
and the API. Offline tools call the shared compiler and fixture executor, and
every other tool makes one API operation call, so the API authorizes every
call as it does for any client. It has two transports:

- `orcheo mcp` runs over stdio and calls the API with the token in
  `ORCHEO_TOKEN`. It has no database access and keeps no state beyond lock
  handles and its event cursor.
- The API serves it at `/mcp` over stateless Streamable HTTP: each POST
  carries one message and gets one JSON answer. The one exception is
  `subscriptions/listen`, whose answer is an event stream that stays open
  for [notifications](#notifications). Callers
  authorize with OAuth or a grant token, and each tool call runs the API
  operation in process as the caller. Requests from another browser origin
  are refused. Lock handles are kept in memory for each actor.

| Tools | Equivalent |
| --- | --- |
| `search_nodes`, `show_node` | `orcheo nodes search`, `orcheo nodes show`, including the workspace's remote tools when the server can reach the API |
| `validate_workflow`, `preview_workflow`, `test_workflow` | `orcheo validate`, `orcheo preview`, `orcheo test` |
| `workspace_status`, `list_connections` | `GET /workspace`, `GET /connections` |
| `list_connection_tools` | `GET /connections/{connection}/tools` |
| `probe_remote_server`, `add_remote_connection` | `POST /connections/remote/probe`, `POST /connections/remote` or `POST /connections` for credential-free declarations |
| `update_remote_connection`, `refresh_remote_connection` | `PATCH /connections/{connection}`, `POST /connections/{connection}/refresh` |
| `disconnect_remote_connection`, `remove_remote_connection` | `POST /connections/{connection}/disconnect`, `POST /connections/{connection}/remote/remove` |
| `list_workflows`, `list_revisions`, `get_revision`, `preview_revision` | `GET /workflows`, `GET /workflows/{id}/revisions`, `GET /workflows/{id}/revisions/{revision}`, its `POST .../preview` |
| `delete_workflow` | `DELETE /workflows/{id}` with publish access |
| `list_runs`, `get_run`, `cancel_run` | `GET /runs`, `GET /runs/{id}` with an optional wait of up to 60 seconds, `POST /runs/{id}/cancel` |
| `list_events` | `GET /events` with an optional wait of up to 60 seconds |
| `list_triggers`, `create_schedule`, `update_trigger`, `delete_trigger` | `GET /triggers`, `POST /triggers`, `PATCH /triggers/{id}` (including pause, resume and pointing at another revision with its approval), `DELETE /triggers/{id}` |
| `resolve_workflow`, `publish_workflow` | `POST /workflows/{id}/resolve`, `POST /workflows/{id}/revisions` |
| `new_request_key`, `submit_run` | `GET /workspace/epoch`, `POST /runs` |
| `pause_execution`, `resume_execution`, `check_runtime` | `orcheo workspace pause`, `orcheo workspace resume`, `orcheo runtime check` |

Tools exchange content instead of paths. Workflow source and fixtures travel
in the arguments. A lock returned by resolve, get or publish becomes a handle
derived from its digest, which later calls accept in place of the lock file
for as long as the server runs. The complete lock is accepted too, but at
`/mcp` only as the service signed it (`LOCK_NOT_ISSUED_BY_SERVICE`): a lock
carries the schemas that the API then checks values against. Errors are
tool results that carry the API's diagnostic codes, each with a hint toward
the next step. The tool list follows the caller's permissions, so a
read-only agent never sees publish or execute tools. The stdio server computes
it once at startup, and the endpoint on each request. Fixture guidance tells
agents to take expected connection IDs from the reviewed connections, never
from the lock under test. Agents with administer access can manage remote
connections. Signing in to a remote server or entering a token requires a
person in the console. Grant changes, server
approval, loss acknowledgment, installation and migration stay with people, in
the console or the CLI.

The server implements the stateless 2026-07-28 revision of the protocol,
including `server/discover`, and serves clients of earlier revisions after
`initialize`. Over HTTP, a client of an earlier revision names it in the
`MCP-Protocol-Version` header. Requests run concurrently, a cancellation
notification ends a run wait without a reply, and the stdio process exits
when its client closes stdin.

#### Notifications

Agents maintain workflows by reacting to failed runs, so Orcheo tells them
when runs end. Whenever a run reaches a final state, the transaction that
records the state also inserts a `run.finished` event. It holds a
never-reused sequence number, the restore epoch, the time, the workflow,
revision and run IDs, the trigger that started the run if any, the final
state and, for a run that did not succeed, the step and safe diagnostic
code, such as `TOOL_CONTRACT_CHANGED`, `SIGN_IN_REQUIRED` or
`WRITE_OUTCOME_UNKNOWN`. When a [trigger](#schedules-and-webhooks) pauses,
the same transaction inserts a `trigger.paused` event with the trigger,
workflow and revision IDs, the run that caused the pause if any, and the
reason as its code. The code tells an agent whether
it can repair the workflow itself or must ask a person, for example to sign
in again or to reconcile a write. Events never hold inputs, outputs,
arguments, provider text or credentials. Their only author-chosen text is
the workflow ID and step name, both lowercase identifiers, so they carry
nothing that could instruct an agent. They are kept for 30 days.

`GET /events` returns events after a cursor, oldest first, to callers with
read access, optionally filtered by workflow and waiting up to 60 seconds for
the next one. Without a cursor it returns the most recent page, and
`after=latest` returns no events with the cursor of the newest, so a client
can start from now. A cursor combines the restore epoch and a sequence number. A
cursor from an earlier epoch fails with `EVENT_CURSOR_STALE` and the first
cursor of the current epoch, so an agent that missed a restore rereads
rather than skipping events. `GET /events/stream` sends the same events as a
server-sent event stream. A stream with nothing to send yet starts with its
cursor as an event ID, so a client that asked for `latest` misses nothing
when it reconnects. The worker commits run states in its own process, so the
API learns of new events through PostgreSQL `LISTEN`/`NOTIFY` sent on commit
and polls every two seconds as a backstop.

Agents receive events in three ways, all of them reading the same records:

- **MCP subscription.** The server exposes the resource `orcheo://events`.
  A 2026-07-28 client subscribes to it with `subscriptions/listen`, and the
  server sends `notifications/resources/updated` for that URI within five
  seconds of a visible failed, unknown or cancelled run or a paused trigger,
  coalescing bursts to at most one a second. Successful runs remain in the
  event history and do not cause notifications. A burst containing both
  actionable events and successes still produces an update. The client
  then calls `list_events` with its cursor. A partial index on actionable
  events keeps the per-reader lookup independent of successful-run history.
- **Claude Code channel.** `orcheo mcp --channel` declares the
  experimental `claude/channel` capability, follows `GET /events/stream`
  and forwards those same actionable events as `notifications/claude/channel` messages, with
  IDs, state and code as metadata, so that it reaches a running Claude Code
  session's context. The follower advances its cursor over successes too.
  No client capability signals that a client accepts
  them, so channel mode is opt-in. Channels are a Claude Code research
  preview: the session starts with
  `--dangerously-load-development-channels server:orcheo`, and because a
  session that negotiates 2026-07-28 can't deliver channel messages, with
  `MCP_PROTOCOL_NEGOTIATION=legacy`. Channels work only over stdio.
- **Catch-up.** Any client calls `list_events` with the cursor it last
  saw, including after reconnecting or from a client of an earlier protocol
  revision without subscriptions. Explicit history and the HTTP event stream
  include successful runs as well as actionable events, subject to the same
  visibility rules.

Notifications are a prompt to look, never a source of truth. An agent reads
the run with `get_run` before acting, and a missed notification is
recovered by the next `list_events` call.

## Persistent agent reminders

The shared Celery scheduler checks private reminders alongside workflow schedules.
A fenced transaction records each delivery
and advances its schedule together. On restart, an overdue one-off fires
once; an overdue recurring reminder records its oldest outstanding due time
and resumes after the current time. The scheduler listens for committed schedule
changes and waits until the next due time, with a bounded rescan after missed
notifications. Reminders do not start workflows or depend on a connected client.

The authenticated actor owns each reminder. Read and execute access are required to create, edit
and cancel; read access lists and inspects only that actor's records in the
current workspace. Messages and delivery snapshots are encrypted with the
payload key. Delivery history survives cancellation and edits; it is not
automatically pruned. Cancellation and firing serialize under the workspace
lock. Identical reminders are independent.

MCP exposes create_reminder, list_reminders, get_reminder, update_reminder,
cancel_reminder and list_due_reminders. Schedules contain an explicit IANA
timezone and a local ISO start time (dtstart), with an optional RRULE.
A start without a rule fires once. Recurrences follow the shared calendar
validation and daylight saving rules. The resource `orcheo://reminders/due` returns the
most recent 50 deliveries; use list_due_reminders to page older deliveries.
`GET /reminders/due` returns deliveries newest first with a `sequence` numbered
from 1 within the authenticated actor and workspace. Pass `next_before` as
`before` to retrieve older deliveries. The append-only history keeps these
numbers stable across restarts. `GET /reminders/marker` returns the actor's
delivery count, which changes only when that actor receives a delivery in the
workspace. The database-wide sequence remains internal.
Notifications contain only the resource URI and subscription ID. MCP
2026-07-28 clients can request the resource through subscriptions/listen;
stdio polls the actor's marker and HTTP uses the workspace notifier with a
fresh authorization and actor marker check. Older initialized clients can
use the tools and read the resource but cannot subscribe. Clients must
reconnect and inspect history after a disconnect; notifications are hints
and can be coalesced or missed.

Modern resource lists and workspace resource reads carry private cache hints
with a zero TTL. The static dialect and empty resource template list may be
cached publicly. Legacy responses retain their original shape. Stdio holds the
subscription lock through acknowledgment and registration. Each reminder
subscription keeps its own marker; a poll only updates subscriptions present
when it began, so a new subscription cannot miss a change consumed by another.

## Components and trust boundaries

Use a shared Python AST compiler for local and service-side validation.
The typed JSON plan is the interface to the runtime. Start with a private
API and a supervised sequential worker on one host. The API remains available
for inspection when worker execution is paused. PostgreSQL holds the durable
queue and run history. This keeps local checks database-free and avoids a
second queue service. The tradeoff is that a live installation requires
PostgreSQL and a trusted host for the selected local MCP servers. The live
service targets Linux with cgroup v2. Offline commands run wherever Python
does. People and agents reach the API from the internet through a TLS
reverse proxy, as [serving the public internet](#serving-the-public-internet)
describes.

```mermaid
flowchart LR
    A[Agent or maintainer] --> B[CLI]
    W[Webhook senders such as GitHub] -->|HTTPS| R
    A --> Q[MCP server]
    A -->|Browser| U[Web console]
    B --> C[Local compiler and catalog]
    Q --> C
    C --> D[Preview or fixture test]
    B -->|HTTPS| R[TLS reverse proxy]
    Q -->|HTTPS| R
    U -->|HTTPS| R
    R -->|Loopback| E[API and scheduler]
    E --> F[(PostgreSQL)]
    P[Local supervisor] -->|Manages worker and tool processes| G
    F -->|Queued run| G[Worker]
    G -->|Dispatch records, outcomes and events| F
    G --> L[Compiled LangGraph]
    L --> M[Orcheo node adapter]
    M -->|MCP tool| H[Connection resolver]
    M -->|Custom node after MVP| N[Isolated worker]
    N --> O[micropython-wasm]
    H --> I[MCP client]
    I -->|Sandboxed stdio| J[Filesystem server]
    I -->|Sandboxed stdio| Y[Bundled browser server]
    I -->|Sandboxed stdio| K[Filesystem server]
    I -->|Streamable HTTP over HTTPS| S[Remote servers such as Linear]
```

Bind the service to loopback. Operator-issued credentials grant
read, publish, execute or administer access independently. Keep credentials
outside workflows and command arguments. An editing agent can work offline or
receive read and publish access alone, and never needs administer access.
The server checks authorization on every operation, before it does the work
a request asks for, such as compiling a source, checking a lock or checking a
package's schemas. The write flag and the write approval record intent and
grant no permissions.

The CLI and `orcheo mcp` call the API at `ORCHEO_URL`, or without it at the
loopback port in `ORCHEO_PORT`, 5230 by default, which `orcheo serve` binds.

| API operation | Responsibility |
| --- | --- |
| `GET /connections` | List accessible aliases, connection IDs, package IDs, capabilities and, for a remote connection, its URL and whether it needs sign-in. Administrators with read access also see the workspace secret ID and migration status for credentialed local connections. Omit secret values, legacy references, sign-in tokens and launch settings. |
| `POST /connections/{connection}/secret` | With administer access, bind or rebind active workspace secrets to a reviewed local connection. Accept `secretId` and, for declared requirements, `env`, or a `bindings` map of declared environment names to secret IDs. The map updates all supplied bindings together. Use `dryRun` and `acceptImpact` for the connection apply impact review and policy version rules. Other connection settings cannot be changed here. |
| `GET /connections/{connection}/tools` | With read access, list a remote connection's recorded tools, their effects and pinned revisions. |
| `POST /connections/remote/probe`, `POST /connections/remote` | With administer access, check a remote server or add it. Adding with a static token requires a person. |
| `PATCH /connections/{connection}`, `POST /connections/{connection}/refresh`, `POST /connections/{connection}/disconnect` | With administer access, update a remote connection, refresh its tools or disconnect it. |
| `POST /connections/{connection}/remote/remove` | With administer access, remove a remote connection. Reject local connections and require the impact digest when revisions are blocked. |
| `GET /packages` | Return the workspace's catalog: the curated and registered packages, the generated package of each remote connection and the recommended versions, as `nodes search`, `nodes show` and `packages snapshot` use them. |
| `GET /events`, `GET /events/stream` | With read access, return workspace events after a cursor, or stream them, as [notifications](#notifications) describes. |
| `POST /workflows/{id}/resolve` | Check publish access and prepare a candidate lock and plan digest against the expected base, including `new`. Refresh every selector, named steps or only policy versions on request. Before resolving a remote step, fetch the connection's current tool list from its server, so an agent can adopt a changed tool without an administrator. Return the proposed pin changes for review. |
| `POST /workflows/{id}/revisions` | Check base revision and that the source's name matches the workflow, recompile source, compare the resolved plan digest and verify the requested pins against current connection records. Require the accepted digest when pins are added or changed, including every pin of a new workflow. Fixtures may be omitted or empty. If supplied, require at least one successful fixture, with the successful fixtures together reaching every write step. Validate each fixture's inputs, run every fixture, reject the publication if any fails and store each fixture with its inputs. Return revision ID, plan digest and write set. |
| `GET /workflows/{id}/revisions` | List revision IDs, parents, timestamps and authors, newest first. |
| `GET /workflows/{id}/revisions/{revision}` | Return source, the stored fixtures with their inputs and the pinned resolution context for offline review, including the IR and safe connection summaries. |
| `GET /workflows` | List each active workflow with its head revision, revision count, head author and time, step count, write set and most recent run. The legacy `include_deleted` option has no effect. |
| `GET /workflows/{id}` | Return the workflow head. Removed workflows are absent. |
| `DELETE /workflows/{id}` | With publish access, permanently remove the workflow, revisions, runs and associated triggers after checking for unfinished runs and confirming triggers. The audit entry and unlinked request-key fences remain. The `/recipes` aliases support the same operations. |
| `POST /workflows/{id}/revisions/{revision}/preview` | Preview a published revision from its stored source and lock as `orcheo preview` would, with optional inputs. Return the calls with resolved arguments, the write set and the revision's approval, whether it is the workflow head and whether it is currently executable or what blocks it. |
| `GET /workspace/epoch` | With execute access and verified, unpaused history, return the current restore epoch for creating request keys. |
| `GET /workspace` | Return the caller's actor and permissions and whether execution is paused and history verified. While history is unverified, only administer access may read it, as a snapshot. |
| `POST /runs` | With verified, unpaused history, look up the complete request key before checking revision executability. An identical request returns its run after an access check, even if the revision has since been blocked, and a different payload conflicts. Otherwise check the epoch encoded in the key, check that the write approval names the workspace, workflow and revision being run and that revision's plan digest, and check that the revision is executable with compatibility evidence for the active runtime and server builds. Authorize inputs and the exact write set, then durably enqueue. |
| `GET /runs/{id}` | Return state, step history, safe diagnostics and authorized named outputs. Each settled step records whether its call began sending, so a step that failed before dispatch reads as not sent. When the run did not succeed, list completed and unresolved writes first. |
| `GET /runs` | List safe run summaries newest first, without inputs or outputs, optionally filtered by workflow and state. Page with `limit` (1 to 200, default 50) and `before`, the last run ID of the previous page. While history is unverified, only administer access may read it, as a snapshot. |
| `POST /runs/{id}/cancel` | Cancel a queued run, or durably record the cancellation of a running run under the same lock used for dispatch and transport send. Acknowledgment guarantees that no new request will be sent for the run. Calls already sent still settle and record their outcomes. |
| `GET /triggers`, `POST /triggers`, `PATCH /triggers/{id}`, `DELETE /triggers/{id}` | List triggers with read access. Create, update, pause, resume and delete them with execute access, as [schedules and webhooks](#schedules-and-webhooks) describes. Creating a trigger or pointing it at a revision checks the approval as `POST /runs` does. The caller becomes its owner, as they do when changing its inputs, schedule or webhook mapping. `GET /triggers/{id}?text=1` also returns the fixed inputs and the conditions as JSON text, for a form that sends them back. |
| `POST /triggers/{id}/secret`, `POST /triggers/{id}/map`, `GET /triggers/{id}/firings` | Rotate a webhook secret and return it once, to a first-party sign-in only; the caller becomes the trigger's owner. Show the inputs and condition results a sample delivery would produce. List firings, newest first. |
| `POST /hooks/{trigger_id}` | Public. Verify a webhook delivery and start at most one run for it, as [schedules and webhooks](#schedules-and-webhooks) describes. |

The API also serves a web console at `/ui/` for operators. It is a set of
static JavaScript modules with no build step, served with
a restrictive content security policy. People sign in with an emailed code,
or with a grant token where email sign-in is off. It keeps credentials in
origin-local browser storage across tabs and restarts. It calls the operations
above with the grant token or the session's access token and shows only the
controls the grant allows. A Web Lock serializes refresh and sign-out across
tabs. Storage events propagate sign-out and identity changes. On first use
after an upgrade, a tab migrates its old session storage if no shared
credential exists. An existing shared sign-in wins. An origin-local marker
records migration or an explicit sign-in or sign-out, so a later tab cannot
restore stale credentials after sign-out. Run inputs remain tab-local and are
bound to an opaque sign-in identity, including for grant tokens. Older tab-local
input records are discarded on startup because they may contain a token.
Requests and status updates discard both successful and failed responses when
the sign-in identity changes, so an earlier denial cannot sign out a new user.
It hosts the
consent page for agents and lists and disconnects connected agents. It inspects workflows, revisions,
runs, the catalog and connections. It submits runs after their write steps
are authorized, cancels runs, pauses and resumes execution and runs the
compatibility check. With execute access it creates schedule and webhook
triggers, edits their inputs, schedule or webhook mapping, shows a webhook
secret once and rotates it, previews a sample
delivery, lists firings, and pauses, resumes and re-points triggers. With
administer access it adds remote connections,
signs in to them or replaces their access tokens, refreshes their tool lists
and disables tools or connections, as [remote servers](#remote-servers)
describes, and adds and
changes users (their email address and permissions) on the Workspace page.
With publish access it checks a workflow, shows the pins to accept, edits
fixtures and publishes a new workflow or revision. A revision's page downloads
its source, lock and fixtures. Connections files, package registration, server
approval, loss acknowledgment and setting an actor's token to a chosen value
remain CLI operations.

The Plan tab shows a Mermaid flowchart generated from the selected revision's
compiled plan. Linear plans use the route's edges. Graph plans use the explicit
edges and Boolean branches, with a wait-for-all node for each list-source join.
Forks are labeled on outgoing edges, including arrows into joins. An `each`
step expands to its own child graph. Nodes show a short step name and its effect or iteration kind;
terminals, writes, iterations, joins and conditions have distinct styling.
The Step and route details panel retains full step names, tool identifiers,
effects, iteration bounds, and bounded collection and branch expressions. The Mermaid source includes
bounded descriptions as comments. Diagrams retain their measured size and
scroll horizontally inside the frame when wider than the console. The source
is available alongside each diagram. Missing, unsupported or failed diagrams
show a fallback while the other revision tabs remain available.

The console ships a pinned Mermaid 11.15.0 distribution and its license in
the console assets. Each diagram renders in a sandboxed frame with an opaque
origin, no network connections and a separate content security policy for
Mermaid's measurement styles. Only allowlisted SVG elements and attributes
are copied into the visible diagram. Generated IDs and escaped labels keep
plan values out of Mermaid syntax. Decimal entities in SVG text are decoded
into text nodes after parsing, including entities split across spans. The
frame restores centered SVG text alignment and uses the same font size and
family for measurement and display. Long labels are abbreviated for display.
Path abbreviation preserves comparison
operators and literal text when space allows, and preserves each step's item
bound and concurrency. The grouped text fallback includes each step's collection
and bounds. State paths use brackets for indices and
nonidentifier keys. Branch literals retain numeric tokens from the revision's
canonical lock text, including numbers inside arrays and objects. When that
text is unavailable, numeric literals are marked unavailable. Public renderer
assets support ETag revalidation with their cross-origin resource policy intact.
Diagrams with more than 300 expanded connections or 50,000 source characters
use a grouped text list of all connections instead of invoking the renderer.
The Mermaid source and child graphs remain available. Diagram conversion
bounds expanded connections across the plan to 10,500, allowing for the
compiler's 100-step graph limit. Each view owns and closes its message channels
when the tab or revision changes. The main console retains its
restrictive policy and the frame receives no session credentials.

The publish page keeps an unpublished draft in the tab with the revision it
builds on, so that a publication made meanwhile is refused as stale instead of
overwritten. An unchanged draft follows the head, and any draft can be
discarded. A form that sends a whole setting, such as a trigger's inputs or
webhook mapping, a connection's disabled tools or an actor's permissions,
reads the current value before saving and sends nothing if it changed since
the form was filled. That is a check, not a lock: a change made between the
two requests is still overwritten. JSON that was typed, or that the service
returned as text, is sent as written, since JavaScript would write `1.0` back
as `1`, which a webhook condition doesn't match. A browser rounds whole numbers
beyond ±2⁵³, so the console refuses one that was typed into it. When the reply to a
submission is lost, the launch page keeps that submission's request key for
the same inputs, including after they are reviewed again, so submitting them
can't start a second run.

### Sign-in and agent authorization

An actor has workspace permissions and is either a user or a service account.
Users can sign in with an emailed code. Service accounts have no email address
and use API keys for automation. An actor can own multiple keys. Agents can
also authorize with OAuth to use the MCP endpoint as an actor.

Keys have a name, an owner, a creation time and a permission scope. Each
request uses the intersection of the key scope and the owner's current
permissions. A key can be rotated or revoked independently. Existing grant
tokens migrate to default keys that inherit their owner's permissions. Grants
without an email address migrate as service accounts. Adding an email address
to such an actor converts it to a user.

- The API accepts keys for the CLI, MCP and scripts. The console offers email
  sign-in where configured and key sign-in otherwise.
- `ORCHEO_EMAIL_DOMAINS` lists the domains whose addresses may sign in by
  email; unset, any address on a grant may. A domain matches exactly, without
  its subdomains. Another address gets the same answers as one without a
  grant, and no code. A session that began by email, including an agent's,
  is no longer renewed once its domain is withdrawn.
- A sign-in setting the API can't read, such as a domain list not separated by
  commas, stops `orcheo serve` with `SERVICE_CONFIGURATION_REQUIRED`, naming
  the setting; `orcheo doctor` reports the same before a start.
- Codes and tokens are random, and the database keeps only their digests. A
  code has six digits, expires after 15 minutes, works once and allows five
  tries. Requests for codes are limited per address and per client address,
  and neither their answer nor the answer to a wrong code reveals whether an
  address has a grant.
- With `ORCHEO_SMTP_TLS` at `starttls`, the default, or `ssl`, a code and the
  mail server's password are sent only to a server whose certificate is valid
  for `ORCHEO_SMTP_HOST` and verifies against the trusted roots of the API's
  host. `none` uses no TLS.
- A session pairs a 15-minute access token with a refresh token that changes
  on every use. Replaying a used refresh token ends the session, except for an
  identical console exchange that proves possession of both proposed new
  tokens while they are still current. The console stores the proposed pair
  before sending so it can recover a lost response. The database stores only
  token digests and keeps used refresh digests until session removal. OAuth
  clients retain strict replay detection and cannot use the console exchange.
  Console sessions have an absolute lifetime of 7 days by
  default. `ORCHEO_CONSOLE_SESSION_DAYS` sets it to a whole number from 1 to 30;
  an invalid value stops the API with `SERVICE_CONFIGURATION_REQUIRED` and is
  reported by `orcheo doctor`. The setting applies to new sessions only.
  Refresh never extends the original deadline, and access tokens expire after
  15 minutes or at that deadline, whichever comes first. Agent sessions retain
  their separate 30 day lifetime. The console renews tokens issued for more
  than 60 seconds when they enter their last minute. For tokens issued for
  60 seconds or less, and older stored sessions without a renewal time, it
  waits for an access denial and then renews and retries once, or renews when
  the recorded access expiry has passed. Transient failures retain the pending
  exchange for retry. A refused refresh clears the shared sign-in. Browsers
  need Web Locks in a secure context to renew safely. This avoids repeatedly
  rotating tokens near the session deadline.
  Requests and queued renewals retain the identity that started them. If the
  sign-in changes, the console aborts the request instead of retrying it with
  the replacement credentials or displaying its response. Remembered run inputs
  belong to the sign-in that submitted them and are cleared on identity changes.
- A session belongs to an actor and acts with the grant's current
  permissions. It ends when it is signed out or disconnected, when the email
  or key it began with is no longer active, or when the restore epoch
  changes. Changing a grant's email, or setting its token with
  `orcheo grants apply`, revokes every session of its actor, and any approval
  an agent hasn't yet exchanged for tokens. Creating, replacing or removing a
  token with `tokenAction` revokes only those approved with the old token, so
  email sign-ins stay. The old value coming back revives nothing. Sessions sit outside the fenced history, so signing in never
  advances the history head.
- Anyone can register a client and start an authorization, so what that
  stores is bounded. Authorization requests are limited per client address, a
  client has at most 20 that nobody has answered, a new one taking the place
  of the oldest, and expired requests, codes and sessions are removed a day
  later, whenever a sign-in code is requested or an authorization starts.
- The API is the agents' protected resource and authorization server. It
  publishes RFC 9728 and RFC 8414 metadata, registers clients dynamically,
  requires PKCE with S256, and accepts only `/mcp` as the resource. A
  redirect must use HTTPS, loopback HTTP or a private-use scheme. A person
  approves each authorization on the console's consent page. They can grant
  only scopes that the client requested and their own grant includes, so an
  agent's permissions are the intersection of the two. The scopes are the
  four permissions. A refresh may ask for fewer of the approved scopes for the
  new access token; the session keeps what was approved.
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

### Signing in to remote servers

For a remote server, Orcheo is the OAuth client, following the
[MCP authorization specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization).
An administrator can add and manage a connection in the console or through
MCP. Signing in requires a person in the console because the provider's
consent page needs a browser. `connections apply` can declare one beforehand,
without a credential, as [administration](#administration) describes.

- **Add.** The administrator enters the server's HTTPS URL, a package name
  (proposed from the server's reported name, and distinct from every
  curated package) and an alias. Orcheo connects and lists the tools
  without credentials. A `401` answer to either, with protected resource
  metadata, starts OAuth; a server may answer discovery and still require
  sign-in to list. Otherwise the form asks for a static token, such as a
  personal access token, or connects without one when the server lists tools
  without sign-in.
  New connection URLs cannot contain fragments or user information. Queries
  are accepted only on `https://mcp.cloudflare.com/mcp` with `codemode=false`,
  or `https://mcp.supabase.com/mcp` with `project_ref` (20 lowercase letters
  or digits), `features=database` and/or `read_only=true`. Each key may occur
  once; encoded names or values and all other options are refused. Probing,
  adding and declaring use the same policy. Reviewed options are sorted and
  the host normalized for connection identity. A different option set needs
  a new connection and revision; its policy and credentials are independent.
  The provider references describe [Cloudflare Code Mode](https://github.com/cloudflare/mcp#disable-code-mode)
  and [Supabase configuration](https://supabase.com/docs/guides/ai-tools/mcp#configuration-options).
  Views show reviewed options and omit unreviewed legacy queries. Rotate any
  credentials previously included in a URL and replace that connection.
  OAuth uses the full connection URL as the resource, including its options.
  Redirects cannot change the path or query of a scoped connection.
- **OAuth.** Discover the authorization server's metadata and register in
  the way it supports: with a client ID metadata document served at
  `ORCHEO_PUBLIC_URL/oauth/client-metadata.json`, or by dynamic
  registration. For loopback deployments, prefer dynamic registration when
  available because a remote provider cannot fetch the local document.
  GitHub supports neither, so an operator registers a GitHub
  App and sets `ORCHEO_GITHUB_CLIENT_ID` and `ORCHEO_GITHUB_CLIENT_SECRET`.
  That client is used only for a server at `https://api.githubcopilot.com`
  whose authorization server is `https://github.com/login/oauth`, and no
  scopes are sent, since the app's permissions apply. The secret is read
  from the environment when needed and never stored. Send the administrator's browser to the authorization
  endpoint with PKCE S256, a random `state` bound to their console session,
  the scopes the server's challenge or metadata names, and the
  [RFC 8707](https://www.rfc-editor.org/rfc/rfc8707) `resource` parameter
  naming the server, so that its tokens are issued for that server alone.
  The callback at `/connections/oauth/callback` checks `state`, exchanges
  the code and stores the tokens.
- **Addresses.** The server and its provider name further URLs: the
  resource metadata, the authorization server and its endpoints. Each must
  use HTTPS, or HTTP on this host, and only a connection whose own URL is
  on this host may use one on this host, so a remote server can't point
  sign-in requests at local services. Orcheo passes over such a resource
  metadata URL in favor of the server's well-known paths, skips such a
  revocation endpoint and refuses any other with `INVALID_PROVIDER_URL`.
- **Store.** Encrypt access and refresh tokens and static tokens with
  `ORCHEO_CREDENTIAL_KEY`, a key kept apart from the payload key. Keep them
  outside the fenced history, like console sessions, so a token refresh
  never advances the history head. A static token travels only from the
  console form to the API. No response, lock, log, event or run record
  contains a token, and agents never handle one.
- **Use.** Present a token only to the origin of the connection's URL and
  never follow a redirect to another origin with it. Refresh an access token
  that expires within 60 seconds before using it, or within the second half
  of its lifetime when that is shorter, so short-lived tokens aren't
  refreshed before every request. Refresh once when the tool listing that
  precedes a call is refused with `401`. Serialize
  refreshes for each connection, because refresh tokens may rotate. A token
  that came without a refresh token stays in use while it has at least ten
  seconds left, and then the connection needs sign-in.
- **Fail.** When the provider refuses a refresh with an OAuth error answer
  (`400` or `401`), or the listing is still refused, mark the connection as
  needing sign-in and fail the step before sending its call with
  `SIGN_IN_REQUIRED`. When the provider can't be reached or answers with
  another status, such as `429` or `503`, keep the sign-in. A refresh made
  ahead of expiry then leaves the current token in use while it has at least
  ten seconds left. Otherwise fail the step before sending its call with
  `PROVIDER_UNAVAILABLE`. The run's event carries the code. A `401` answer
  to a write call that was already sent leaves its outcome `unknown`, like
  any other error after dispatch, which is why a token about to expire isn't
  used.
- **Renew.** Signing in again replaces the tokens without changing the
  connection ID or policy version, so existing revisions run again without
  republishing. It doesn't revoke the replaced tokens: a provider may return
  the same refresh token, or end the whole grant when one token is revoked.
  Disconnecting attempts to revoke every token of the current and deferred
  grants when the provider supports
  [RFC 7009](https://www.rfc-editor.org/rfc/rfc7009), then deletes the stored
  credentials. Revocation is confirmed only when every token request succeeds.
  A missing endpoint or any failed request leaves revocation unconfirmed. A
  restored database can hold refresh tokens the provider has since
  replaced; the first failed refresh then asks for a new sign-in.
- **Replace a static token.** An administrator enters a new one on the
  connection. Orcheo lists the server's tools with it first, so a token the
  server refuses replaces nothing and fails with `SIGN_IN_REQUIRED`, as when
  adding a connection. The connection ID and policy version stay, so existing
  revisions run again without republishing. A connection that uses no access
  token fails with `TOKEN_NOT_OFFERED`.

The audit log records adding, signing in to, refreshing and disconnecting
each remote connection, and removing any connection, with actor and time and
without tokens.

### Administration

Administrative operations change what revisions may run, so each needs
administer access, records its actor and time, and has a matching API
operation.

MCP exposes `list_connection_tools` with read access for the latest recorded
tools of a remote connection. With administer access, agents can probe and add
remote servers, update their aliases, enabled state and disabled tools, refresh
their listings, disconnect them or remove them. Adding with an explicit
`oauth` or `token` auth mode declares the connection without contacting the
server. MCP checks the URL before forwarding it. Argument validation reports
schema errors without including submitted values. Credentials and OAuth consent
remain in the console. Updates,
disconnects and removals support dry runs and require the current impact
digest when revisions would be blocked. The remote removal endpoint rejects
local connections.

| Operation | Command | Rules |
| --- | --- | --- |
| Change connections | `orcheo connections apply connections.toml --dry-run` | Create connections, change secret handles, retarget aliases, enable or disable connections and issue policy versions from a reviewed file that holds no secrets. The dry run lists each change and the workflow heads and revisions it would block, with an impact digest. Applying a change that blocks anything requires `--accept-impact` with that digest, and the service rejects it if the impact has changed since. |
| Manage remote connections | Console Connections page or MCP | Add, refresh, rename, enable, disable or disconnect a remote connection. Sign in or replace its access token in the console. Changes that block revisions require the impact digest. Refreshing the tool list changes no pin. `connections apply` can also declare remote connections without credentials, which then need sign-in in the console: an entry with `kind = "remote"`, a new connection ID, an unused alias and package name, `url`, `auth` (`oauth`, or `token` for a static token), `enabled` and optionally `disabledTools`. Applying it contacts no server, so the connection lists no tools until someone signs in or enters its token there. An entry that matches an existing remote connection changes nothing, and any other entry for one is refused with `REMOTE_CONNECTION_IN_CONSOLE`. |
| Remove a connection | Console or MCP for remote connections, host CLI for local connections | Take a connection out of the workspace for good, as [removing a connection](#removing-a-connection) describes. The request must accept the impact on published revisions and triggers. |
| Approve a server build | `orcheo servers approve <profile> --build <digest>` | The digest must be the one the profiles the API read when it started produce, or the approval is refused with `SERVER_BUILD_MISMATCH`, or with `SERVER_PROFILE_MISSING` for a profile it lacks. Requires passing package contract tests with the active runtime against the candidate build and, for a profile that verifies once per process, a recorded fixed-list finding for that build. Rerun affected revisions' stored fixtures and report any that would be blocked before activation. |
| Check a runtime | `orcheo runtime check` | Run from a candidate installation. Reruns stored fixtures and package contract tests with its runtime and the selected server builds, starts the [bundled browser server](#the-bundled-browser-server) where a revision uses it, records passing evidence for that combination and lists the revisions that would be blocked. |
| Pause or resume execution | `orcheo workspace pause`, `orcheo workspace resume` | Pause closes dispatch under the send lock and remains set across restarts. The worker keeps running while paused, without claiming runs or recovering interrupted ones, and resumes claiming when execution resumes, so neither operation needs a restart. Unverified history still stops the worker. Resuming requires the database's history head to match the external state exactly, with no pending transaction. |
| Acknowledge a loss | `orcheo workspace acknowledge-loss --reason <text>` | Allowed only while paused with incomplete history, as [backup and restore](#backup-and-restore) describes. Pauses every trigger, because a sender may redeliver a webhook whose run the restore lost, and the new epoch would give it a new request key. |

The Connections console uses the same compact summary for built-in, local and
remote connections: alias, provider or host, status and tool count. Details
discloses the full URL and identifiers with copy controls, sign-in method and
disabled tools. Tools opens the stored catalog; Refresh tools performs the
existing remote listing and retains its change summary and affected published
steps after the cards reload. Required sign-in and token replacement remain
visible. Rename, disconnect and remove are in the actions disclosure and
retain their impact previews and confirmations. Both disclosures expose
their expanded state and support keyboard navigation.

The console groups built-in and configured local connections under **Local servers**.

The connection view projects a direct Stalwart mailbox address only after a
stored subject confirms enrollment. For legacy profiles it resolves the
address from the validated workspace profile; a missing or changed profile
reports unavailable without blocking other cards. Unconfirmed enrollments
report pending. The private subject and credentials are never projected.

#### Removing a connection

Workspace administrators can remove remote connections. Local connections are
host-managed and the workspace API rejects their removal, including previews.
Host administrators use `orcheo servers remove NAME` with direct service
configuration and an administrator token. Built-in connections cannot be
removed. The host command previews the impact and removes the host profile
when no other live connections reference it. `--keep-profile` removes only the
selected workspace connection. Restart services after deleting a profile to
discard their startup snapshots. Server source and historical records remain.

Removing a connection is irreversible and is preceded by a warning: published
revisions that pin the connection stop working, and nothing brings them back.
`POST /connections/{connection}/remove` previews with `dryRun`, returning the
blocked revisions, the triggers on them and an impact digest, and applies with
`acceptImpact` when any revision is blocked. Removing:

- marks the connection removed to fence dispatch and callbacks, deletes its
  aliases, then revokes and deletes stored credentials and pending sign-ins
  outside the workspace transaction. Once cleanup finishes, it deletes the
  connection record and its tool snapshots. Revisions and runs remain readable;
- frees its alias and package name for a new connection. The audit entry retains
  the removed ID and prevents reuse of that ID. A new connection gets a new ID;
- can be retried if the process stops during credential cleanup. Migration
  removes legacy removed records without stored sign-ins. It leaves records
  with credentials for an administrator to finish removing. No provider is
  contacted during migration;
- fails every later use of a pinned step with `CONNECTION_REMOVED`, before
  anything is sent: queued runs, running runs at their next step, new runs,
  resolving from a revision that carries the pin and trigger firings, which
  pause their trigger. A workflow runs again once it is resolved with
  `refresh_steps` against a current connection and published;
- leaves those revisions out of `orcheo runtime check`, which has nothing to
  test for them. `orcheo doctor` still warns about a workflow whose head
  revision is one.

A removed connection can't be enabled, signed in to or renamed, and a
connections file that still lists its ID is refused with `CONNECTION_REMOVED`,
so delete the entry after removing a connection that a file declares.

Cancelling a run needs execute access, not administer access. Listing runs and
workflows needs read access.

The Workspace console separates Users, Service accounts and API keys.
`GET /grants` lists actors, their kind, permissions, email and presence of a
legacy default key. `POST /grants` changes the actor. Omitted values retain
their current values. Creating a service account with `kind: service` needs
no credential. The host command `orcheo grants apply` continues to manage the
default key using `--token-env`. The legacy `tokenAction` values `issue` and
`remove` also operate on that default key.

Administrators can use these API operations to manage independent keys.

| Operation | Behavior |
| --- | --- |
| `GET /api-keys` | List key metadata, effective permissions, last use and revocation state. Never return a token or digest. |
| `POST /api-keys` | Create a named key for an actor with permissions drawn from its grant. Return the new token once. |
| `POST /api-keys/{id}/rotate` | Replace the token, preserve the key ID and scope, and return the new token once. |
| `POST /api-keys/{id}/revoke` | Revoke the key and its associated agent sessions. |

Rotation and revocation end sessions and pending approvals bound to the old
key. Email sessions remain active. Changing an actor's email ends all its
sessions. A change that would remove the last key with effective administer
access is refused with `LAST_ADMINISTRATOR`. Key changes and actor changes
are audited without recording token values. `GET /grants` also reports
whether email sign-in is enabled and which domains may use it.
Last use is advisory and updated at most once per minute. Rotation clears it.

`GET /audit` (`orcheo audit list`) lists recorded administrative actions
newest first with their actor, time and details, filtered by action and paged
like `GET /runs`. Both read a marked snapshot while history is unverified.
The console shows both on its Workspace page.

`orcheo doctor` is a host preflight for manual installation and upgrades.
Run on the service host as the service account with the workspace's
environment file loaded, it checks what the API and worker need before they
start: Linux with systemd and cgroup v2, a bubblewrap sandbox that this user
can create when any local server profile is configured or the bundled browser
is installed, that the browser starts in it, that no registered package hides
behind its name, the profile file when
one is named or a local connection is enabled, the configuration,
that the credential key decrypts every stored sign-in, the production
server's settings, PostgreSQL 17 or later with UTF8 encoding,
fsync and full page writes, the schema version, the workspace and its
history against the state directory and its permissions, that the payload key matches the newest published lock and run
inputs, each server profile's command, artifacts, mounts and export
directories, each enabled connection's approved build and credential, the
API port and which workflow heads can run now. It reads only: it takes no
lock, writes no state, runs no migration and never repairs or pauses
history, so it is safe beside running services. It sends no credential to
whatever holds the port. Each check passes, warns, fails or is skipped; a
failure carries the diagnostic code the services would raise later and a
repair hint, and any failure exits with code `1`.
Broker URL validation is independent of Celery application initialization.
An invalid URL produces a `SERVICE_CONFIGURATION_REQUIRED` broker check and
the remaining checks still run without exposing the URL or credentials.

### Ubuntu deployment commands

Installation records a unique ownership intent before creating the service account
or an exclusive profile registry. The account comment and registry marker allow
recovery to recognize creations interrupted before the ownership record is saved.
The installer creates or verifies the service account before running the read-only
database preflight as that account. The prepared journal survives a failed check.
Configuration and state creation follow a successful check. A prepared retry
with an existing configuration repeats the check using the protected service
environment. Initialization recovery uses the recorded phase and history checks.
The account UID and installation marker are retained together. Account removal
verifies both, along with the expected home and shell, at preview and immediately
before deletion. Older records without this identity cannot authorize removal.
Existing and migrated registries remain shared. Uninstall journals a verified
directory's rename to a sibling before recursive deletion. Resume checks the
sibling's identity and mount status before continuing a partial deletion. State
deletion also checks the remaining top-level entries against the default
workspace's allowed files and directories, including on the journaled sibling.
Missing entries are permitted after partial deletion. Unexpected entries block
removal before further configuration or key deletion.

The version 6 journal records each resource as completed only after deletion
and a sync of its parent directory. On resume, every absent inventoried path
must have a completion record or a verified, journaled rename sibling. A
completed path that reappears also blocks removal. A rename intent can recover
from an interruption after the rename when the sibling still has the recorded
identity. A deleting intent without its sibling cannot establish that deletion
finished, so it blocks further removal. The same applies to a file unlinked
before its completion record was saved. These cases require manual
reconciliation. Configuration and keys remain protected from subsequent removal
when state completion is unverified.

`orcheo-deploy uninstall` inventories the managed default installation without
reading workspace environment files in the helper. It previews
the exact paths and returns a digest. `--confirm DIGEST` recomputes the inventory
and requires the same digest, rejecting changes until a new preview is reviewed.
It stops and disables
the API, worker and Beat before removing verified managed files. A root-only
journal outside the configuration directory records resource identities and
the removal phase; repeating the command with confirmation resumes an
interrupted removal. Resuming the removal phase stops and disables the services
again and verifies their state. Before each stop, the helper rechecks the
effective systemd policy for the units being stopped, including drop-ins,
instance overrides and pending reloads. A missing template with a running
instance blocks automatic removal; an inactive missing template needs no stop.
The helper checks all managed unit names against the confirmed inventory,
including names absent from the preview, and rejects additional loaded or
installed nondefault instances. It repeats these checks on resume and before
removing state or configuration. Newly appearing templates or active instances
without an inventoried template require manual inspection.
Changed paths and mounts block removal for
inspection. File change times protect configuration against edits in place
without reading its contents. The supported legacy helper link is removed
without deleting its checkout.
The state inventory rejects other workspace files and unknown entries. After
explicit confirmation of an unrecorded legacy state path, the same inventory
allows only regular `default.json`, `default.lock`, `default.worker.lock` and
`default.worker-active` files and the `default.exports` directory. Symlinks and
other entry types are rejected for recorded and legacy paths alike. After
stopping managed services, the helper uses a service-account process with the
systemd-provided workspace configuration to read the database workspace IDs.
Only the single default workspace is supported. For a pending install, the
helper verifies the journal's staged release and uses it even before the
active link exists. A read-only database check accepts an empty database or,
after initialization began, the default workspace alone. A missing workspace
table is accepted only in an otherwise empty public schema. A missing state
directory is allowed before initialization; an empty root-owned directory
interrupted before ownership was set is preserved. Before configuration exists,
a prepared install also preserves a preexisting empty root-owned state directory
that is not group or other writable. A pending `.orcheo-next` link is inventoried
only when it points to the verified release in a prepared install or switching
upgrade journal. Custom or newly introduced links block removal. A failed check blocks deletion
and requires manual coordination. The read-only database check repeats after
each stop, including resume. Configuration and executable releases are retained
until state removal finishes. Finalization checks again while configuration is
available and removes it before executable releases. After configuration is gone,
only non-state resources remain and the helper verifies units are stopped.
The service-account check compares the configured state path to the confirmed
path and returns only a match result, never the environment. It applies to
recorded and legacy installations and staged installs, including when a state
directory has been renamed for deletion. The confirmed path is retained in
the journal and checked again on resume before keys are removed. Version 6
journals record this path and resource completion; older journals require
manual inspection.
New installs record the state directory, whether the installer created the
service account, and the identity of an exclusively created TOML profile registry.
Uninstall requires the operator to specify the active state path; it must
match the recorded path when present. Since the helper never reads workspace
environment files, a moved directory must be verified and the record updated
before removal. Older installs require an explicit path to remove state.
Only a recorded, unchanged, explicitly exclusive profile file is normally eligible for
removal. Migrated registries, legacy JSON and older ambiguous ownership records
are preserved. Managed source registration records the installation identity in
each sealed release when the installer owns the registry. The optional
`--delete-server-release PATH` selects a release with that provenance. The helper
checks root control, the marker, registry ownership and references to other
profiles or unselected releases. It may remove the owned registry when all its
entries reference selected releases. The operator must also attest that no
other database or registry uses the selected releases. Unmarked releases and
shared or ambiguous registries require manual inspection. Account and backup removal are separate
opt-ins. Databases, roles, shared packages, source checkouts and unrecognized
resources remain untouched. Version 6 removal journals are required for resume;
older journals require manual inspection.

The deployment helper prepares a single default workspace on Ubuntu 24.04.
The standalone `deploy/orcheo-deploy.py` exposes the commands before
Orcheo is installed. An operator can run it from the deployment checkout with
sudo and isolated system Python. The checkout and its imported modules execute
as root, so the operator must trust the checkout. Privileged commands also
accept the root-owned installed helper snapshot. The application environment
cannot run privileged deployment commands. The helper installs
the PostgreSQL client, Redis, system
dependencies and a locked Python environment. The operator supplies a
PostgreSQL session URL at a hidden prompt. An embedded password is separated
into `PGPASSWORD`; when absent, the installer prompts for it. Supabase hosts
default to a bundled public CA installed under `/opt/orcheo-tools` for TLS
verification. An explicit `sslrootcert` overrides this path. Other remote
connections use the system CA by default. The installer generates the payload key,
credential key and operator token in the protected workspace configuration.
The installer prompts for the browser-facing public origin unless
`--public-url` is supplied. The development launcher prompts for
`ORCHEO_PUBLIC_URL` when it is unset in an interactive session and saves
it to the selected environment file. Both use the API's origin validation
and allow HTTP only on loopback.
The installer initializes the workspace and installs the systemd units.
Before staging a release, a new installation checks Bubblewrap as the service
account. A failed check reports the host policy issue for the operator to fix.
New installations create a protected TOML profile registry and set
`ORCHEO_PROFILES` to `/etc/orcheo/profiles.toml` in the service environment.
Host CLI discovery uses the same canonical path, falling back to
`/etc/orcheo/profiles.json` only when the TOML file is absent.
The API, worker and Beat use the same discovery when no development registry
is selected. `ORCHEO_PROFILES` always wins, including when it names a JSON file or a
missing file. Both formats remain readable and writable for host registration.
TOML registration requires separate profile tables; layouts that cannot be
extended safely are rejected before installation or discovery. A configured
service URL or host environment prevents implicit checkout registry selection.
Doctor uses the same system registry discovery. Server discovery with
`--development` selects the current directory's checkout registry, then the
module checkout's registry, before the system registry. Doctor preserves
registry access hints when reporting an inaccessible file or directory.
`orcheo profiles migrate SOURCE DESTINATION` creates a new private TOML copy
without changing the source or replacing an existing destination. Conversion
preserves additional top-level settings and refuses values TOML cannot represent.
Operators must set service ownership and permissions and explicitly switch the
service configuration after reviewing the copy. Existing configured registries
are preserved. A legacy JSON registry can be read explicitly, and initialization
copies its profiles into TOML when no TOML registry exists.
The installed helper snapshot includes its standard library modules. An
explicit invocation from the deployment checkout can refresh the snapshot
during installation or upgrade, retaining the previous snapshot for recovery.
Successful installation and upgrade ensure a root-managed
`/usr/local/bin/orcheo` symlink points through `/opt/orcheo` to the active
virtual environment. The helper checks the destination directory and refuses
to replace a custom command before deployment.
Before creating configuration or state it checks database connectivity,
the absence of an existing workspace schema. It
records a protected journal before publishing the configuration atomically.
An interrupted install resumes with the same keys. After an uncertain init
reply, it compares the database head, state head and operator grant without
writing either store. Matching records permit continuation; two empty stores
permit retry; any other outcome requires operator recovery.

`orcheo-deploy upgrade` fetches the source checkout's `origin/main` as the
deployment user and stages a release under `/opt`. It verifies a database
backup before pausing the default workspace, stopping its services, switching
the release link and applying migrations. It starts the API, runs compatibility
and host checks, then resumes execution and starts the worker and scheduler.
The previous release and backup remain available. A failed upgrade after
pausing leaves execution paused for operator recovery. Migrations have no
automatic reverse operation.

Before pausing, the helper durably records the sealed release, previous
release and verified backup in a root-only upgrade journal. A pending journal
blocks ordinary upgrades. `upgrade --resume` continues the recorded release
without fetching or backing up again; it validates the release and repeats
interrupted steps from its checkpoints. Once the API is ready, operators can
bind legacy local credentials through the console while execution is paused.
Resume pauses again and stops background services before checking runtime
compatibility and doctor. Only passing checks permit execution to resume and
the worker and Beat to start. The journal is removed after services are active.

The helper builds as the deployment user, then copies the build to new root
owned files before marking it complete. It validates ownership, permissions,
links and the revision marker before reusing a release. An incomplete or
unprotected build is left in place and a new release is built. Unit contents
are checked against a policy embedded in the trusted helper before installation.
The copy defers links until the directory walk finishes and rejects conflicts
when the build changes during the walk. Status uses the system systemctl with
a restricted environment even before the privileged helper checks run.
The helper rejects effective instance overrides, drop-ins and pending reloads.
It checks the systemd manager and the unit search paths before installing
packages or staging a release, including global drop-ins for absent templates.
The diagnostic identifies the unit and conflicting paths without reading their
contents. The helper repeats verification against the staged units before
switching. Package setup, PostgreSQL repository and client installation, uv
bootstrap, locked dependency sync and Chromium installation report fixed progress
messages on stderr, with a heartbeat every 30 seconds while a command runs; stdout
contains the final JSON envelope. A successful install returns console access
and secure token retrieval instructions without returning credentials.
The helper snapshot uses isolated system Python and is never updated from a
fetched release during routine upgrades. Updating it requires invoking the
reviewed checkout's deployment script directly. Releases retain the legacy `data_directory_device` and
`check_state_volume` call signatures for installed snapshots. The former returns
the legacy no-separation sentinel without inspecting the database host; the
latter checks directory access and permissions and accepts the legacy device arguments. Database
and history verification remain separate read-only checks before upgrade. Database backup
code runs as the service account; the helper installs the Ubuntu Chromium
packages through apt without executing staged Python as root. The helper uses
the shared uv installation under /opt rather than a root user's PATH.

The commands support one default workspace and the supplied systemd units on
Ubuntu 24.04. Upgrades preserve the existing environment file and keys.
The helper discovers the Orcheo Git checkout from the current directory or
the deployment script. Upgrades prefer the saved checkout. An explicit
`--source` overrides either choice. The installer defaults to
`/var/lib/orcheo-state/workspace`, which can be changed with `--state-dir`.
This directory holds the history head and workspace lock files. The installer
creates the parent under root controlled directories and gives the service
account exclusive write access to the state directory. Doctor requires an
absolute, existing directory writable by the service account and rejects group
or other write access. The installer rejects relative state paths before
resolving them, and upgrade preflight rejects unsafe permissions before pausing
the workspace. State may share the system or application filesystem; local
PostgreSQL and hosted Supabase are supported. Upgrades preserve the configured
path, keys and history. Operators must protect state and database backups
against their shared failure domain and verify history during recovery.
`orcheo-deploy status` reports the release and service states.
`orcheo-deploy doctor` runs the host checks with the protected workspace
environment. `orcheo workspace status` reports the authenticated workspace's
pause and history verification state.

`DEPLOY_FAILED` is a CLI diagnostic. Its `step` identifies the failed
operation without including command output or credentials. Database preflight
adds a `reason` selected from fixed categories for connection, TLS,
authentication, permissions, an existing workspace table or process failure.
Raw driver errors never leave the preflight process. A failed staging
operation can leave a release directory for inspection. A previous installation
directory is retained under `/opt/orcheo-before-<timestamp>` when adopting it.
The deployment lock
prevents concurrent installs and upgrades on the same host.

## Turning an MCP tool into a node

A local server's tools become nodes through curation, below. A remote
server's tools become nodes directly from the list the server publishes, as
[remote servers](#remote-servers) describes.

The hosted GitHub OAuth connection can add `triage_list_pull_requests`,
`triage_get_checks` and `triage_get_reviews` to its generated package.
All three aliases require the expected schemas and a true read-only hint on
both `list_pull_requests` and `pull_request_read`. If either hint is missing
or false, the aliases are omitted and the upstream tool retains its normal
write classification.
Dispatch also checks the live read-only hint for aliases in older stored
snapshots, before sending a call.
The latter two call `pull_request_read` with fixed
`get_check_runs` and `get_reviews` methods. The checks read also calls
`get_status` and uses its combined state, since the returned status list can
be truncated. The adapter collects up to 100 pages of 100 results and rejects
duplicate IDs, changing check counts, incomplete checks and mismatched
commit SHAs. Each additional live request repeats the access and cancellation
checks. The review verdict uses the latest decision per reviewer, excluding
comments and pending reviews. A missing or skipped-only check set does not
count as passing. These verdicts describe observed checks and reviews and do
not certify GitHub's branch protection rules.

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
   the change requires a new reviewed workflow revision. A new server build
   with unchanged contracts keeps the package version, as described in
   [upgrades and patches](#upgrades-and-patches).
3. **Connect.** An operator maps an alias to an approved server profile,
   restricted environment, credential handle and permitted nodes. Start a
   separate [stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio)
   process per connection per run, with fixed arguments,
   minimal filesystem access and no inherited application secrets. Never
   accept launch commands, endpoints or secret values from workflow fields.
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
settings, such as a local server launched with a fixed toolset. Otherwise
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

### Integrated mailbox tools

Direct Stalwart connections expose the 17 mailbox operations through Orcheo MCP.
Discovery returns operations enabled on at least one current workspace
connection. Calls name the connection ID and are checked again against the
workspace, grant, enabled operation and pinned profile. Reads require read
access. Writes require read and execute access. The two scheduling tools
provide private, owner-scoped listing and cancellation.

For each write, the client requests a preview with a fresh request key.
The server signs the actor, workspace, connection enrollment, operation,
complete arguments, request key, schedule and resolved recipients. The client
reviews the arguments and recipients with the user and supplies the returned
approval unchanged. The provider checks the recipients again at dispatch,
including recipients derived from replies, drafts and invitations. The
workflow worker binds literal To, Cc and Bcc addresses from the reviewed plan
to each dispatch and rejects dynamic recipient expressions. Reply, draft-send
and invitation response operations derive addresses from mailbox content and
are withheld in workflows; use the direct tool preview to approve those
recipients. The shared
connection fence protects dispatch against disconnect. Claims commit before
provider I/O and store encrypted results. Interrupted claims remain unknown and
are never sent again automatically. A repeated key with different arguments
conflicts.

A scheduled send uses send_email with a schedule referring to an executable,
reviewed one-off workflow containing exactly the selected send_email call.
The preview verifies the resolved arguments and connection against that
revision. The normal trigger scheduler queues the run. Only the creating actor
can list or cancel these schedules. Cancellation under the workspace lock stops
a pending schedule or cancels a queued run. A running or completed run is
reported as dispatched or unknown and cannot be recalled. Generic trigger edits
and deletion are denied for these managed schedules. Signed cancellation can
optionally remove a closed schedule with `remove: true`; its approval binds
that choice. Removal retains the creator scope for historical runs and events.
Listing and cancellation work locally even when the mail connection is disabled
or removed. MCP advertises listing to readers and cancellation to callers with
read and execute access independently of enabled mailbox connections. The
operations enforce creator scope on the service.
Generic trigger reads,
firing history, run inspection, recipe summaries and events apply the same
creator scope. Generic run cancellation rejects managed sends even for the
creator. Use the signed schedule cancellation operation to cancel them.

Direct mailbox writes acquire a shared workspace execution fence before the
final execution check. The fence spans provider dispatch outside the history
transaction. Pause and resume take the exclusive side before changing workspace
state, so a pause waits for admitted mailbox writes to settle and prevents new
ones until execution resumes. The same fence applies to direct writes in
reviewed workflows. Mailbox reads and previews remain available while paused.

The reviewed workflow path and previously enrolled external adapter connections
remain supported. External adapters must continue enforcing their own binding
and revocation checks. The standalone adapter server, grant administration and
OAuth resource host have been removed from this distribution. Existing external
installations must be migrated explicitly. See the [operator guide](../deploy/stalwart.md).

### Remote servers

The proposed [Supabase persistence contract](supabase-persistence-contract.md)
requires a separately reviewed typed operation with atomic lifecycle and
idempotency checks. The generic remote connector does not enforce this
contract; unrestricted SQL is not a safe write interface. No Supabase write
integration is enabled by this design. ORCH-137 supports the reviewed
Supabase URL options on new connections. Verify the scoped project grant and
required read tools before enabling inspection. The URL options alone do not
establish database permissions.

#### R2 transfer contract investigation

The [R2 transfer investigation](r2-transfer-contract.md) records the public
API evidence, transport limits and proposed bounded destination and integrity
checks. Its synthetic reference model is not a registered tool. A live
integration requires separate verification of binary handling, permissions,
metadata and the source of bytes. Existing remote write approval and unknown
outcome rules continue to apply.

#### External adapter compatibility

The historical [adapter contract](email-adapter-contract.md) describes the
previous external service. Existing remote connections retain their original
binding and credentials. Orcheo verifies the configured origin and mailbox
binding at enrollment and dispatch. External operators remain responsible for
their service and revocation fence. New deployments should enroll direct
Stalwart connections.

Mailbox workflow triggers encrypt fixed inputs and omit them from responses.
Re-pointing a protected trigger requires fresh inputs. Validation diagnostics
omit protected input paths. Authorized run inspection can show explicitly
selected workflow outputs.

#### Stalwart INBOX arrivals

Beat queues an idempotent mail scan on the workspace worker's solo queue.
Each eligible direct connection has a durable lease, retry deadline, UIDVALIDITY
and last UID in `mail_arrival_cursors`. The worker refreshes credentials and
holds the existing connection dispatch fence during read-only IMAP access,
outside the workspace transaction. It selects INBOX and searches bounded UID
ranges without fetching headers or bodies. The first scan and a UIDVALIDITY
change establish a baseline at UIDNEXT minus one. Successful scans insert
metadata-only arrivals and advance the checkpoint in one fenced transaction.
A lease ID and current connection binding prevent stale workers from publishing
after disconnect or replacement. Unique connection, enrollment, UIDVALIDITY and
UID keys deduplicate arrivals. Failures leave the checkpoint unchanged and
retry with bounded backoff. A backlog resumes in bounded batches.
Successful scans retain 15-minute slots anchored to the previous deadline,
skipping missed periods after downtime. Backlog and failure retries use shorter deadlines.

The read-authorized `/mail/arrivals` endpoint and `list_mail_arrivals` MCP
tool page forward using an encrypted workspace and restore-epoch cursor.
Visibility requires the current enabled, signed-in direct connection and its
`search_emails` policy. A subscription to `orcheo://mail/arrivals` receives
resource updates over HTTP or stdio. HTTP uses the shared PostgreSQL notifier
and stdio polls an opaque, visibility-filtered marker. Each subscription keeps
its own initial marker. Clients read from their saved cursor after reconnecting.
Events contain only connection ID, UIDVALIDITY, UID and observation time.

#### Direct Stalwart connections

An administrator enters a Stalwart HTTPS issuer in Connections. New
enrollments use the registered client ID `orcheo`. The session-bound,
single-use sign-in flow uses S256 PKCE, checks the response issuer and requests
the mail and openid scopes. Authenticated UserInfo supplies the primary email
and stable subject. Orcheo holds the exchanged grant encrypted and unusable
until the same administrator confirms the detected address. The connection
then stores the address and a private keyed binding of the issuer and subject.
Subsequent sign-ins must match both, including after disconnect. A reassigned
address requires a new connection and reviewed revision.

New enrollments enable all 17 mailbox operations. Read access is required
for reads and execute access additionally for writes. Direct write previews
bind exact arguments and recipients to the approval; scheduling follows the
same permissions. Generic remote MCP discovery continues to use upstream
catalogs and connection restrictions.

New enrollments discover mail settings after the administrator confirms the
UserInfo address. The issuer is not assumed to be a mail listener. Orcheo
requests Stalwart's Mozilla autoconfig document over verified HTTPS at the
configured issuer's `/mail/config-v1.1.xml`. It does not look up the mailbox
domain. The verified address is the only query parameter; no OAuth credentials
are sent to discovery.
Redirects are not followed. The bounded XML parser accepts secure IMAP and
SMTP settings. It prefers STARTTLS for SMTP and implicit TLS for IMAP when both
secure modes are advertised, and rejects ambiguous settings within the preferred
mode. Stalwart's format
advertises password authentication; Orcheo separately binds the verified
OAuth subject and uses XOAUTH2 over verified TLS.

The administrator can supply workspace and issuer specific
`ORCHEO_STALWART_ENDPOINTS` overrides. An explicit host uses the protocol
defaults (IMAP 993/SSL, SMTP 587/STARTTLS) for omitted fields; port and TLS
overrides without a host apply to discovery. Private destinations require an
explicit host and `allowPrivate`. Every DNS answer is checked at preflight
and again when connecting; sockets connect to the checked address with TLS
verification against the original hostname. Discovery failures leave the
grant unusable. The confirmed endpoints and explicit configuration are pinned
in the connection policy digest; execution does not rediscover them.
Existing issuer enrollments retain their `ORCHEO_STALWART_POLICIES` restrictions
and digest, previous version 2 enrollments retain their original endpoint
defaults and digest, and legacy mailbox profiles retain their configured client IDs,
addresses and permissions. Migration creates a new connection and reviewed
revisions. Connection cards show the confirmed address or a pending state.

Address comparisons preserve the local part and normalize domain case for both
the detected address and the configured address. Legacy profile values remain
unchanged when computing their policy digest.

The remote credential store serializes refreshes and attempts revocation on
disconnect. Unconfirmed grants remain unusable and are retained encrypted for
revocation if enrollment is abandoned. An unsuccessful revocation is reported
to the administrator.

The worker uses the same mail contracts, recipient checks, signed message
identifiers and bounded IMAP implementation as the adapter. IMAP and SMTP
authenticate using XOAUTH2 over certificate-verified TLS. A shared dispatch
lock fences active calls against disconnect and removal without holding a
workspace transaction during network I/O. Keyed sends and drafts commit a
claim before dispatch and store encrypted results. An interrupted claim is
never replayed. A failed dispatched write remains unknown under the normal
worker outcome rules. Private mail addresses require an explicit operator
opt-in. Existing adapter connections continue to use their original transport
and credentials. See the [operator guide](../deploy/stalwart.md) for setup and
migration.

Signed direct message, attachment and cursor IDs bind the profile digest,
connection ID and persistent random enrollment identity as well as the mailbox
authority. Token refresh preserves the identity. A new connection invalidates
old IDs even if the profile is restored to an earlier value. Keyed claim
fingerprints bind the same generation. Reusing an old key after reenrollment
conflicts rather than returning a previous account's result or sending again.
Legacy IDs and connections without an enrollment identity are rejected.

Direct credentials are marked for sign-in only on an explicit authentication
rejection at the mail handshake. Transport failures and subsequent mail command
errors do not invalidate credentials. A dispatched write still has an unknown
outcome if its result cannot be established.

A remote server skips curation. Its provider runs and changes it, so there
is no build to pin, sandbox or contract-test. The
[requirements](requirements.md#scope-decisions) record the decision to
trust the provider's tool list and hints. What Orcheo keeps is the
fingerprint check before every call and conservative handling of writes,
which turn any provider change into a failed step before a call rather
than a surprise after one.

1. **List.** When a connection is added, signed in again or refreshed, and
   before resolving a remote step, follow every page of `tools/list` with
   the connection's sign-in, restarting if pages repeat or disagree. Store
   the result as an immutable snapshot of the connection's generated
   package: each tool's name, title, description, input schema, optional
   output schema, annotations and fingerprint. The fingerprint hashes the
   canonical name, input schema, output schema and effective read-only
   hint, and nothing else, so a reworded description blocks nothing.
   Descriptions are untrusted text that agents see as data. A schema with a
   `$ref`, `$dynamicRef` or `$recursiveRef` that leaves the schema makes the
   listing invalid. What `const`, `default`, `enum` and `examples` hold is a
   value, not a schema, so a `$ref` there is kept as written. Orcheo never
   retrieves a reference, for any schema it checks a value against: one that
   doesn't resolve within the schema accepts nothing. A schema is inlined
   only while the result stays within 2 MiB, counting every key and value
   once for each copy, so what many `$ref`s share can't be copied for free.
   A copy that is dropped costs as much to make as one that is kept, so
   beyond four times their own size the schemas of one listing also share
   8 MiB between them.
   Past that, the package keeps only the argument names, and of an output
   schema its `type`, and the live schema still checks each call. The inlined copy checks literals as a workflow
   compiles and results as they arrive, so a part it can't keep may make it
   accept more, never refuse more. A `$ref` and the keywords beside it both
   apply, and the copy loses neither: the target's keywords stay where they
   are, and one beside the `$ref` that would change what one of them means,
   or what it means itself, goes in a schema of its own under `allOf`.
   Before 2019-09 nothing beside a `$ref` applies, so the copy leaves it
   out, though what it names is still an argument. A recursive reference, one that names no
   definition, a `$dynamicRef` or a `$recursiveRef` becomes `{}`, and where
   accepting more could fail a value, as under `oneOf`, `not`, `if` or
   `maxContains`, or beside `unevaluatedProperties` or `unevaluatedItems`,
   that keyword is relaxed. A tool's arguments are those its input schema
   declares or requires: among its own keywords, beside a `$ref`, or in the
   schemas that `allOf`, `anyOf`, `oneOf`, `if`, `then`, `else` or
   `dependentSchemas` compose. A name declared only for some values, or
   differently in two places, is checked by the whole schema, not on its own.
   A listing whose tools, or whose generated package, exceed 8 MiB is refused
   with `MCP_TOOL_LIST_LIMIT`. Values are checked in the dialect the schema
   declares in `$schema`, 2020-12 by default.
2. **Classify.** A tool whose `readOnlyHint` is `true` is a read. Every
   other tool is a write, which matches the protocol's default of `false`
   for an absent hint. No reply from a remote write is known to guarantee
   that nothing was written, so every error after dispatch leaves the
   outcome `unknown`. Every listed tool is allowed until an administrator
   disables it, which issues a new policy version, as for local connections.
   A tool that appears after the connection was added is allowed too.
3. **Decode.** Check arguments against the input schema at compilation and
   again before dispatch, before the workspace lock is taken. A server can
   write a small schema that takes hours to check against, so checking a
   value against a remote tool's schema has
   [limits](#serving-the-public-internet), at compilation, on fixtures, before
   dispatch, where the run's remaining time also bounds it, and on a reply. A
   reply's result is its `structuredContent`, validated against the output schema when
   one is declared. Without structured content, a single text block is the
   result, parsed as JSON when it is valid JSON and kept as a string
   otherwise; several text blocks become a list of strings. Other content
   types are dropped, and a reply without any text becomes `null`. A reply
   that isn't an error therefore always decodes, so a successful write never
   becomes `unknown` because of its shape. Structured content
   that fails a declared output schema records the step as succeeded,
   since the call took effect, and then fails the run. A path into a result
   without an output schema is checked when a later step or the output
   projection reads it, and a missing value fails that step with
   `MISSING_STATE_VALUE` before it sends anything.
4. **Invoke.** Connect over [Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports),
   negotiating the newest revision both sides support: 2026-07-28, or an
   earlier revision from 2025-03-26 on, using one transport session per
   connection per run and closing it at the end. Before every call, compare
   the live tool with the step's pinned fingerprint. With an acknowledged
   2026-07-28 tool-list subscription, verify once per transport session and
   again after any change notification; otherwise re-list before every
   call. A difference, including a removed tool or a changed read-only hint,
   fails the step before sending with `TOOL_CONTRACT_CHANGED`. The access,
   policy and cancellation checks that guard a local call guard a remote
   one the same way, synchronized with the send. Bound each request by the
   connection's timeout, 30 seconds by default, and its reply by the
   payload size limit. The timeout is a deadline for the whole request, from
   connecting to the last byte of the reply, so bytes that keep trickling in
   don't extend it, and no request outlasts the run's deadline. Each of a
   name's addresses that is tried gets an equal share of the time left, so
   one that answers nothing leaves time for the next. Sign-in and
   metadata requests are bounded the same way, and closing a session ends
   its subscription. Refuse sampling, elicitation and roots requests, and
   never advertise those capabilities. A lost reply, a timeout or an error
   after a write is sent leaves its outcome `unknown`.

   The exact Cloudflare endpoint `https://mcp.cloudflare.com/mcp?codemode=false`
   permits HTTP JSON and SSE envelopes up to 10 MiB in either direction.
   Other remote endpoints retain the 2 MiB wire limit. SSE counts framing
   and all events against the same budget. The connection deadline still
   bounds the exchange. This wire allowance does not change the 2 MiB
   application argument, result, input and output limits, or the custom-node
   output limit. It does not establish a working R2 transfer or verify the
   provider's tool schema, binary encoding or permissions.

   A `307` or `308` within the server's origin is followed for the handshake
   and the tool listing, and a `308` moves the session's later ones. A call
   is never sent twice, so it goes where the last of those requests was
   answered, as do the subscription and the session's end, and a redirect in
   answer to the call fails the step with `MCP_REDIRECT_REFUSED`.

   Every 2026-07-28 request repeats in headers its revision and method and,
   for a call, the tool's name. A call also mirrors into an `Mcp-Param-`
   header each argument that the tool's input schema annotates with
   `x-mcp-header`, leaving out one that is null or absent. A value that
   isn't safe as header text is sent base64 encoded. The annotation belongs
   on an integer, string or boolean argument, which may be nullable,
   reached through `properties` alone, and names a header that no other
   annotation of the tool does, ignoring case. A tool annotated otherwise is
   left out of the listing, with a warning in the service's log. An
   annotated integer beyond ±(2^53 − 1) fails the step before sending with
   `MCP_INVALID_ARGUMENT`. A server of an earlier revision refuses the
   `server/discover` that starts a session, and gets `initialize` instead.
   A `400` whose JSON-RPC error is `-32020`, for mismatched headers, comes
   only from a current server, so it fails the request without falling
   back.

The catalog that agents search, `GET /packages`, offers each connection's
latest snapshot; earlier snapshots stay only in the locks that pinned them.
A step pins its tool's fingerprint, not the snapshot, so a refresh that
adds or changes other tools blocks nothing, and a revision keeps running
until a tool it calls changes. An agent adopts a changed tool by resolving
the workflow with a pin refresh, which lists the server's tools again,
updating its fixtures and publishing with the new plan digest. The MCP
server keeps the catalog for at most 30 seconds and reads it again after
every resolve, so `show_node` and `validate_workflow` then describe the
listing the refresh recorded. The
connection's policy version, not its tool snapshot, records what an
administrator restricted.

Workspace snapshots also carry alias bindings and the digests of registered
local manifests. Offline compilation uses the selected alias to choose the
same contract as service resolution, including when a legacy local manifest
shares a version with a bundled one. Explicit digest inspection remains available.

The worker runs the remote client in its own process, so no sandbox
applies to it. The worker needs outbound HTTPS to the servers it calls, and
the API needs it to list tools and to sign in. Tool results can hold
private data, such as email bodies, and are stored and expired like any
other run payload.

### The bundled browser server

Reading web pages is common enough that Orcheo ships the server for it. Every
workspace has a `browser` connection, with the ID `builtin_browser`, that needs
no profile, connections file, curation or build approval: the server and its
dependencies are part of the installation, so the runtime identifier covers
them. The worker starts it as a stdio server for a run that calls it, and it
starts Chromium on the first call. Its connection can't be removed, renamed or
disabled.

Chromium and its system libraries are installed apart from the runtime, so
`orcheo runtime check` starts it when a revision it checks uses the
connection, as `orcheo doctor` does but without loading a page. If Chromium
doesn't start, the check blocks those revisions, sets `browser` in its reply
to the diagnostic code and records the failure. Until a check passes, every run
of a revision that calls the browser is refused with
`CONTRACT_EVIDENCE_REQUIRED`, of one published since too. Approving a server
build doesn't depend on it. Where no check has recorded a result for this
runtime, a run starts without one, and fails with `BROWSER_NOT_INSTALLED` if
there is no Chromium. The check runs in the API's process, so the API's unit
allows for a browser.

The name `browser` is reserved: no new connection or package can take it, and
no other connection can be given it as an alias. A connection that already had
the alias keeps it until renamed or removed. Renaming a local connection with
`connections apply` releases its previous alias in the same transaction. The
built-in one gets the alias back when the legacy connection releases it. The
built-in connection resolves against the bundled manifest. A package `browser`
that an earlier release registered remains available to its local connections,
including when its version matches the bundled one. Browser discovery follows
the current alias owner; a retained local variant remains addressable by digest.
`orcheo doctor` reports a conflicting version with
`PACKAGE_NAME_IN_USE`. Revisions that pinned local contracts remain subject to
the normal runtime check and connection requirements.
A connection to such a package has its contract tests run only for the
revisions that pin it, so `orcheo servers approve` approves no build for it
before there is one.
Contracts are frozen for no package version of the built-in connection, so
what an earlier release froze for such a package doesn't stop the bundled
tools from being published. Publishing also leaves the bundled manifest in the
runtime. It does not insert it into the shared table of registered packages,
where a later runtime could mistake it for a conflicting registration.
The full manifest, including descriptions, contributes to its digest. Catalog
and console displays can use current workflow terminology while the stored
1.1.0 manifest retains its original wording and digest. Changing the manifest
itself requires a new package version.

An earlier release also let a remote connection take the package `browser`.
Its listing is recommended only while the connection has the alias too. Under
another alias, a step that names it is still pinned to its own listing, but the
catalog offers the bundled tools for that package, so `nodes search`,
`nodes show` and offline validation don't find its own. Removing it and adding
it again gives it a package name of its own.

| Node | Arguments | Result for each page |
| --- | --- | --- |
| `read_pages` | `urls`, 1 to 20; optional `wait_for` selector | `title`, visible `text`, `links`, `meta`, `jsonld` and `truncated` |
| `run_script` | `urls`; a literal `script`, one JavaScript expression, normally a function, run in each page; optional `arg` and `wait_for` | `value`, what it returned, as `JSON.stringify` writes it |

The tools are general on purpose: what a site needs is in the workflow, as the
script, not in the server. Both are classified as writes because URLs and
script arguments can carry private run data to public hosts. Each result also
carries `url`,
`ok`, `error`, `detail`, `status` and `final_url`. A page that fails is data,
not a failed call, so one bad address doesn't end a run: `error` is
`invalid_url`, `blocked_address`, `navigation_failed`, `http_<status>`,
`timeout`, `selector_not_found`, `script_failed`, `page_too_large`,
`result_too_large` or `deadline`. A script that returns `NaN` or an infinite
number fails with `script_failed`. In any text, half of a surrogate pair,
which UTF-8 can't carry, becomes U+FFFD. A call loads three pages at once,
gives each 60 seconds and returns what it has after 100. Those 100 include
starting Chromium, which gets 30: a start that takes longer fails the call
with `MCP_TOOL_ERROR`.

Input URLs with userinfo, including an empty username, are rejected as
`invalid_url`. Userinfo is removed from returned URLs, including failed
addresses, final addresses and extracted links. Navigation error details also
remove userinfo from URLs.

A result is about the document that was read, which needn't be the first
answer: a page can move itself on, with a script, a `meta` or header refresh
or a form. The address asked for has to answer with a status under 400. The
server then follows the tab's main frame. It waits up to 5 seconds for the
network to go quiet, then for a `wait_for` selector, then for a navigation
that is under way, up to 10 seconds, after which the page is `timeout`. If the
page has moved meanwhile, the waits start over for where it is now. The server
reads in a JavaScript context that belongs to one document, so nothing from
another can be read in its place, and judges that document: `status` and
`final_url` are its own. A status of 400 or more is `http_<status>`. An
address that couldn't be reached or was refused is `navigation_failed`,
`blocked_address` or `page_too_large`, and a form that posts is one of these,
since no `POST` leaves the browser. A document that no site sent, such as
`about:blank` or a `blob:` one, is `navigation_failed`. If the page moves
while it is being read, `read_pages` judges and reads where it went.
`run_script` never runs a script twice, so there the page fails, with the
destination's error if it has one and else `script_failed`. A page still
moving after five rounds of this is `navigation_failed`.

Two things are read as content and not judged. A page is read once its
network goes quiet, so one that moves itself after a delay is read before it
moves, unless `wait_for` names something that only the destination has. And
what a page's own script does to one document, from rewriting it to changing
its address without loading another, is that page's content, an application's
own "not found" view included.

A page's result is capped at 500 kB and a call's at 1.5 MB, so long pages
can't all come back from one call. A script's value over the page's cap stays
in the page, and the page is `result_too_large`: the script can return less.
`read_pages` has no argument that asks for less, so what it reads is cut to
fit instead. Links go first, then `jsonld`, then `text` and last `meta`, each
keeping as much of its start as fits, and `truncated` is true. The caps bound
what a page hands back, not the memory it can make Chromium use, which only
the worker's memory limit bounds. At that limit the kernel ends one of the
unit's processes. The unit sets `OOMPolicy=continue`, so that systemd doesn't
then stop the whole worker, and a page whose process ends fails alone while
the others are still read. The unit's part hasn't been tried on Linux.

Pages are untrusted, and so are the addresses a workflow passes in. What a page
may send is enforced below its JavaScript, so that a page or a script can't
step around it.

- Each page gets a fresh anonymous context: no cookies, cache or sign-in
  carries between pages or runs.
- Only `GET`, `HEAD` and `OPTIONS` requests leave the browser. The server
  checks every request at Chromium's browser target, which sees those of
  pages, frames and workers, including what a page sends while it closes. A
  speculation rules prefetch alone passes it by, and only ever uses `GET`.
  Images, media and fonts aren't loaded. A site that loads its content with
  `POST` shows only what it renders without one.
- No WebSocket opens, from a page or from a worker. Each document and worker
  gets a content security policy that allows none, and the proxy relays a
  tunnel only if it starts with TLS that offers HTTP/2, which a WebSocket's
  own connection never does. A WebSocket carried over an HTTP/2 connection
  that is already open can't be seen by the proxy, so there the policy alone
  prevents it. Chromium passes the server by for a speculation rules
  prefetch, so a document that one would show is asked for again before any of
  its scripts run. Web bundles and signed exchanges, whose documents bring
  their own headers, are refused.
- Downloads, service workers, shared workers, deferred fetches, QUIC and
  WebRTC's direct UDP are off.
- All traffic goes through a proxy inside the server. It resolves each name
  itself, connects only to a public address on port 80 or 443, trying a
  name's addresses in turn, and so also holds redirects and a page's own
  requests to those addresses. `168.63.129.16`, where Azure serves its
  platform to the machines it runs, is in public space and refused all the
  same. The proxy also refuses site-local and reserved addresses. For IPv4
  mapped, NAT64, 6to4 and Teredo addresses, it checks the embedded IPv4
  destination. It refuses a plain HTTP request other than those three itself.
  An address that can't be reached is `navigation_failed`.
- The server holds each document whole while it adds the policy, so one over
  10 MB fails with `page_too_large`.
- `read_pages` reads the page from a JavaScript world of its own, which shares
  the page's content and none of its code. A script runs in the page's own
  world, where the page can see `arg` and can forge what the script reads.
  Treat both tools' results as untrusted data.

Both tools require the revision's write approval before a run is accepted.
A workflow can put an earlier step's result into an address, which the site
receives. A script given `arg` can send it in a `GET` to any public host,
whatever `urls` says, and so can a hostile page that the script runs in.
Review the addresses, scripts and data sources before approving the write set.
The browser manifest at 1.1.0 and policy version 2 enforce this classification.
Revisions pinned to the earlier built-in policy are blocked. Resolve the
browser steps with a pin refresh, update any explicit version to 1.1.0, and
publish a newly reviewed revision with passing fixtures. Policy refresh alone
cannot authorize a legacy read plan. An administrator can't disable or remove
the built-in connection:
where Chromium was never installed, its runs fail.

Chromium is the headless build that the installed Playwright version drives,
downloaded by `orcheo browser install` into the application's environment.
Unlike other local servers, this one shares the host's network, so a page that
exploits the browser can reach the host's loopback services. Chromium's own
sandbox is on where the host lets it make user namespaces inside bubblewrap's,
and off where Chromium says at startup that the host refuses it, as Ubuntu's
AppArmor rules can; there bubblewrap alone confines the server. No other
failure turns it off: after a timeout or a process that died, the call fails
with `MCP_TOOL_ERROR` and the next one tries with the sandbox again. So a host
that refused it without saying so would have no browser, which `orcheo doctor`
and the runtime check report as `BROWSER_START_FAILED`. `orcheo doctor` starts
Chromium in the sandbox and reports which of these it is.

### First package contracts

Enforce the bundled contract before invoking either a fixture or a live tool.
Live connections can further restrict access.

MVP acceptance used the verified upstream MCP binaries in the Linux sandbox,
authentic public GitHub release data through a route-scoped synthetic-credential
gateway, and a disposable export volume. The project owner accepted this
historical provider verification on 2026-12-18. See the
[release evidence](acceptance.md). GitHub now uses the hosted MCP server.

| Node | Contract | Live connection policy |
| --- | --- | --- |
| `github_oauth.get_latest_release` | Generated from the hosted tool listing. The example uses `owner`, `repo`, `tag_name` and `body`. | Review the provider's read-only hint and the GitHub App's repository access. |
| [Filesystem](https://github.com/modelcontextprotocol/servers/blob/main/src/filesystem/README.md) `write_file` | Require a literal `path` directly under `/exports` and a nonblank `content` string. May overwrite a file. Return text confirmation. | Allow only approved extensions. Mount only the dedicated export volume as writable. Launch with fixed directories that client roots cannot replace. |

Existing local GitHub pins remain readable in their stored locks. They cannot
dispatch. Resolve the updated workflow against a hosted connection and publish
a new revision with new fixtures and write approval. The operator guide covers
repointing triggers.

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

### Declaring triggers with workflows

The workflow compiler collects standalone `schedule(name, ...)` and
`webhook(name, ...)` calls at module scope, including after the root compile
assignment. Names are unique within a workflow. Arguments are JSON literals.
The compiler validates schedule settings and fixed inputs, and checks that
webhook mappings name workflow inputs. Mapped values are checked at delivery
time. `from_payload` maps input names to JSON pointers and cannot overlap
with fixed inputs. Select only the fields needed by the workflow.
An optional `delivery_header="X-Delivery-ID"` identifies a delivery. Declared
webhooks accept only this header name to avoid recording credential headers.
Without a header value, the raw body digest is used for deduplication. Senders
should reuse the identifier on retries and generate a new one for each event.
An optional `rate_limit={"requests": 20, "window_seconds": 60}` limits new
runs for this webhook. It is included in the reviewed declaration and applied
when activated or promoted; omitted limits leave existing behavior unchanged.

Declarations are included in the signed plan and its digest. Publishing
leaves live triggers unchanged. An actor with execute access activates a
declaration against a published revision with that revision's write approval.
The live record retains the declaration name. Promoting it to another revision
uses the new approval and configuration, preserves its ID and active or paused
state, and makes the promoting actor its owner. A name cannot change kind
during promotion. Removed declarations remain live until explicitly paused or
deleted. A workflow can have several named declarations.

An activated webhook declaration also has a predictable path
`/hooks/<recipe>/<declaration>`, scoped to the current workspace. Shared
workspaces prepend `/w/<workspace>`. The trigger view exposes this as
`webhook.namedPath` and retains `webhook.path` for the ID-based URL. Both
paths deliver to the same trigger and use the same authentication and
deduplication records. The named path resolves only activated declarations;
publishing alone does not make it live. Pausing retains the name and refuses
delivery. Promotion keeps the name and ID. Deleting the trigger releases
the name, so activating the same declaration again can route existing senders
to the new trigger. Disable or update senders before reusing a name.

Declared webhooks authenticate deliveries with a workspace API key carrying
execute permission. The key authenticates the sender and can invoke any known
workspace webhook URL. The run acts as the trigger owner with the stored
revision approval. Key revocation and permission changes take effect on the
next delivery. The raw body is not stored with the run. Existing webhooks
using HMAC or a dedicated bearer secret remain supported.

Activate with `POST /triggers` using `recipe`, `revision`, `declaration` and,
for writes, `approval`. Promote with `POST /triggers/{id}/promote` using
`revision`, `expectedRevision` and the target revision's `approval`.
The expected revision guards against concurrent promotions.

### Schedules and webhooks

A trigger starts runs of one revision without a person submitting them.
It exists so that a reviewed workflow keeps working unattended, so it carries
the same authorization a manual run does and pauses instead of repeating a
failure.

- **One revision.** A trigger names a workflow, one of its revisions, fixed
  inputs and the write approval that the revision's preview reports, which
  authorizes exactly the revision's write set. Publishing a new revision
  never moves it. Pointing it at another revision takes that revision's
  approval, as a manual run would, so no write ever runs under an approval
  that someone didn't obtain for its exact revision.
- **Owner.** The actor who creates a trigger, or last points it at a
  revision, changes its inputs, schedule or webhook mapping, or rotates its
  webhook secret, owns it, so whoever knows a new secret can't start runs as
  someone else. Each firing acts as the owner and checks the owner's current
  execute access when it submits the run, and the worker checks it again when
  it claims the run.
- **Schedule.** A calendar schedule has a local ISO `dtstart` without an
  offset, an IANA `timezone`, and an optional `rrule`. Without a rule it
  fires once. The stored `next` is an ISO UTC instant or null when exhausted.
  A past one-off is exhausted. DTSTART must match the rule. The shared
  `orcheo.calendar.CalendarSchedule.from_config` validates the schedule and
  `next_after` takes an aware instant and returns the first strictly later
  UTC instant, or None when exhausted. The original DTSTART anchors every
  evaluation. The supported RFC 5545 fields are FREQ (DAILY, WEEKLY, MONTHLY,
  YEARLY), INTERVAL (1–366), BYDAY, BYMONTHDAY, BYMONTH, BYSETPOS, WKST,
  COUNT (1–10,000) and UNTIL (inclusive UTC date-time). COUNT and UNTIL are
  mutually exclusive. Ordinal BYDAY is supported for MONTHLY and YEARLY.
  Invalid dates and nonexistent local times are skipped without consuming
  COUNT. A repeated local time fires at its first occurrence. Evaluation
  stops with `INVALID_SCHEDULE` at 100 years from DTSTART if the rule has
  not exhausted. When finding the successor to a stored due time reaches this
  limit, the scheduler handles that firing under the usual rules, then pauses
  the trigger with `INVALID_SCHEDULE` and clears `next`. If the firing queued
  a run, the trigger records its ID as `drainRun`. Publication and claiming
  permit that run alone while the trigger is paused for this reason. An
  explicit pause revokes the permission, and resuming or canceling the queued
  run clears it. Beat's publication deadline uses the same eligibility rule,
  so an isolated drain run wakes publication after a restart. Frequency and
  evaluation bounds protect the scheduler.
  The evaluator uses dateutil to advance unfiltered calendar periods and
  selects dates within each period with bounded calendar arithmetic.
  For WEEKLY rules, the first period begins on DTSTART before BYSETPOS
  selects positions. Later periods use full weeks aligned to WKST.
- **Legacy cron.** Existing five-field cron schedules continue to work with
  their original Vixie day matching and timezone behavior. A caller may
  request `{"schedule":{"migrateCron":true}}` on PATCH to convert a compatible
  schedule, preserving its pending UTC due time. Conversion supports a single
  minute and hour, unrestricted month, and daily, weekday or single
  day-of-month patterns. Other expressions remain on cron. Conversion is
  explicit so existing clients retain their original representation.
  When both cron day fields are restricted, either may match, and otherwise
  both must, as in Vixie cron. A field starting with `*` is unrestricted.
- **Dispatch.** A firing is skipped while the trigger's previous run is
  unfinished, while execution is paused or history unverified, or while the
  service is down. The shared Celery scheduler wakes at the next due time or
  after a committed schedule change and rescans at bounded intervals. A firing
  found more than a minute after its due time is recorded as missed. Missed
  firings are never made up. Resuming a paused schedule starts from the next
  due time after now. The UTC due time identifies each occurrence across restarts.
- **Webhook.** `POST /hooks/{trigger_id}` accepts a JSON delivery verified
  by the trigger's scheme: a workspace API key with execute permission,
  or, for existing webhooks, an HMAC-SHA256 of the raw body in a named header,
  with an optional prefix such as GitHub's `sha256=`, or the secret as a
  bearer token. Comparison is constant-time. Inputs come from JSON pointers
  into the delivery, such as `/repository/name`, merged with the fixed
  inputs, and must satisfy the workflow's input schema. An HMAC or bearer
  webhook may set equality conditions, such as `/action` equal to
  `"published"`, to select which deliveries run; others are acknowledged
  with `202` and recorded as not matching. A webhook that takes a workspace
  API key sets none. A delivery ID is read from a named header, such as
  `X-GitHub-Delivery`, or else taken as the digest of the body, and starts at
  most one run. Each accepted delivery queues its own run, up to ten
  unfinished runs per trigger, after which the API answers `429`. While
  execution is paused, history is unverified or no
  [schema check](#serving-the-public-internet) can start, the API answers
  `503`, so the sender retries later. A started run or a non-matching delivery answers
  `202`, a repeated delivery `200` with its first outcome, a missing field
  or invalid input `422`, a body that isn't JSON `400`, a failed
  verification `401` and an unknown trigger `404`. The answer names the
  outcome, any code and the run, never the inputs.
- **Rate limit.** A webhook may set `rateLimit` to
  `{"requests":20,"windowSeconds":60}` (1–100,000 runs, 1–86,400 seconds).
  The rolling window is per workspace and trigger, shared by both URL forms and
  all API instances. Under the workspace write lock, the API counts started
  firings in the database using the database clock, then queues and records the
  run in the same transaction. Completed and cancelled runs still count until
  their firing ages out. Retries of started deliveries return the original
  run without consuming a slot. Invalid, nonmatching, paused and refused
  deliveries do not consume slots. At capacity the API records
  `WEBHOOK_RATE_LIMITED`, answers `429` with `Retry-After` in seconds and does
  not queue a run; the same delivery can be retried. The separate queue limit
  still applies. Editing or promoting a trigger retains its recent history;
  removing the limit disables the check. No configured limit means unlimited
  starts subject to the queue limit.
- **Request keys.** A firing submits through the same path as `POST /runs`
  with a key the service derives from the restore epoch and the trigger ID
  with either the scheduled time or the delivery ID. A scheduler restart or
  a repeated delivery therefore finds the existing run instead of starting
  another.
- **Pause.** A trigger pauses itself, and the transaction records a
  `trigger.paused` event with the reason, when one of its runs of its
  current revision fails, other than a former owner's that fails with
  `ACCESS_REVOKED`, when any of its runs ends `unknown`, when a firing
  finds its revision not executable, when its owner lacks execute access,
  when its next due time can't be worked out, such as for a time zone the
  host no longer has (`INVALID_SCHEDULE`), which leaves other schedules
  firing, and when a loss is acknowledged. After a schedule evaluation fails,
  the scheduler locks and reloads the trigger before pausing. It leaves changed
  or inactive triggers alone and checks the current due schedule again. Only a
  still-invalid schedule is paused and emits the event. Pausing by hand records no event.
  A run that a person cancels doesn't pause it. Pausing stops a broken workflow
  from failing on every firing, and it keeps a write whose outcome is unknown
  from being repeated before someone reconciles it. Resuming, and pointing
  the trigger at another revision, which also resumes it, need execute
  access.
- **Queued runs.** While a trigger is paused, its runs that are still queued
  wait: the worker passes over them and claims the runs behind them. They
  count toward the trigger's unfinished runs and start once it is resumed or
  pointed at another revision, each with the revision and approval it was
  accepted with, so whoever resumes it cancels first those that shouldn't
  run. Each also keeps the owner it was accepted from, so a former owner's
  who has since lost execute access fails with `ACCESS_REVOKED` without
  pausing the trigger again. A run already running finishes. Deleting a trigger cancels its queued
  runs with `TRIGGER_DELETED` and keeps its other runs.
- **Secrets.** Orcheo generates a webhook secret, encrypts it with the
  credential key and shows it once in the console when a person creates
  the trigger or rotates the secret. An API caller may instead supply a secret
  it generated. The MCP server never returns a secret, so agents create only schedules, and can list, pause,
  resume, re-point and delete any trigger.

Celery Beat runs the scheduler, holding the same PostgreSQL advisory lock
used by the former API scheduler so that only one instance fires. The API
does not schedule firings. Beat listens before scanning and rescans after
reconnection, with a bounded fallback when notifications are lost. Firings
and trigger changes are workspace
mutations under the fenced history. A firing record holds the trigger, the
due time or delivery ID, and the run it started or the reason it started
none; records are kept 30 days.

Webhook inputs come from whoever can make the sender emit a delivery, such
as anyone able to publish a release in the repository, and the stored
approval covers whatever values arrive. Take destinations and other
consequential arguments from fixed inputs or workflow literals, and map only
fields that select what the workflow reads. **Preview delivery** in the
console (`POST /triggers/{id}/map`) shows the inputs and condition results a sample delivery would
produce, without starting a run. Protected inputs and their validation paths
are withheld from the preview.

### Persisted state

Every private table carries `workspace_id`. Use composite keys and foreign
keys that include it, including those between a run and its revision. An
explicit workspace context is required for every repository operation.
Public, immutable package manifests can be shared. A remote server's tool
listings are private to its workspace and are never stored with them.
Use never-reused identifiers for revisions, runs, connections and policy
versions, including after an acknowledged loss. The example IDs in these
documents stand for actual identifiers returned by the service.

| Record | Data and invariants |
| --- | --- |
| Connection | Stable connection ID, server profile and approved build, grant, secret handle, policy version and enabled state. An active alias names one connection in the workspace. Credential rotation preserves the connection ID. Changing reviewed connection restrictions requires a new, never-reused policy version for that connection. Retargeting points the alias at another connection ID. Retain the old connection record for referenced revisions. A remote connection holds its URL, package name and sign-in state instead of a server profile and build, and its disabled tools are its policy. Its package belongs to it alone, so its alias isn't retargeted: moving to another server means adding that server and resolving the workflow against its tools. `connections apply` refuses to give a local connection a remote connection's alias or package name. Removal deletes the connection record and tool snapshots after credential cleanup. The audit entry prevents reuse of the removed ID. |
| Remote tool snapshot | Connection ID, never-reused snapshot ID, time and each listed tool's name, schemas, annotations and fingerprint. Immutable. The newest is the connection's generated package; retain older ones while a revision's lock refers to them. |
| Sign-in | Connection ID, kind (OAuth or static token), encrypted tokens, expiry, OAuth client registration and authorization server, and the time of the last refresh or failure. Kept outside the fenced history and never returned by any operation. |
| Event | Workspace ID, restore epoch, never-reused sequence number, time, kind, workflow, revision and run IDs, any trigger ID, final state or pause reason, and any failed step and safe diagnostic code. Inserted in the transaction that records the run's final state or the trigger's pause, and deleted after 30 days. |
| Trigger | ID, workflow, revision, write approval and write set, owner, kind, fixed inputs, active or paused with reason, and either a calendar or legacy cron schedule with timezone and next due time, or a verification scheme, header names, encrypted secret, delivery ID header, input pointers, conditions and queue limit. |
| Firing | Trigger ID, due time or delivery ID, receipt time, and the run started or the reason none was: skipped, not matching, rejected input, refused or paused. Unique per trigger and due time or delivery ID, so re-pointing a trigger or changing its owner cannot start a second run for the same delivery. Kept 30 days. |
| Workflow and revisions | Head pointer plus immutable source and source digest, compiled IR and plan digest, parent revision, compiler and backend versions, tool selector resolutions indexed by step path, retained package manifests and digests, each step's connection ID and policy version, safe connection summaries, stored fixtures with their inputs, author and time. Compatibility evidence records the tested runtime and server build combinations. |
| Run | ID, revision, write approval, actor, any trigger and firing, request key and the restore epoch in which it was accepted, payload digest, authorized write set, protected inputs and named results, runtime ID and server builds used, state and timestamps. |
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

Advance the workflow head and insert a revision in one transaction using the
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
Hash the workflow ID, revision ID, canonical inputs, sorted write set and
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
  For revisions with fixtures, test against the stored plan and pins and record passing fixture evidence
  for the revision, runtime ID and exact mapping of its pinned connections
  to selected server profile and build digests. A runtime change
  affects all such revisions. A server-build change affects revisions
  using that profile. Postpone activation, or accept that revisions whose
  fixtures fail stay blocked until their checks pass or they are
  republished. Activate the tested runtime and builds while execution is
  paused and the old worker group has stopped.
- Submission and claiming both require passing contract evidence and, when
  fixtures were supplied, passing fixture evidence for the active runtime and builds, with the two exceptions for
  remote and bundled servers below. Publication remains an
  offline fixture check when fixtures are supplied and records the revision's first
  fixture evidence for the tested combination. It can reuse passing
  package contract evidence already recorded for that combination. A
  revision without the required evidence, such as one the upgrade check
  skipped, stays blocked until the missing checks pass. Its runs queued
  before the change fail at claim without a call. Re-enabling a connection
  therefore cannot expose an untested combination. Recheck the evidence
  at activation and before dispatch. Runtime fingerprint checks still
  block any contract drift.
- A check records and activates nothing, and fails with
  `COMPATIBILITY_CONTEXT_CHANGED`, if what it read changed while it ran: a
  revision was published, a connection or a recommended package version
  changed, execution was resumed, even if paused again, or a loss was
  acknowledged. Other history, such as the firings and webhook deliveries
  refused while execution is paused, doesn't disturb it, so triggers can stay
  as they are during an upgrade. A check that finds too many schema checks
  already running fails with `SERVICE_BUSY` and records nothing.
- A compatible new server build can serve the existing package version
  without changing its pins or policy version.
- A remote server has no build, so no upgrade, approval or compatibility
  check calls one. For steps that use remote connections, supplied fixtures
  require evidence for the active runtime, and the fingerprint
  check before every call catches provider changes at run time. A runtime
  upgrade reruns the stored fixtures of every revision, including those
  using remote connections. Where no local contract is there to test, as in
  a workspace with only remote connections, the check reports that the
  contract tests passed; a server build is still approved only after at
  least one passed.
- The [bundled browser server](#the-bundled-browser-server) has no build
  either. A check starts it instead of testing one. Supplied fixtures need
  evidence, and a failed browser start check blocks revisions using it.
- Before resuming after an upgrade, `orcheo doctor` reports a connection
  whose installed server artifacts differ from its approved build as
  `SERVER_BUILD_MISMATCH`, and lists the workflow heads still missing
  evidence for the installed runtime and builds.
- A connection policy change blocks revisions pinned to the previous policy
  version. Its dry run lists the workflow heads and revisions it would block,
  and applying it requires that list's impact digest, as
  [administration](#administration) describes. To restore a blocked
  revision, resolve its source with `--refresh-policies`, review the new
  digest and publish it. Rolling back to an earlier revision after such a
  change means republishing its source on the current head the same way.
- `orcheo migrate` moves the database schema forward and has no reverse.
  `orcheo doctor` reports a database that needs it as
  `SCHEMA_MIGRATION_REQUIRED`, and one a newer build migrated as
  `SCHEMA_NEWER_THAN_BUILD`. Version 6 only adds to version 5: the digests of
  used refresh tokens, starting from the one each version 5 session kept, and
  the scopes of a narrowed access token. Sessions and agent connections
  survive the upgrade, and a database upgraded from version 5 still serves a
  version 5 build if it has to be rolled back.

### Worker and failure semantics

Manual submissions, schedule firings and verified webhooks create the queued
run and its publication intent in the same fenced transaction. Beat leases
intents, commits the lease, and sends only workspace and run IDs to Redis
through Celery. It retries publication until the run is claimed, including
after a broker outage or a crash after commit. A lost send acknowledgment
can produce duplicate messages. The worker claims the specific queued run
under the history fence; stale, paused or already claimed messages cannot
dispatch it. Paused triggers wait for a later publication after resumption.
Celery acknowledges after processing and never automatically retries an
execution or its external writes. Recovery marks interrupted reservations
unknown for writes and never restarts the run. The database remains
authoritative for run state, approvals and authorization.

The supervised worker uses a single Celery solo consumer while holding the
workspace execution slot and dedicated database session for its lifetime.
The Beat scheduler takes the workspace advisory lock when firing schedules
and reminders. Stop the old API and worker before installing the new build
and starting Beat and the new worker. A bounded backfill recovers queued runs
created before the upgrade.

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
   run in a short transaction, passing over the runs of paused triggers. If the actor's grant, a pinned binding, the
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
| Validation or access fails before dispatch, including at claim | `failed` | Repair the input, grant, binding or workflow, then submit a new run. |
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
uncertain until reconciled with the external system. A call to a remote
MCP server is an HTTPS request from the worker process itself, so the
worker's execution group covers it: once the group is confirmed empty, no
new remote request can start, and one already sent keeps the `unknown`
outcome it had.

Bound step count, payload sizes, subprocess lifetime and call duration in
deployment configuration. Reject excess work with an actionable diagnostic.
Record run and step IDs, durations, outcome codes and counts. Keep raw
provider errors, stderr, headers, arguments and results out of logs. Protect
stored inputs and outputs with encryption at rest and a configured retention
period. Expiring payloads leaves a minimal run record for inspection,
including the request key and payload digest required for deduplication.
A workspace can retain more payloads than the service may hold in memory, so
nothing loads them together: expiry, run lists and a loss acknowledgment leave
them in the database, and expiry takes the workspace lock anew for each small
batch of runs.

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

Every database session turns synchronous commits on and sets 15-second
statement and lock timeouts and UTF8 client encoding, with a statement after
connecting: a connection pooler may silently drop startup options. A pooler
must give each client connection its own server session, as a session-mode
pooler does, since the worker's and scheduler's advisory locks and event
notifications belong to a session. Transaction-mode poolers aren't supported.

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

A state file that is there but can't be read may still hold an intact head,
so the operation fails with `HISTORY_STATE_UNREADABLE` and nothing is
written over the file. Only an absent or malformed file counts as lost
history. If the external state cannot be read or durably updated, do not
attempt an unreserved commit or send a request. If the database commit already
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
unresolved run in the restored data `unknown` with the diagnostic
`HISTORY_LOSS`, pause every active trigger with that code as its reason and
record the new head. The runs that were queued or running get a
`run.finished` event, and the triggers a `trigger.paused` event, carrying
the same code in the new epoch. A run that was already `unknown` keeps
its end time and gains that diagnostic only once. Preserve completed step
records and mark unresolved dispatched writes unknown. Finalize the reserved head
after commit and leave the pause set. If interrupted, a matching pending
head can be finalized as usual. Otherwise remain paused and require an
explicit recovery or renewed loss acknowledgment after confirming all
old mutating sessions have ended. A backup from an earlier epoch or
another transaction history then fails the head check, even at the same
transaction number.

A request key has the form `<restore-epoch>:<random-id>`. Both components
are random identifiers. `GET /workspace/epoch` returns the verified current
epoch, to which the caller adds a fresh random ID. The console does this
itself, and `new_request_key` does it for agents. The caller must save the
full key with the intended submission before sending it. The API requires a
complete key on every submission,
reject bare labels and never replace the epoch inside a key. After recovery,
look up the entire key first, within the actor and workspace scope. If it
matches an existing run, compare the full payload digest and recheck
access. If it matches no run and encodes an earlier epoch, reject it with a
recovery diagnostic, regardless of the client that sent it. A retry from
a fresh client therefore works the same as a retry from the original one. A caller that loses its key must reconcile the
original operation before deliberately creating a new one. Never mint a
replacement key automatically when a request fails or is lost.

## Serving the public internet

People and agents use Orcheo from anywhere, through a public HTTPS address
whose only access control is Orcheo's own sign-in. A TLS reverse proxy
terminates HTTPS and forwards to the API on loopback. The proxy adds no
login of its own, because agents connecting with OAuth could not pass one.

**Production server.** Python's documentation warns that `http.server`,
which the M0–M4 API used, is not meant for production, and it gives every
connection a thread, so long-lived event streams would each hold one. Serve
the API instead as a [Starlette](https://www.starlette.io/) application on
[Uvicorn](https://www.uvicorn.org/), keeping the existing API operation
functions unchanged behind new routing. Synchronous service calls run in a
thread pool sized to the database connection pool. Event streams for
`subscriptions/listen` and `GET /events/stream` are asynchronous and hold
neither a thread nor a database connection while idle; they are fed by one
in-process notifier that listens on a dedicated database connection. A
request that waits, `GET /events` with `wait` or `get_run` and `list_events`
with `wait_seconds` at `/mcp`, does hold a thread, so only half the pool may
wait at once. Beyond that, or beyond one actor's share, it is refused with
`STREAM_LIMIT`, and requests that don't wait are still served. Run a
single Uvicorn process, because authentication rate limits, lock handles and
event fan-out are kept in memory. Webhook run limits use the shared firing
history and workspace write lock. API instances for the same workspace must
share the state volume and its filesystem locks.

**Limits.** Each limit has a documented default and an environment
setting, and `orcheo doctor` reports the values in force. The API refuses to
start when a setting isn't a positive whole number.

| Limit | Where | Setting | Default |
| --- | --- | --- | --- |
| Request body | API; the proxy rejects anything larger first | `ORCHEO_MAX_BODY_BYTES` | 2 MiB, twice that at `/mcp` |
| Reading headers and body | Proxy and API | `ORCHEO_READ_TIMEOUT` | 30 seconds |
| A client taking none of a reply, after which the connection closes | API | `ORCHEO_READ_TIMEOUT` | 30 seconds |
| Idle keep-alive connections | Uvicorn | `ORCHEO_KEEPALIVE_TIMEOUT` | 5 seconds |
| Concurrent connections, beyond which the API answers `503` | Uvicorn | `ORCHEO_MAX_CONNECTIONS` | 200 |
| Open event streams | API, per actor and in total | `ORCHEO_MAX_STREAMS_PER_ACTOR`, `ORCHEO_MAX_STREAMS` | 5 and 100 |
| Requests waiting for events or a run | API, per actor (at most 7) and in total (half the threads) | `ORCHEO_MAX_STREAMS_PER_ACTOR`, `ORCHEO_API_THREADS` | 5 and 16 |
| Lifetime of one event stream, after which the client reconnects with its cursor | API | `ORCHEO_STREAM_LIFETIME` | 1 hour |
| Threads for synchronous operations | API | `ORCHEO_API_THREADS` | 32 |

A body over its limit gets `413`, and the connection closes. A reply that
doesn't wait for its request's body, such as that one or a refused method,
goes out at once. The API then discards the rest of the body for up to
`ORCHEO_KEEPALIVE_TIMEOUT`, so that a client still sending can read the
reply, and closes the connection if the body hasn't all arrived: a body that
nothing reads never holds a connection. Nor does a reply that nobody reads.
While a client's socket takes no more, the API looks every
`ORCHEO_READ_TIMEOUT` whether it has taken anything since, and drops the
connection if it hasn't, so a slow client that keeps reading gets all of its
reply.

**Costly checks.** A remote server writes its tools' schemas and a workflow's
author writes input patterns, and either can be small and take hours or
gigabytes to check a value against. A regular expression can't be interrupted
and holds the interpreter, so such a check runs in a child process that is
killed after five seconds and may use 256 MiB where the host can enforce it,
as Linux can. That covers a schema with a reference, a `pattern`,
`patternProperties`, `uniqueItems` or an `unevaluated` keyword, or one whose
size in bytes times the value's is over 10^8. A check that doesn't finish
fails with `SCHEMA_CHECK_LIMIT`. So does one whose process came within 32 MiB
of the memory limit, whatever it answered: a failed allocation doesn't always
surface as an error, and a check that ran out of memory could otherwise pass a
value that doesn't fit.

- A process runs at most two checks at once. Checks of values that a caller is
  only trying out (`validate_workflow`, `preview_workflow`, `test_workflow`, a
  revision preview and a test delivery) hold at most one of them, so runs,
  deliveries and publications keep the other. Those checks take at most 30
  seconds for one request and wait a second for a place; others wait as long
  as a check may take. Without a place, the request fails with `SERVICE_BUSY`
  and `503`. Nothing is recorded for a webhook delivery, which its sender
  retries, and a due schedule stays due.
- Starting a run, creating or changing a schedule and accepting a delivery
  check the inputs before they take the workspace lock. Pausing or resuming a
  trigger doesn't check them again. The process remembers
  recent verdicts, and one that didn't finish for a minute, so the check made
  again under the lock doesn't repeat the work.

**Proxy.** Terminate TLS with HSTS. Pass `X-Forwarded-For` and
`X-Forwarded-Proto`, cap request bodies and connections per client, and
don't buffer `text/event-stream` responses; the API sets
`X-Accel-Buffering: no` on streams for proxies that honor it. Uvicorn
accepts forwarded headers only from loopback, and `ORCHEO_TRUST_PROXY=1`
makes the API's rate limits use the forwarded address. Serve the API at the
root of its own hostname, and set `ORCHEO_PUBLIC_URL` to that `https://`
origin.

**Public routes.** Without a token, the API serves only the console's
static files, the OAuth discovery metadata at `/.well-known/`, the client
metadata document, `/oauth/register`, `/oauth/authorize`, `/oauth/token`,
`/oauth/revoke`, `GET /auth/options`, `/auth/email/start`, `/auth/email/verify`,
`/auth/refresh`, `/connections/oauth/callback`, `POST /hooks/{trigger_id}`
and `POST /hooks/{recipe}/{declaration}`, which verify webhook credentials.
`/mcp` answers a request
without a token with `401` and its resource metadata. Every other route
requires a token and checks its permissions. Requests for codes, code
checks, client registrations, authorization requests, token exchanges,
failed bearer-token checks and webhook deliveries that fail verification
are limited per client address; denied tokens and failed verifications
together allow 60 per address in five minutes, after which the API answers
`429`. A request refused only because the grant lacks a permission doesn't
count. Anyone can register an OAuth client, so the consent page shows where
the client returns to and warns that a client chooses its own name. It
shows the redirect host of a web URI and only the scheme of a private-use
one, which opens an app and whose host names no website. A redirect URI, registered or presented at `/oauth/authorize`, is refused if
it isn't ASCII, contains a backslash or whitespace, carries a username or
password, or percent-encodes its host, so a browser doesn't read a different
host from the one the page shows. An internationalized domain is written, and
shown, in its punycode form.

The [operator guide](../deploy/README.md) gains a proxy configuration that
meets these rules, and the release acceptance checks them against the
production host.

## From one workspace to shared SaaS

The MVP obtains workspace identity from deployment configuration. Neither
the workflow nor a request body can choose a tenant. Test the same repositories
and service methods with two workspace contexts before shipping the MVP.

For hosted operation keep the workflow and node contracts unchanged. Introduce
the following controls before accepting a second independent customer.

| Boundary | Hosted design |
| --- | --- |
| Identity | Authenticate humans and service accounts. Resolve the requested workspace against membership. Apply viewer, publisher, executor and administrator grants. Recheck on dequeue and before dispatch. |
| Database | Add [PostgreSQL row security](https://www.postgresql.org/docs/current/ddl-rowsecurity.html) with transaction-local workspace context, default deny and a non-owner application role without bypass privileges. Verify context reset on pooled connections. |
| Scheduling | Split API and workers. A dispatcher sees only job routing metadata, leases work under per-workspace quotas and hands out scoped run IDs. Use fencing tokens for state updates. Before enabling replacement dispatch, confirm old execution groups have terminated or use a dispatch mechanism that rejects stale ownership at the tool boundary. Pause dispatch for the affected workspace if neither guarantee is available. Expired leases follow the same uncertain-write rules. |
| Execution | Use isolated runtimes, scoped secret access, restricted egress and tenant-specific volumes. Never share a local server process or a writable mount across tenants. Disable packages lacking a safe hosted profile. |
| Operations | Partition caches, logs, artifacts and usage records by workspace. Audit access and policy changes. Enforce retention and support isolated export, deletion and recovery. Scope the restore pause, history head, pending reservation and loss acknowledgment to each affected workspace. |

The same connection alias can exist in many workspaces. Moving a workflow
requires the receiving workspace to bind its own connections and publish
its own revision. No run history, provider credentials or permissions travel
with the file.

## Celery and Redis foundation

Schema 8 adds `run_publications` and a schedule change notification trigger.
`orcheo migrate --json` reports the installed build's schema version in
`data.schemaVersion` after the migration succeeds.
PostgreSQL remains authoritative for runs, schedules, approvals and history.
The API accepts submissions and verified deliveries. Beat owns schedule
evaluation and publication, and the supervised worker consumes run IDs.

`background.Publications` stores an intent in the same fenced transaction as
run creation. A publisher leases one eligible queued run, commits, then sends
only the workspace and run IDs to Redis. It records the next attempt in a
separate fenced transaction. Failed or uncertain sends retry with bounded
exponential backoff. Successful sends are repeated after 60 seconds while
the run remains queued, covering broker data loss. Expired leases recover
publisher crashes. A completion with an old lease cannot overwrite a newer
one. `reconcile` backfills pre-upgrade queued runs in bounded batches.
Taking a run out of queued removes its intent. Paused triggers wait.
When workspace execution is paused, publication leaves intents untouched and
returns without sending. Beat can still run retention cleanup, and publication
resumes when execution is enabled. Other lease diagnostics propagate to Beat.

`celery_app.create_app` accepts a `run_handler(workspace, run_id)`, a
`schedule_handler(storage, now)` and an optional `next_due(storage)`.
The default handler rejects execution. The supervised worker acquires
the existing execution slot and PostgreSQL ownership lock, checks history,
pause and authorization, and claim the specific queued ID under the fence.
`Worker.claim(run_id)` and `Worker.run_once(run_id)` support that claim
inside `Worker.ownership()`. Duplicate or stale IDs do nothing. Interrupted
running writes retain the existing unknown-outcome recovery rules. The handler
returns no workflow data to Celery.

If the worker starts while execution is paused, it schedules a recovery
control task on its own solo queue. The task retries every 30 seconds until
the owning worker can recover under the execution fence. It runs even when
there are no queued workflows. Duplicate checks are harmless once recovery
has completed. A failed retry publication stops the worker so the supervisor
can restart it with a new check. Recovery never sends a tool request.

Each workspace uses its own deterministic queue, derived from the SHA-256
digest of its workspace ID. Producers route by that ID and each supervised
worker subscribes only to its workspace queue. Workspaces can share a Redis
database without consuming one another's messages. Broker access remains
restricted to trusted service accounts.

The `OrcheoBeat` adapter listens on `orcheo_schedule_changed` before
scanning PostgreSQL. Schedule changes notify at commit with an empty payload.
Each reconnect is followed by a full scan. A bounded wait covers missed
notifications and wakes at the next schedule or publication deadline.
Queued runs, trigger state changes, reminder changes and execution pause
changes notify Beat after commit. Idle scans and backfill run at most every
30 seconds. An overdue schedule that makes no progress waits for a
notification or a bounded retry. The workflow schedule
handler retains the scheduler advisory lock and idempotent firing
transactions. The transport's default app has no schedule handler.

Celery uses JSON, workspace queues, late acknowledgment, rejection on worker
loss, one prefetched task per worker and no result backend. Failed tasks are
acknowledged to avoid poison-message loops. Queued work is retried by the
PostgreSQL publisher. Redis visibility timeout is 7200 seconds. A redelivery
never authorizes replay of a dispatched write.

Beat also queues an ID-only retention task at startup and once per hour.
The supervised worker expires run payloads and prunes events and firings
under the existing history fence. Repeated tasks are safe, including while
execution is paused. Failed publication retries after a bounded delay. If a
maintenance message is lost, the next hourly pass or Beat restart recovers
it. The bounded worker probe is available only
through `orcheo worker --once`; normal workers consume Celery tasks.

The Linux fault and lost-reply drills call `Worker.probe()` with their
dispatch hooks installed. The candidate-upgrade drill starts the supervised
Celery worker through `serve_worker` in synthetic mode. Beat caches its
configured service for the process lifetime, so operators stop and start it
with the other services during profile updates and restoration.

## Scoped event listing adapter

The optional `upsert_listing` adapter is maintained independently in
`orcheo-gathereasy-mcp`. Orcheo launches it as a local stdio MCP server
and applies the usual write review and unknown-outcome rules. The standalone
server uses the official MCP SDK and a separate offline contract entry point.
The worker injects the scoped DSN from a workspace secret as `EVENT_STORE_DSN`.

The adapter calls `orcheo_event_store.upsert_listing(jsonb)` with a
dedicated database login. The SQL derives scope from `session_user`, checks
operator-managed categories and publication permission, and validates the
fixed listing fields before mutation. Source and event ID identify a listing.
Provider-specific reconciliation belongs in a separately authorized
integration. The standalone project owns the SQL, installation guide and
disposable PostgreSQL checks. Operators must verify content rights before
enabling a connection.

## Built-in filesystem and inference MCP servers

Every workspace has `builtin_filesystem` and `builtin_inference` connections
under the `filesystem` and `inference` aliases, unless an existing connection
already owns an alias. Existing connections retain their IDs and can release
the alias by being renamed. Built-in connections cannot be removed or edited
through the local connection configuration. Their code and contracts ship with
the runtime. A runtime check starts each server used by a revision with
synthetic inputs and a disposable export directory. It records the result for
the runtime without contacting OpenAI or writing to a workspace export.

The browser, filesystem and inference stdio servers use the official Python
MCP SDK 1.26.0 low-level server and stdio transport. Explicit tool definitions
retain the shipped schemas, annotations and fingerprints. Each server
validates its own arguments and returns sanitized application errors. The
SDK supplies initialization, protocol dispatch and ping. Successful results
may include the standard `isError: false` field. The transport limits input
lines to the existing message limit and suppresses SDK logs that could contain
request values. Calls are serialized per server process. Orcheo's stdio client
and agent-facing MCP endpoint use their existing implementations.

Legacy local connections use their workspace recommendation or explicitly
selected version. Colliding stored and shipped manifests remain addressable by
digest. Built-in connections resolve the shipped manifest, and pinned compilation
and runtime checks use the digest to distinguish contracts. Search lists the
shipped filesystem and inference contracts first and includes retained local
variants for inspection by digest. When a legacy remote owns a reserved alias,
search suppresses the shadowed built-in and local variants until the alias is
released. The manifests remain available by digest. The package snapshot carries
the shadowed names so CLI and MCP discovery follow the same rule.

The filesystem server writes text directly inside `/exports`. The worker
mounts only `<ORCHEO_STATE_DIR>/<workspace>.exports` writable, with network
access disabled. The directory is created privately on first use. The built-in
policy permits `.md`, `.txt`, `.json` and `.csv`. Writes replace the directory
entry atomically and never follow a destination symlink. Existing local
filesystem profiles can retain custom export directories and policies.

The inference connection requires a workspace secret bound by an administrator.
Only the selected secret is passed to the subprocess as `OPENAI_API_KEY`.
Binding a different secret changes the policy version and requires impact
review and refreshed workflow pins. Rotating the same secret preserves the
binding. The built-in server uses Decisions with a Responses fallback for
unavailable endpoints or models. Its offline checks use deterministic fixtures.

## Inference tool behavior

The stdio server, `orcheo-inference-mcp`, provides `classify` and
`extract_structured_data`. It starts only when a run uses it. Private workflow definitions,
category lists and credentials remain operator owned.

Classification asks one Decisions score question per label using the same
ordered rubric from 0 to 4. It batches questions, divides scores by 4 and
returns scores in descending order. Equal scores retain the caller's label
order. Selection applies the threshold and the requested minimum and maximum.
The scores express relevance and are not calibrated membership probabilities.
The Responses provider uses the same rubric with strict structured output.
An explicitly enabled fallback uses Responses when the Decisions endpoint or
model is reported unavailable. Refusals, invalid results, rate limits and
other failures do not trigger fallback.

Extraction uses Responses with tools disabled and storage disabled in the
request. It accepts a bounded subset of strict JSON Schema. The root must
be an object without `anyOf`. Nested `anyOf` is supported. Objects must
declare all properties as required and disallow additional properties.
Returned data is validated locally. HTTP and HTTPS URLs anywhere in extracted
JSON strings, including Markdown and nested fields, must occur in the source.
The URL scanner retains balanced brackets, internal apostrophes and trailing
punctuation in standalone URLs and explicitly delimited links. A final
apostrophe immediately following a URL that starts after a single quote is
treated as a closing quote. In unquoted prose the scanner ignores trailing
sentence punctuation, which can be ambiguous when it is part of the URL. It
compares the resulting URL text exactly, without normalizing
hosts, paths or query strings. It is a lexical check and does not validate
other schemes or the contents of linked resources. The server does not fetch
or rehost images.
Provider errors and refusals produce fixed tool errors without source text,
credentials or provider response bodies.

Both tools send caller data to OpenAI and are treated as writes for review
purposes. A local profile passes the API key only to the server process.
Compatibility checks can use the profile's explicit `offlineTestCommand` with
the server's deterministic `--fixture` mode. On Linux an explicitly configured
test command runs without network access or the production credential.
Discovery and compatibility checks also initialize and list the production
command in the same restricted environment, without credentials or network.
They require its complete tool fingerprints to match the fixture server before
accepting the fixture results. The production command must support initialization
and tool listing without credentials.
The fixture exercises the MCP contract and does not measure model quality.
Orcheo persists workflow source and encrypted run inputs and final outputs.
Private bindings must fetch source as an intermediate tool result and project
only required derived fields into final outputs. Private binding verification
and representative authorized evaluation remain pending.
See the [operator guide](../deploy/inference.md) for enrollment and limits.

## Diagnostic codes

A diagnostic code is the stable name of a failure, a warning or a reason.
It appears in the diagnostics of an API reply, in run, step and firing
records, in events, as a trigger's pause reason and in `orcheo doctor`
checks. This list holds every code. Add a new code here in the same change
that introduces it.

### Workflow source and compilation

| Code | Meaning |
| --- | --- |
| `SYNTAX_ERROR` | The source isn't valid Python. |
| `UNSUPPORTED_SYNTAX` | A statement or expression is outside the workflow dialect. |
| `UNSUPPORTED_IMPORT` | The source imports something a workflow can't, or renames an import. |
| `MISSING_ORCHEO_IMPORT` | The source uses an Orcheo name that it doesn't import. |
| `INVALID_ROOT` | The statement that compiles the workflow is missing or malformed. |
| `INVALID_RECIPE_NAME` | The workflow name isn't valid. |
| `INVALID_IDENTIFIER` | A step or other name isn't a lowercase identifier. |
| `DUPLICATE_DECLARATION` | A name is declared twice. |
| `DUPLICATE_STEP` | A step name is used twice, or is also an input's name. |
| `DUPLICATE_KEY` | A mapping repeats a key. |
| `UNKNOWN_DEFINITION` | A step uses a tool definition that isn't declared. |
| `EXPECTED_LITERAL_STRING` | A place that needs a string literal holds something else. |
| `EXPECTED_MAPPING` | A place that needs a dictionary literal holds something else. |
| `INVALID_LITERAL` | A literal value can't be represented in JSON. |
| `UNSUPPORTED_INPUT_TYPE` | An input declares a type that workflows don't support. |
| `INVALID_INPUT_CONSTRAINT` | An input constraint isn't a literal or doesn't fit the input's type. |
| `UNSUPPORTED_GRAPH_SHAPE` | The graph has an unsupported shape, such as a join that can wait for a skipped step or competing incoming triggers. |
| `UNKNOWN_ENDPOINT` | An edge names a step that doesn't exist. |
| `UNREACHABLE_STEP` | A step isn't on the path from start to end, or the path stops early. |
| `CYCLE` | The edges form a loop. |
| `UNKNOWN_TOOL` | The catalog has no such tool or package version. |
| `REMOTE_TOOL_VERSION` | A remote tool is selected with a version, which it doesn't have. |
| `UNKNOWN_ARGUMENT` | A step passes an argument that its tool doesn't take. |
| `MISSING_ARGUMENT` | A step omits an argument that its tool requires. |
| `INVALID_ARGUMENT_TYPE` | An argument's type can never be one the tool accepts. |
| `INVALID_ARGUMENT_VALUE` | An argument breaks the tool's input schema, found at compilation or just before the call. |
| `LITERAL_ARGUMENT_REQUIRED` | An argument that must be written in the workflow is read from state. |
| `INVALID_STATE_PATH` | A state path has an invalid part or reads into a value that has no fields. |
| `UNKNOWN_STATE_PATH` | A state path reads a field that the value's schema rules out. |
| `UNAVAILABLE_STATE_VALUE` | A step reads a value that nothing has produced by then. |
| `RUNTIME_STATE_CHECK` | A warning: the compiler can't prove a value valid, so it is checked at run time. |

### Locks, pins and publication

| Code | Meaning |
| --- | --- |
| `STALE_BASE` | A newer revision was published since the base given. |
| `WORKFLOW_NOT_FOUND` | The workspace has no workflow with that name. |
| `WORKFLOW_DELETED` | The revision belongs to an earlier workflow generation and cannot run. |
| `WORKFLOW_DELETE_CONFIRMATION` | Preview and confirm deletion of associated triggers. |
| `WORKFLOW_DELETE_CHANGED` | Preview again and confirm the changed workflow records and triggers. |
| `WORKFLOW_TRIGGERS_ACTIVE` | Legacy diagnostic for active triggers. |
| `WORKFLOW_RUNS_ACTIVE` | Finish or cancel queued and running runs before deleting the workflow. |
| `WORKFLOW_IN_USE` | Wait for active work to finish or ask the workflow owner for help before deleting the workflow. No private blocker details are returned. |
| `REVISION_NOT_FOUND` | The workflow has no such revision. |
| `EXACT_REVISION_REQUIRED` | A revision wasn't named as `recipe@revision`. |
| `LOCK_REQUIRED` | The command needs a lock and none was given. |
| `INVALID_LOCK` | The lock is malformed or inconsistent. |
| `UNKNOWN_LOCK` | The MCP server no longer holds the lock that a handle names. |
| `LOCK_NOT_ISSUED_BY_SERVICE` | The lock's signature doesn't match, so it was changed or made elsewhere. |
| `LOCK_BASE_MISMATCH` | The lock belongs to another base revision. |
| `LOCK_RECIPE_MISMATCH` | The lock or publication names another workflow than the source does. |
| `PLAN_DIGEST_MISMATCH` | The source doesn't compile to the plan the digest names. |
| `PIN_RESOLUTION_REQUIRED` | A step's tool selector is new or changed, so its pin must be resolved. |
| `PIN_MANIFEST_MISMATCH` | A pinned package manifest differs from the one in the catalog. |
| `PIN_ACCEPTANCE_REQUIRED` | The publication adds or changes pins, and the plan digest wasn't accepted. |
| `PIN_CONFLICT` | A connection a revision pins has changed or been disabled. |
| `INCOMPATIBLE_REFRESH` | A resolve asked to refresh pins and policies at once. |
| `UNKNOWN_REFRESH_STEP` | A resolve asked to refresh a step that the lock doesn't have. |
| `CONTRACT_REFRESH_REQUIRED` | A policy refresh found a changed tool contract, so that step's pin must be refreshed. |
| `UNSUPPORTED_IR` | The plan's format is one this build can't run. |

### Fixtures

| Code | Meaning |
| --- | --- |
| `FIXTURES_REQUIRED` | A fixture collection was required for the operation or the publication fixture collection was invalid. |
| `INVALID_FIXTURE` | A fixture doesn't have the required shape. |
| `INVALID_FIXTURE_NAME` | A fixture's name isn't a plain `.json` file name. |
| `DUPLICATE_FIXTURE_NAME` | Two fixture files have the same name. |
| `PUBLICATION_FIXTURES_FAILED` | A fixture failed, none succeeded, or the successful ones missed a write step. |
| `FIXTURE_ASSERTION` | A step's fixture data is missing, or its target or arguments differ from what it expects. |
| `FIXTURE_CALLS_MISMATCH` | The steps called differ from `expectCalls`. |
| `FIXTURE_UNUSED_STEPS` | The steps the fixture answered differ from the steps it provides. |
| `FIXTURE_FAILURE_MISMATCH` | The fixture expects a failure that didn't happen as described. |
| `FIXTURE_OUTPUT_MISMATCH` | The outputs differ from `expectOutputs`, or the run didn't succeed. |

### Packages and connections

Host registration looks for `orcheo-server.toml` beside the executable or
at the project root for `.venv/bin` executables. Version 1 declares secret
environment names, build artifacts, requested sandbox mounts and network
access, and optional offline verification paths. The operator reviews the
definition before registration. Network access requires an explicit grant.
When `servers add` grants network access outside development mode, the
generated profile also mounts `/etc/resolv.conf` and `/etc/ssl/certs` read
only. Both paths must exist. Explicit and definition mounts are deduplicated
with these defaults. Existing profiles are unchanged.
A source directory may declare its server and installation argument arrays.
For production, the host CLI copies the checkout to
`/opt/orcheo-servers/.releases/NAME/RELEASE` before installation and registration.
It excludes Git metadata, virtual environments, Node dependencies, caches and
environment files, and rejects source symlinks. The dedicated build account runs
the installation in a private directory. Production discovery runs as the
`orcheo` account inside the sandbox. The completed build is copied into
fresh root-owned files accessible to the `orcheo` group. Existing releases are
never overwritten. Development uses the original checkout and current user.
After host authorization and explicit operator approval, a missing executable
can be installed with a restricted environment. The `--install` flag also
runs the installation when the launcher exists. Unused copies are removed after
preview or failure before profile creation. Copies are retained once profile
creation begins for recovery. A replacement stages a new release under the
existing profile while every workspace using it is paused and drained. It
retains the previous access settings and rejects changes to registered tool
fingerprints before writing the profile. The previous release's own files are
not carried into the new profile: managed releases, the directory holding its
definition and the paths in its commands. The CLI lists those it leaves out of
an older checkout or installation. Local package manifests are immutable
even after profile removal; changed contracts require a new package name.
Services must restart to load the profile before the existing server approval
process tests the new build. Host writes to history state preserve ownership
by the state directory's owner, so root administration leaves files usable by
the service account. An empty profile registry is valid. Migration copies
empty and comment-only TOML registries verbatim, as it does populated TOML
registries. Nonempty registries must contain a profiles table, and each named
profile must itself be a table. The shared reader and migration reject invalid
entries before returning profiles or creating a destination.
The profile registry is generated on the host. Workspace administrators
bind secret IDs after registration, and execution requires all required
bindings. Without a reviewed offline fixture, registration verifies schemas
and classifies tools as writes. It does not invoke tools for verification.

Host administrators can use `orcheo servers add NAME -- COMMAND [ARG ...]` to
discover a stdio server, review its tools and contract cases, and generate its
profile, manifest and connection. The command uses the existing package and
connection APIs and the paused runtime check. The console prepares this host
command for copying. It never launches host commands through the API.
For host registration and removal, root selects `/etc/orcheo/default.env`
when no workspace settings are supplied. The file must be a regular file
owned by root without group or other write permission. `--env-file` selects
an explicit trusted file. The CLI parses assignments without executing shell
code and preserves existing environment values. Registration loads only the
API and profile settings it needs. Removal also loads the settings needed for
direct workspace access.
With no explicit host configuration, a checkout with the development registry
and `.env` selects development discovery for a loopback API. The CLI warns
that discovery runs without Linux confinement. Other configurations retain
confined discovery by default and select the system registry unless
`ORCHEO_PROFILES` is explicitly set.
Running services load new profile names from the trusted host file on first
use and retain their startup or first use snapshot for existing names until
restart. Registration preserves recovery files beside the profile file.
Before registration, the host command checks write access to the registry
directory and writer lock. Permission failures identify the required host access.
Removal prepares the replacement registry under the writer lock before removing
a connection when the host profile will also be deleted. This checks directory
access and preservation of file ownership and mode. A preparation failure leaves
the connection and profile intact. A later permission failure reports the
required host access with the incomplete removal diagnostic.
The host command pauses dispatch, waits for running jobs, and stops the
workspace's systemd worker when active so the runtime check can acquire the
execution slot. It starts the worker after a successful check and resumes
dispatch if it paused it. Administrators can read the active run count in
workspace status.

| Code | Meaning |
| --- | --- |
| `SERVER_REGISTRATION_INVALID` | Host registration needs a valid command, profile or review. |
| `REGISTRATION_CANCELLED` | The operator declined registration. |
| `SERVER_REGISTRATION_INCOMPLETE` | Registration stopped at the reported stage. Inspect the recovery files and workspace pause state. |
| `WORKER_CONTROL_FAILED` | The host command could not stop or start the worker unit. |
| `WORKER_ACTIVE_RUNS` | Running jobs did not finish within the registration wait. |
| `SERVER_REGISTRATION_CHECK_FAILED` | The runtime check did not pass after registration. |

| Code | Meaning |
| --- | --- |
| `INVALID_PACKAGE_MANIFEST` | A package manifest isn't valid, or registers a remote package. |
| `IMMUTABLE_PACKAGE` | Another manifest already has that package name and version. |
| `INVALID_PACKAGE_NAME` | A package name isn't valid. |
| `PACKAGE_NAME_IN_USE` | Another package or remote connection has that name, or it is the bundled browser server's. |
| `INVALID_ALIAS` | A connection alias isn't valid. |
| `ALIAS_IN_USE` | Another connection has that alias. |
| `CONNECTION_UNAVAILABLE` | No connection has that ID or alias, or it is disabled. |
| `CONNECTION_REMOVED` | The connection was removed from the workspace, for good. |
| `INVALID_CONNECTION_CONFIG` | The connections file doesn't have the required shape. |
| `INVALID_CONNECTION_POLICY` | A connection's policy isn't valid for its package. |
| `MAIL_APPROVAL_INVALID` | Mailbox write or cancellation approval does not match the request. |
| `MAIL_REQUEST_CONFLICT` | The request key was already used for a different mailbox request. |
| `MAIL_WRITE_UNKNOWN` | A mailbox write may have been dispatched. Reconcile before submitting a new request. |
| `MAILBOX_BINDING_INVALID` | A mailbox binding failed the identity, policy or revocation check; the reason contains no input values. |
| `INVALID_NEW_CONNECTION_ID` | A new connection's ID doesn't carry the current epoch. |
| `CONNECTION_PACKAGE_IMMUTABLE` | A connection can't change its package. |
| `SERVER_BUILD_APPROVAL_REQUIRED` | A connection's server build changes only through approval. |
| `IMPACT_ACCEPTANCE_REQUIRED` | The change blocks published revisions, and its impact wasn't accepted. |
| `TOOL_NOT_PERMITTED` | The connection doesn't allow the tool. |
| `CONTRACT_NOT_CURATED` | The connection has no approved contract for the tool. |
| `CONTRACT_PACKAGE_MISMATCH` | The connection's contract for a tool differs from its package's. |
| `REPOSITORY_DENIED` | The connection's policy doesn't list the repository. |
| `DESTINATION_DENIED` | The connection's policy doesn't allow the file type. |
| `REMOTE_CONNECTION_IN_CONSOLE` | `connections apply` can't change a remote connection. |
| `REMOTE_CONNECTION_REQUIRED` | The operation applies only to a remote connection. |
| `BUILTIN_CONNECTION` | A built-in connection can't be removed or edited through local connection configuration. |
| `LOCAL_CONNECTION_HOST_MANAGED` | Remove a local server through the host CLI. Workspace requests cannot remove it. |

### Local servers

| Code | Meaning |
| --- | --- |
| `DEPLOY_FAILED` | A deployment CLI operation failed. The step identifies the operation to inspect. |
| `SERVER_PROFILE_UNAVAILABLE` | The worker has no profile for the connection's server. |
| `BROWSER_NOT_INSTALLED` | The bundled browser server has no Chromium to drive. |
| `BROWSER_INSTALL_FAILED` | `orcheo browser install` couldn't download Chromium. |
| `BROWSER_START_FAILED` | Chromium doesn't start in the sandbox, or this user can't read the directory it belongs in. |
| `BROWSER_SANDBOX_UNAVAILABLE` | Chromium starts only without its own sandbox. |
| `INVALID_SERVER_PROFILE` | A server profile's command isn't valid. |
| `INVALID_SANDBOX_MOUNT` | A profile asks to mount a path the sandbox doesn't allow. |
| `BUILD_ARTIFACTS_REQUIRED` | A profile lists no server files. |
| `BUILD_ARTIFACT_UNAVAILABLE` | A listed server file isn't installed at an absolute path. |
| `SERVER_BUILD_MISMATCH` | The installed server files differ from the approved build, or from the build being approved. |
| `CREDENTIAL_UNAVAILABLE` | The environment lacks a credential that a profile refers to. |
| `EXPORT_VOLUME_REQUIRED` | The filesystem server's export directory is missing or unusable. |
| `DISPOSABLE_VOLUME_REQUIRED` | The test export directory overlaps the live one. |
| `SYNTHETIC_PROFILE_REQUIRED` | A synthetic run needs a profile marked synthetic. |
| `LINUX_SANDBOX_REQUIRED` | A real run of a local server needs Linux, its sandbox and a profile that isn't synthetic. |

### Remote servers and sign-in

The worker refreshes enabled remote OAuth sign-ins in the background. Beat
queues a workspace-only scan at startup and every 15 seconds. Each scan
processes at most five due connections, ordered by expiry. A token is due
within the last half of its provider-supplied lifetime, capped at five minutes
before expiry. Tokens with lifetimes of 30 seconds or less, missing expiry
information, static tokens and sign-ins without refresh tokens remain on the
on-demand path. A busy solo worker can delay a scan.

On-demand refresh and the single retry after a refused MCP request share a
per-workspace, per-connection PostgreSQL session advisory lock with background
refresh. Provider requests run outside workspace transactions. An encrypted
compare-and-swap persists the access and rotated refresh tokens together
without overwriting a replacement or deleted sign-in. Disconnect disables the
connection and invalidates pending sign-ins in the same workspace transaction.
It then waits for the refresh lock and revokes and deletes the disconnected
generation's latest credentials. A sign-in started after disconnect can
complete while cleanup waits and is preserved. A late refusal cannot invalidate
a newer sign-in.

Each refused request carries a version derived from the credential it used,
excluding retry scheduling and deferred revocation metadata. Reauthorization
and token rotation assign a fresh credential ID even when tokens are reused.
Refresh and sign-in status updates compare the credential version under the
refresh lock; writes still compare the exact stored ciphertext so a concurrent
replacement or deletion wins. A background failure can therefore update retry
timing without preventing an on-demand refresh after a 401. A prepared call
captures the same credential version and checks it at validation and immediately
before sending. Reauthorization invalidates the prepared call even when the
access token and disconnect generation are unchanged. The version stays
in memory and is never exposed in records or responses.

OAuth callbacks consume a session-bound state once. The callback rechecks its
pending attempt under the refresh lock and workspace transaction after the
provider exchange. A newer attempt, disconnect or removal invalidates an
older callback. Discovery started before disconnect cannot publish a pending
attempt afterward. Static-token replacement checks the same disconnect
generation after listing the server. Provider calls remain outside workspace
transactions. The session lock also serializes token exchanges with revocation.
A canceled exchange is revoked when no valid credential or pending attempt
needs protection. A disconnected credential awaiting cleanup does not count
as a replacement. When a grant must be protected, the canceled tokens are
kept encrypted with the credential and carried through sign-in and refresh;
disconnect or removal revokes them with the current grant. This avoids
revoking a provider's entire grant while a replacement is in use.
Successful reauthorization also retains the previous OAuth grant with the
replacement for deferred revocation. A new sign-in finishing before
disconnect cleanup retains the disconnected grant the same way until the
replacement is ended. Refresh carries these deferred grants forward.
Credential use checks the disconnect generation even if the connection is
re-enabled before cleanup finishes. Background selection checks the same
generation before ordering and limiting the batch. The console reports a
stale generation as requiring sign-in. Its encrypted credentials remain
available for safe revocation during cleanup.
Cached transport headers are checked against the current credential before
each send. The final dispatch gate checks the prepared header under the
workspace lock, so a disconnect after preparation blocks the call. A changed
credential invalidates the prepared call without changing the new sign-in.
If the HTTP send preflight rejects the prepared credential, the reserved
step is recorded as failed with `sent: false`. Once the request may have
started, a write error remains unknown even if it has the same diagnostic.

An unreadable credential also appears as requiring sign-in and is excluded
from background selection. Other connections continue normally. The doctor
reports missing or mismatched keys; credential use still reports the key error.
OAuth checks the previous credential before starting and again before exchanging
the code. An unreadable grant cannot be safely reconciled with a replacement,
so restore its key or revoke it at the provider and explicitly disconnect before
signing in again. Disconnect and removal report unconfirmed revocation when the
stored grant cannot be read. They delete the local ciphertext after the
administrator accepts the operation. Static token replacement likewise refuses
to overwrite an unreadable credential. Disconnect compares an unreadable row
with the ciphertext seen when disconnect committed, so delayed cleanup cannot
delete a newer credential stored under a different key.

An OAuth `invalid_grant`, `invalid_client` or `unauthorized_client` response
marks the sign-in required, which administrators see on the connection.
Network errors, rate limits, server errors and malformed replies retain the
credentials. Background retries start after 30 seconds, double up to 15
minutes, and survive restarts in the encrypted credential record. On-demand
refresh remains available during backoff. Broker messages carry only workspace
IDs. Provider-enforced grant expiry can still require interactive sign-in.

| Code | Meaning |
| --- | --- |
| `INVALID_REMOTE_URL` | A server's address isn't a valid URL. |
| `HTTPS_REQUIRED` | An address uses plain HTTP and isn't on this host. |
| `INVALID_PROVIDER_URL` | A sign-in address isn't valid, or is on this host although the server isn't. |
| `INVALID_TOKEN` | A static token is empty, too long or contains spaces. |
| `TOKEN_REQUIRED` | The server requires authorization but offers no OAuth sign-in. |
| `TOKEN_NOT_OFFERED` | The connection uses no access token that could be replaced. |
| `SIGN_IN_REQUIRED` | The connection has no usable sign-in, or the server or provider refused it. |
| `SIGN_IN_NOT_OFFERED` | The connection has no OAuth sign-in to start. |
| `SIGN_IN_DENIED` | The provider's answer was that access wasn't granted. |
| `SIGN_IN_EXPIRED` | The sign-in is unknown, already used or took too long. |
| `SIGN_IN_STATE_MISMATCH` | Another session started this sign-in. |
| `SIGN_IN_ISSUER_MISMATCH` | The answer doesn't name the authorization server that was asked. |
| `SIGN_IN_FAILED` | The provider issued no usable tokens for the code. |
| `STALWART_DISCOVERY_FAILED` | Verified mailbox settings were unavailable, ambiguous or unsafe. Check the issuer's `/mail/config-v1.1.xml` and HTTPS certificate, or configure explicit endpoints and enroll a new connection. |
| `AUTHORIZATION_SERVER_UNAVAILABLE` | The authorization server's metadata couldn't be read. |
| `PKCE_UNSUPPORTED` | The authorization server doesn't support PKCE with S256. |
| `CLIENT_REGISTRATION_UNSUPPORTED` | The provider offers no way for Orcheo to register. |
| `CLIENT_REGISTRATION_FAILED` | The provider refused or garbled the registration. |
| `PROVIDER_UNAVAILABLE` | The provider couldn't be reached or was temporarily unavailable. |
| `PUBLIC_URL_REQUIRED` | OAuth needs `ORCHEO_PUBLIC_URL`. |
| `CREDENTIAL_KEY_REQUIRED` | Storing or reading a sign-in needs `ORCHEO_CREDENTIAL_KEY`. |
| `CREDENTIAL_KEY_MISMATCH` | The credential key isn't the one the sign-ins were stored with. |
| `REMOTE_REQUIRES_CONSOLE` | Sign-in or token entry requires a person. |

### Tool sessions and calls

| Code | Meaning |
| --- | --- |
| `MCP_LAUNCH_FAILED` | A local server process couldn't start. |
| `MCP_CONNECT_FAILED` | A remote server couldn't be reached. |
| `MCP_PROTOCOL_UNSUPPORTED` | The server offers no protocol revision that Orcheo supports. |
| `MCP_PROTOCOL_ERROR` | The server answered a request with an error or without a result. |
| `MCP_INVALID_MESSAGE` | The server sent something that isn't a valid message. |
| `MCP_HTTP_ERROR` | A remote server answered with an unexpected HTTP status. |
| `MCP_REDIRECT_REFUSED` | A remote server redirected somewhere Orcheo won't follow. |
| `MCP_SESSION_EXPIRED` | A remote server ended the transport session. |
| `MCP_SESSION_DEADLINE` | The tool session ran out of time. |
| `MCP_UNSUPPORTED_INTERACTION` | The server asked the client for something Orcheo doesn't provide. |
| `MCP_NOTIFICATION_LIMIT` | A local server sent too many notifications. |
| `MCP_INVALID_TOOL_LIST` | The server's tool list or one of its tools isn't valid. |
| `MCP_INCONSISTENT_PAGINATION` | The tool list's pages repeat or disagree. |
| `MCP_TOOL_LIST_LIMIT` | The tool list has too many pages, or a remote server's tools or generated package are too large. |
| `MCP_CONTRACT_DRIFT` | A local server's tool differs from the pinned contract. |
| `TOOL_CONTRACT_CHANGED` | A remote tool changed or disappeared since it was pinned. |
| `MCP_VERIFICATION_INVALIDATED` | The tool check stopped holding before the send. |
| `MCP_TOOL_NOT_VERIFIED` | A call was attempted for a tool the session hadn't checked. |
| `MCP_INVALID_ARGUMENT` | The arguments don't fit the server's live input schema. |
| `MCP_SEND_TIMEOUT` | Sending a request timed out. |
| `MCP_CALL_TIMEOUT` | The server didn't answer in time. |
| `MCP_TRANSPORT_LOST` | The connection to the server failed. |
| `MCP_UNAUTHORIZED` | The server answered `401` to a call that was sent, or to a connection that has no sign-in. |
| `MCP_TOOL_ERROR` | The tool reported an error. |
| `MCP_INVALID_RESULT` | A local tool's reply doesn't have the expected shape. |
| `UNKNOWN_DECODER` | A package names a result decoder that this build lacks. |
| `INVALID_NODE_RESULT` | A tool's result breaks its result schema. |
| `INVALID_WRITE_LIMIT` | A write authorization has an invalid path or invocation limit. |
| `ITEM_LIMIT` | A collection exceeds the maximum number of items. |
| `INVALID_CUSTOM_NODE` | A custom function uses unsupported syntax or names. |
| `NODE_RUNTIME_MISMATCH` | The custom node or its runtime differs from its pinned digest. |
| `NODE_LIMIT` | The isolated custom node exceeded a resource limit. |
| `NODE_OUTPUT_LIMIT` | The isolated custom node exceeded its combined output budget. |
| `NODE_FAILED` | The isolated custom node failed or trapped. |
| `NODE_INVALID_RESULT` | The isolated custom node did not return a valid JSON envelope. |
| `MISSING_STATE_VALUE` | A value read from state isn't there. |
| `PAYLOAD_LIMIT` | A source, request, message, payload or preview exceeds the size limit. |
| `SCHEMA_CHECK_LIMIT` | Checking a value against a remote tool's schema or a workflow's input pattern didn't finish within its time and memory limits. |

### Runs and dispatch

| Code | Meaning |
| --- | --- |
| `INVALID_INPUT` | The inputs don't fit the workflow's input schema. |
| `INVALID_WORKSPACE_ID` | A workspace ID must contain 1 to 64 letters, digits, underscores or hyphens. |
| `INVALID_REQUEST_KEY` | The request key doesn't have the required form. |
| `REQUEST_KEY_CONFLICT` | The request key was used for a different request. |
| `REQUEST_EPOCH_LOST` | The request key is from an earlier restore epoch. |
| `INVALID_WRITE_APPROVAL` | The write approval doesn't have the required shape. |
| `INVALID_WRITE_SET` | The list of write steps isn't a list of distinct names. |
| `WRITE_APPROVAL_REQUIRED` | The approval is missing or doesn't name this exact revision. |
| `WRITE_SET_NOT_AUTHORIZED` | The listed write steps aren't exactly the revision's. |
| `FIXTURE_EVIDENCE_REQUIRED` | No fixtures have passed on the active runtime and server builds. |
| `CONTRACT_EVIDENCE_REQUIRED` | No contract check has passed for a step's tool on the active runtime and server build, or the last one couldn't start the bundled browser. |
| `RUN_NOT_FOUND` | The workspace has no such run. |
| `RUN_CANCELLED` | The run was cancelled or is no longer running. |
| `RUN_DEADLINE` | The run ran out of time, or its worker is stopping. |
| `ACCESS_REVOKED` | The run's actor or the trigger's owner may no longer execute. |
| `RUNTIME_CHANGED` | The runtime or server builds changed after the run started. |
| `DISPATCH_NOT_AUTHORIZED` | The step was already dispatched, or is a write the run didn't list. |
| `DISPATCH_WITHHELD` | A reserved call was withheld because of a failure before the send. |
| `WRITE_OUTCOME_UNKNOWN` | A write was sent and whether it took effect is unknown. |
| `WORKER_INTERRUPTED` | The worker stopped while the run was running. |
| `WORKER_OPERATIONAL_FAILURE` | The worker hit an unexpected error during the run. |
| `RUN_FAILED` | A triggered run failed without a code; used as the pause reason. |
| `INVALID_WAIT_TIMEOUT` | The wait's timeout isn't a non-negative number. |

### Triggers, firings and events

| Code | Meaning |
| --- | --- |
| `INVALID_TRIGGER` | A trigger request or change isn't valid. |
| `INVALID_REMINDER` | A reminder message, schedule or history cursor is invalid. |
| `REMINDER_NOT_FOUND` | The caller has no reminder with that ID in this workspace. |
| `REMINDER_INACTIVE` | A completed or cancelled reminder cannot be edited. |
| `INVALID_SCHEDULE` | The calendar rule, start, timezone or legacy cron is invalid, or calendar evaluation exceeds its bound. |
| `INVALID_WEBHOOK` | The webhook settings, including any rate limit, aren't valid. |
| `INVALID_WEBHOOK_SECRET` | A webhook secret isn't 16 to 256 printable ASCII characters, or was given for a schedule. |
| `WEBHOOK_REQUIRES_CONSOLE` | Agents can't create webhooks or rotate their secrets. |
| `TRIGGER_NOT_FOUND` | The workspace has no such trigger. |
| `FIRING_NOT_FOUND` | The trigger has no such firing. |
| `MISSED` | A scheduled time passed too long ago to fire. |
| `PREVIOUS_RUN_UNFINISHED` | A schedule was skipped because its last run hadn't finished. |
| `QUEUE_FULL` | A delivery was refused because too many runs are unfinished. |
| `WEBHOOK_RATE_LIMITED` | The webhook's rolling limit of new runs was reached; retry after the indicated seconds. |
| `INVALID_DELIVERY` | A verified delivery's body isn't valid JSON. |
| `DELIVERY_FIELD_MISSING` | A delivery lacks a field that the mapping reads. |
| `PAUSED_BY_CALLER` | A person or agent paused the trigger. |
| `TRIGGER_DELETED` | A queued run was cancelled because its trigger was deleted. |
| `INVALID_EVENT_CURSOR` | The event cursor doesn't have the required form. |
| `EVENT_CURSOR_STALE` | The event cursor is from an earlier restore epoch. |

### Access and the API

| Code | Meaning |
| --- | --- |
| `ACCESS_DENIED` | The token or session is missing, invalid or lacks the permission. |
| `API_KEY_NOT_FOUND` | The key does not exist or has already been revoked. |
| `INVALID_PERMISSIONS` | A grant names an actor or permission that isn't valid. |
| `CREDENTIAL_REQUIRED` | A needed token or secret wasn't given, or a grant has neither a token nor an email. |
| `INVALID_GRANT_TOKEN` | A newly supplied grant token is outside the permitted length or contains whitespace. |
| `DATABASE_TABLES_EXPOSED` | A known web API role or PUBLIC has privileges on an Orcheo table. |
| `LAST_ADMINISTRATOR` | A grant change would leave no administrator with a token. |
| `CREDENTIAL_IN_USE` | Another grant has that token or email. |
| `EMAIL_SIGN_IN_DISABLED` | No mail server is configured. |
| `INVALID_EMAIL` | The email address isn't valid. |
| `INVALID_CODE` | The sign-in code is wrong, expired or used up. |
| `RATE_LIMITED` | Too many requests or refused attempts; retry later. |
| `OAUTH_REQUEST_NOT_FOUND` | The authorization request doesn't exist or has expired. |
| `SCOPE_NOT_GRANTABLE` | An approval includes a scope that wasn't requested or that the person lacks. |
| `AGENT_NOT_FOUND` | There is no such agent session to disconnect. |
| `AUDIT_EVENT_NOT_FOUND` | The audit page starts after an event that doesn't exist. |
| `INVALID_REQUEST` | The request is malformed. |
| `UNKNOWN_API_OPERATION` | The API has no such operation. |
| `NOT_FOUND` | The server has no such file. |
| `REQUEST_TIMEOUT` | A request arrived too slowly, or the console stopped waiting for its reply. |
| `SERVICE_BUSY` | The server is at its connection limit, is running as many schema checks as it allows at once, or is serving as many workspaces as it caches. |
| `STREAM_LIMIT` | Too many event streams are open, or too many requests are waiting. |
| `OPERATIONAL_FAILURE` | Something failed unexpectedly, or a run ended without a safe code. |

### Workspace, history and worker

| Code | Meaning |
| --- | --- |
| `WORKSPACE_NOT_INITIALIZED` | The workspace hasn't been initialized. |
| `WORKSPACE_UNAVAILABLE` | The API could not start the workspace. Check the service and database, then retry. |
| `WORKSPACE_ALREADY_INITIALIZED` | The workspace or its state file already exists. |
| `WORKSPACE_PAUSED` | Execution is paused. |
| `WORKSPACE_PAUSE_REQUIRED` | The operation needs execution to be paused first. |
| `HISTORY_UNVERIFIED` | The database and the external state don't agree on the history. |
| `HISTORY_STATE_UNREADABLE` | The external state file is there but can't be read. |
| `HISTORY_LOCK_TIMEOUT` | The history lock couldn't be taken in time. |
| `HISTORY_NOT_LOST` | A loss can be acknowledged only while history is unverified and paused. |
| `LOSS_REASON_REQUIRED` | A loss acknowledgment needs a reason. |
| `HISTORY_LOSS` | A run or trigger was affected by an acknowledged loss of history. |
| `COMPATIBILITY_CONTEXT_CHANGED` | Execution resumed, or a revision, connection or recommendation changed, during a compatibility check. |
| `DATABASE_ENCODING_UNSUPPORTED` | The database doesn't use UTF-8. |
| `WORKER_SLOT_HELD` | Another worker or check holds the host's execution slot. |
| `WORKER_SESSION_HELD` | Another database session holds the workspace's worker lock. |
| `WORKER_CLEANUP_UNCONFIRMED` | The previous worker's processes can't be confirmed gone. |

### Host checks

| Code | Meaning |
| --- | --- |
| `RUN_AS_SERVICE_ACCOUNT` | `doctor` should run as the service account. |
| `SERVICE_CONFIGURATION_REQUIRED` | A required environment setting is missing or invalid. |
| `INVALID_CONFIG` | A configuration or profile file can't be read. |
| `SYSTEMD_REQUIRED` | The services need systemd. |
| `CGROUP_V2_REQUIRED` | The host needs cgroup v2. |
| `BROKER_UNAVAILABLE` | The configured Redis broker did not respond to a read-only ping. |
| `BUBBLEWRAP_REQUIRED` | bubblewrap isn't installed. |
| `USER_NAMESPACES_UNAVAILABLE` | bubblewrap can't create its namespaces. |
| `PROXY_NOT_TRUSTED` | The public URL goes through a proxy that isn't trusted. |
| `INVALID_PAYLOAD_KEY` | The payload key isn't a valid key. |
| `PAYLOAD_KEY_MISMATCH` | The payload key isn't the one the workspace's data uses. |
| `INVALID_CREDENTIAL_KEY` | The credential key isn't a valid key. |
| `CREDENTIAL_KEY_REUSED` | The credential key is the same as the payload key. |
| `STATE_VOLUME_UNAVAILABLE` | The external state directory is missing. |
| `STATE_VOLUME_NOT_WRITABLE` | The service account can't write the state directory. |
| `STATE_VOLUME_PERMISSIONS` | Other accounts can write the state directory. |
| `DATABASE_UNAVAILABLE` | The database can't be reached or queried. |
| `POSTGRESQL_VERSION_UNSUPPORTED` | PostgreSQL is older than 17. |
| `DURABLE_COMMITS_REQUIRED` | PostgreSQL isn't set to commit durably. |
| `SCHEMA_NEWER_THAN_BUILD` | A newer build migrated the database. |
| `SCHEMA_MIGRATION_REQUIRED` | The database needs `orcheo migrate`. |
| `SERVER_PROFILES_REQUIRED` | Local connections exist but no profile file is set. |
| `SERVER_PROFILE_MISSING` | A connection or an approval names a profile that the file lacks. |
| `SYNTHETIC_PROFILE` | A profile is marked synthetic, for tests only. |
| `SERVER_COMMAND_UNAVAILABLE` | A profile's command isn't executable. |
| `SANDBOX_MOUNT_UNAVAILABLE` | A path the profile mounts doesn't exist. |
| `RECIPES_BLOCKED` | Some head revisions can't run yet. |
| `INVALID_PORT` | `ORCHEO_PORT` is out of range. |
| `PORT_IN_USE` | Another program holds the API's port. |
| `PORT_UNREACHABLE` | Nothing answered on the API's port in time. |

### Command line, MCP server and console

| Code | Meaning |
| --- | --- |
| `INVALID_COMMAND` | The command line isn't valid. |
| `INVALID_JSON` | A JSON file can't be read or parsed. |
| `INVALID_SOURCE` | A source file can't be read as text. |
| `INVALID_ARGUMENTS` | An MCP tool call's arguments don't fit the tool's schema. |
| `INVALID_OR_UNAVAILABLE_DATA` | A file or reply was missing or had the wrong shape. |
| `INVALID_RESPONSE` | The console got a reply that isn't an API response. |
| `SERVICE_UNAVAILABLE` | The API didn't answer, or something else answered in its place, such as a proxy's error page. |
| `INTERRUPTED` | The command was interrupted. |
| `ABORTED` | The console cancelled its own request. |

| `INVALID_WORKSPACE_SECRET` | Supply a valid name and nonempty value. |
| `WORKSPACE_SECRET_NAME_IN_USE` | Choose a different workspace secret name. |
| `WORKSPACE_SECRET_UNAVAILABLE` | The secret is absent, revoked or unusable in this workspace. |
| `WORKSPACE_SECRET_UNBOUND` | A local connection has no binding for a required secret. Bind it before execution. |
| `WORKSPACE_SECRET_MIGRATION_REQUIRED` | Replace the legacy credential reference with a workspace secret ID. |
| `LOCAL_CREDENTIAL_EXPOSED` | A local server returned credential material. Its response was withheld. |

## CI acceptance execution

The acceptance workflow runs the core pytest collection on four independent
GitHub runners. Each runner has its own disposable PostgreSQL 17 and Redis
services and installs Chromium as before. The pytest collection plugin assigns
each node ID to one shard using a SHA-256 digest modulo the shard count. The
assignment is stable even if collection order or other collected IDs change.
CI starts pytest in isolated Python mode. Pytest's configured repository
path makes the collection plugin available after interpreter startup.
The aggregate `acceptance` check succeeds only when all shards succeed.
LangGraph and MicroPython checks run on shard zero. The separate physical
restore drills remain unchanged. Pytest reports the 20 slowest test phases
per shard to help identify imbalance and guide subsequent tuning.
Chromium system dependencies are installed on each shard with a 240 second
limit per attempt and one retry. A root-owned Linux supervisor adopts orphaned descendants, sends TERM then KILL
on expiry, and waits for the entire child tree to exit. Before retrying it
checks the apt and dpkg advisory locks, failing if they remain held. Installer
output is classified into safe failure categories without printing raw output.
SIGINT and SIGTERM request cleanup before the supervisor exits with the signal
status. Cancellation limits TERM to 1.5 seconds and total cleanup to 3 seconds
from the first signal, including when a timeout cleanup is already in progress.
This leaves time for the wrapper to exit within the GitHub Actions cancellation
window. Cancellation also stops waits and prevents retries. The workflow uses
`exec bash` so the runner signals the shell wrapper directly; the wrapper
forwards cancellation through sudo and waits for cleanup.
It preserves the supervisor's exit status and prints a fixed
diagnostic on failure, including when Python or subreaper initialization fails.
The step also has a ten minute outer limit. Failure stops
the shard, and therefore the aggregate check. The locked Playwright installation
still selects the Chromium build. A synthetic check exercises the retry wrapper
without installing packages on shard zero.

## Workspace secrets for local servers

Administrators manage encrypted workspace secrets through GET and POST
`/workspace/secrets`, and PUT or DELETE `/workspace/secrets/{secret}`.
Responses contain only ID, name, status and timestamps. POST accepts name and
value and PUT accepts a replacement value. DELETE permanently removes the
record. The name can be reused with a new ID. Existing bindings to the removed
ID fail closed until rebound. Legacy revoked records are removed during
workspace migration. The audit entry remains.
The operator-managed ORCHEO_CREDENTIAL_KEY encrypts these records using Fernet,
separately from the payload key. Ciphertext binds the workspace and secret ID.

A local connection names a workspace `secretId`. The worker resolves it in
the connection's workspace and passes it only as the trusted profile's
`credentialEnv` in the subprocess environment. Rotation preserves the ID and
connection policy. Removal prevents new launches. Changing the binding
changes the policy version and follows the existing impact review and pin
refresh process. Legacy `credentialRef` bindings cannot launch and must be
replaced by an administrator. Offline discovery and compatibility use
credential-free fixture commands.
Local connection configurations require a string profile name. Listings of
legacy records with malformed profile names omit secret binding controls;
binding such records requires correcting the connection configuration first.
Doctor reports these records as missing profiles without echoing their values;
execution and compatibility checks cannot use them.

The runtime check reports non-head revisions with obsolete connection policy
versions under `superseded`. These versions are never reused, so those revisions
cannot pass the execution pin check and are excluded from compatibility testing.
Stale heads remain blocked until a replacement is published. Historical
revisions with current pins still receive the full compatibility checks.
Triggers and explicit runs continue to enforce the original pins.

The Connections **Bind secrets** dialog displays declared requirements beside
workspace-secret selectors. Applying multiple selections validates their active
workspace records and updates the connection in one operation, with a single
policy impact review. Legacy single-credential profiles and the built-in
inference connection use the same dialog with one selector.
For administrators, connection cards show the number of active required
bindings and emphasize **Bind secrets** when any are missing or revoked.
The count describes bindings only and does not verify the credential with
its provider.
The worker holds the workspace lock through subprocess creation, with the
handshake outside the lock and transaction. It checks the current credential
again at dispatch and replaces a cached process when the credential changes.
Removal and rotation use the same lock as launch and dispatch. Profile-only
doctor checks validate launch configuration without resolving a secret.

### Shared workspace operations

The API caches up to 128 workspace applications and shares concurrent loads
for the same workspace. An ID takes room in the cache only once the database
confirms the workspace exists, so made-up IDs can't push workspaces out. IDs
that arrive together share one lookup query. Loading a workspace drops the
least recently used one that isn't serving a request; if every cached
workspace is, the request fails with `SERVICE_BUSY`, `503` and `Retry-After`.
Database lookup and application startup occur outside the router lock. An
unavailable workspace returns a 503 diagnostic envelope. Webhook paths
returned by shared deployments include the workspace prefix.

Background refresh, mail polling and maintenance failures are contained to
the selected workspace. The shared worker also keeps running when a workspace
is paused, its history is unverified or its history state can't be read; the
run stays queued and is published again. Beat asks for a workspace's recovery
every 30 seconds while it has a running run, so the shared worker queues no
retry of its own; one would start another chain at every scan. Other failures
of run dispatch or recovery stop the worker, as for a single workspace.
API key usage is throttled in a bounded process-local cache before opening
a database connection; the database also retains its one-minute limit.

Managed upgrades refuse databases with additional workspaces before switching
releases. One created after the switch doesn't stop `upgrade --resume`, which
then finishes the default workspace. Operators coordinate upgrades with
additional workspaces manually as described in the operator guide.
Server registration in shared mode drains the selected workspace without
stopping the shared worker. The runtime check still acquires its execution
slot. Local development may reclaim a worker marker after confirming the
recorded process has exited. Production continues to require cgroup cleanup.
