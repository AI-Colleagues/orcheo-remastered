# Orcheo product requirements

**Status** Private MVP accepted · [Acceptance report](acceptance.md) · [Technical design](design.md) · [Delivery plan](plan.md)

Orcheo turns selected tools from Model Context Protocol (MCP) servers into
repeatable workflows. A person or an AI agent writes a recipe that names the
tools, supplies their arguments and connects their results. An operator can
review that recipe, run a specific revision and see what happened.

The primary product experience is editing one Python file. Orcheo uses
LangGraph's graph-building vocabulary so authors can review nodes and
edges separately. A compiler reads the file's abstract syntax tree (AST)
without importing or executing it. LangGraph runs the resulting graph
without requiring a language model.

## What the first release should prove

A maintainer wants the latest GitHub release notes available to a documentation
build. They give an agent the repository name and an approved export directory.
The agent finds two nodes, connects the release body to a file write and tests
the recipe against a sample release. The maintainer reviews the destination,
authorizes the write and gets a run record containing the release tag.

Later, the maintainer asks for a different filename. The agent changes one
argument, updates the expected destination in the test and publishes a new
revision. The old run still explains exactly which recipe wrote the old file.
If a release has no notes, the existing file must remain intact.

## Product vocabulary

| Term | Meaning |
| --- | --- |
| Node package | A versioned selection of tools from one MCP server, with reviewed descriptions, schemas and examples. |
| Node definition | A reusable operation, either a registered MCP tool or a custom `@node` function defined in the recipe and run in MicroPython. |
| Connection | A workspace's configured access to a server, with a stable connection ID, its permitted tools, a policy version and any credential reference. An alias names one connection at a time. |
| Policy version | A never-reused version of a connection's reviewed restrictions. |
| Recipe | One Python source file with input declarations, node definitions, named steps and a root graph whose name identifies the recipe. |
| Step | A named use of a definition with bound arguments. The first argument to `add_node` is its stable ID. |
| Step invocation | One execution of a step. Repeated child steps have distinct invocation identities within a run. |
| Binding | The connection ID and policy version that a step uses in a revision. |
| Pin | A resolved fact that the recipe source does not determine: a step's package version and contract, or its binding. |
| Route | The execution order, branches and joins declared by the graph's edges. |
| Revision | An immutable published recipe with its exact node contracts, bindings and passing fixtures. |
| Lock file | The pinned resolution context of a revision or candidate revision, used for offline review and editing. |
| Plan digest | A hash of an execution plan and its reviewed pins. Accepting pin changes names it. |
| Write set | The write steps that a run request authorizes. |
| Write approval | The workspace, recipe ID, revision ID and plan digest that a run request names to authorize its write set. It is valid for that revision of that recipe alone. |
| Request key | A submission identifier containing its originating restore epoch and a random ID. Retries reuse the entire key. |
| Run | One execution of one revision with a particular set of inputs. |
| Workspace | The boundary for ownership and access. One workspace corresponds to one tenant. |

## Scope decisions

The MVP serves a single trusted team in a private deployment. Agents
and people can author and test locally. A deployment operator configures
connections and controls live execution. A person may perform both roles.

| Capability | MVP | Later |
| --- | --- | --- |
| Authoring | Single-file Python dialect of the LangGraph Graph API, AST compiler, CLI and offline tests | Editor integrations |
| Integrations | Curated GitHub and Filesystem packages | More popular servers, remote connections and managed authorization |
| Execution | Manual runs of sequential graphs of MCP calls | Branches, parallel joins, bounded iteration, custom nodes in `micropython-wasm`, schedules and webhooks |
| Operations | Revision history, run inspection and cancellation through the CLI | Notifications and richer recovery tools |
| Hosting | One private workspace on a Linux host with scoped data access | Shared SaaS with identity, tenant isolation and quotas |

Since the MVP's acceptance, Orcheo also includes a
[web console](../README.md#web-console) for operators and an
[MCP server](../README.md#mcp-server) through which agents author, publish,
run and administer recipes without the CLI. Both act through the private API
with the permissions of a grant. People sign in with an operator-issued token
or a code emailed to the address on their grant, and agents connect with a
token or with OAuth, approved by a signed-in person.

A drag-and-drop editor is outside the product scope. The MVP also excludes
arbitrary scripts, self-installing servers, an open package marketplace,
recurring billing and autonomous tool selection during a run.

## MVP acceptance criteria

### Find and compose tools

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R01 | Resolve generic `server.tool` references from the catalog. | Both example tools run through MCP. Registering a new server requires no DSL change. Unselected tools remain unavailable. |
| R02 | Let agents discover only the information they need. | Search returns short, qualified matches. Inspecting one match returns its version, arguments, result shape, effect, connection requirements and a valid example without downloading every schema. |
| R03 | Separate reusable definitions, step arguments and routing in one file. | An agent changes the destination in one `add_node` call without touching definitions or edges. Reordering node registrations leaves the route unchanged. |
| R04 | Check state references against explicit edges. | Values preserve their JSON types. Compilation rejects unknown endpoints, duplicate IDs, input collisions, names that are not lowercase identifiers, unreachable steps, cycles and reads of unavailable results. No input or step name can change the route, even one spelled like an internal LangGraph channel. Fixture and live runs use the same LangGraph execution path. |

### Check and publish a change

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R05 | Make errors repairable without guessing or parsing prose. | A misspelled argument produces a stable code, step ID, source location, expected name and a correction. Uncertain output paths are identified for runtime checking. |
| R06 | Compile, preview and test offline without executing recipe source on the host. | With the network disabled and no credentials, an agent can inspect the route and possible writes and assert exact calls using fixtures, including zero write attempts on expected failures. Changing only the tool or connection fails the original fixture, including a changed connection ID under the same alias when testing with a lock. An unexpected call fails the test even if it produces an error. Missing fixtures and unsupported syntax fail closed. No imports run, servers start or live calls occur. |
| R07 | Publish an immutable, reviewable revision. | Two changes based on the same revision cannot silently overwrite one another. A run can still select an earlier revision while its pins remain valid. Each package version remains immutable. After a catalog update or connection alias retarget, the fetched revision previews its pinned plan. An argument-only edit preserves its step-specific pins or reports a conflict, including when two steps using the same selector have different pins after a targeted refresh. A new recipe and any changed package version, binding or policy version require explicit acceptance of the reviewed plan digest. A change to the policy version alone invalidates the previously accepted plan digest. Publication requires every fixture to pass and stores each with the inputs it ran on. At least one fixture expects the run to succeed, and those fixtures together reach every write step. Runtime and server-build upgrades rerun stored fixtures and contract tests without changing any revision's pins. A revision runs only with passing fixture and contract evidence for the active runtime and server builds, including after a disabled connection is re-enabled. |

### Operate a workflow

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R08 | Require deliberate live execution. | A manual request names the revision and supplies valid inputs. It must explicitly authorize its write set with a write approval for the reviewed revision. Preview yields an approval only for the exact published source and revision lock. An approval for another revision fails, including the same revision number of another recipe, even when both have the same plan digest. With verified, unpaused history, repeating the same request key and payload returns the same run. Reusing the key for a different payload, including a different write approval, fails. |
| R09 | Check current access and tool compatibility. | Each server process is verified against the pinned contracts before its first call. Before every call, a disabled connection, revoked access, a received tool-list change notification or a lost subscription prevents the call, including changes between steps. No request begins sending after an applicable access revocation or disable is acknowledged. A server without notification support either has a tool list shown to be fixed for its build and launch settings or is checked again before each call. A failed prerequisite prevents subsequent calls. An absent, null, empty or whitespace-only release body never triggers an overwrite. |
| R10 | Preserve evidence when a run fails or is interrupted. | Inspection shows revision, step order, timing, outcome and safe failure details, and lists completed and unresolved writes first when a run did not succeed. After a lost write response, or an error reply that does not show the write had no effect, the run reports an unknown outcome and the engine issues no automatic second write. Cancelling a step or run never abandons a dispatched call without recording its outcome. No new request for a run begins sending after its cancellation is acknowledged, including when cancellation races with a committed dispatch reservation. After worker ownership is lost, a replacement cannot dispatch while the previous worker or its tool processes might still dispatch. A restored database starts paused, even if nobody announced the restore or the service kept running, until its history is shown to be complete or an operator acknowledges the loss. Two histories with the same transaction count cannot substitute for each other, even during an uncertain commit or restore. A previously dispatched write is never replayed automatically, even if the backup predates its dispatch, and a run cancelled after the backup never starts. After an acknowledged loss, retrying a request key whose run was lost fails, even if a fresh client retries it after receiving the new epoch. |
| R11 | Keep operational credentials and private data out of authoring and diagnostics. | A test token appears in none of the recipe exports, previews, logs, errors or run summaries. Raw tool payloads are excluded from routine inspection. Only explicitly selected outputs are returned to an authorized caller. |
| R12 | Own all private state within one workspace. | With two synthetic workspaces using the same names, each can access only its own connections, revisions, jobs, runs and outputs. A recipe cannot select a workspace or launch a server. |

All authoring and operational commands must offer machine-readable results,
documented exit codes and a non-interactive path. A release candidate passes
only when an agent passes the [authoring and editing exercises](plan.md#agent-exercises)
using the shipped interface and an operator can demonstrate the live workflow.

For the private MVP, the project owner accepted the route-scoped
public-release gateway as sufficient GitHub integration evidence on
2026-12-18. The verification used the actual upstream MCP binaries, public
GitHub release data, a synthetic restricted credential, and a disposable
Filesystem export volume. The [acceptance report](acceptance.md) records
the release decision. Production deployments review the credentials and
repositories for their own connections.

## Graph extensions after the MVP

Each child step invocation has its own history and outcome, even when many
items use the same subgraph. Each step executes at most once per invocation of
its graph. Concurrent paths require a join before converging on a common step.
Authorizing a repeated write identifies the graph-qualified step and bounds
its total invocations per run. A partial batch
failure preserves completed writes and reports an unknown outcome if any
dispatched write is unresolved. Calls already dispatched by other invocations
settle and record their outcomes. Dependent writes require successful
completion of their prerequisites.

## Custom Python nodes after the MVP

Each `@node` invocation runs in a fresh `micropython-wasm` sandbox. The
function receives only its declared JSON arguments and returns a JSON value.
Provider access stays in visible MCP steps. Validation rejects references
outside the function and syntax that MicroPython does not support, without
calling the function. Every fixture test, including those rerun for
publication and upgrades, runs the function in the same sandbox and cannot
substitute its result. An unsupported MicroPython feature, invalid result or
resource limit must fail the step before any dependent tool runs. There is
no fallback to host Python.

## Conditions for shared hosting

These are launch requirements for a multi-tenant service. The private MVP
needs only the ownership and access boundaries above.

| ID | Required before hosting unrelated customers together |
| --- | --- |
| S01 | Authenticate people and service accounts, check workspace membership and separate rights to view, publish, execute and administer connections. Revocation applies to queued work. |
| S02 | Enforce isolation across storage, workers, secrets, filesystem access, caches, logs and exports. Verify it under concurrent requests and worker reuse. |
| S03 | Limit concurrency, runtime and storage per tenant. A busy tenant must leave execution capacity for others. Meter consumption by workspace. Recover lost worker leases without allowing stale dispatch or replaying unresolved writes. |
| S04 | Audit privileged actions and support tenant-specific export, retention, deletion and recovery with tested procedures. |
