# Orcheo product requirements

**Status** Proposed · [Technical design](design.md) · [Delivery plan](plan.md)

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
| Connection | A workspace's configured access to a server, including its permitted tools and any credential reference. |
| Recipe | One Python source file with input declarations, node definitions, named steps and a root graph. |
| Step | A named use of a definition with bound arguments. The first argument to `add_node` is its stable ID. |
| Step invocation | One execution of a step. Repeated child steps have distinct invocation identities within a run. |
| Route | The execution order, branches and joins declared by the graph's edges. |
| Revision | An immutable published recipe with its exact node contracts and connection bindings. |
| Run | One execution of one revision with a particular set of inputs. |
| Workspace | The boundary for ownership and access. One workspace corresponds to one tenant. |

## Scope decisions

The proposed MVP serves a single trusted team in a private deployment. Agents
and people can author and test locally. A deployment operator configures
connections and controls live execution. A person may perform both roles.

| Capability | MVP | Later |
| --- | --- | --- |
| Authoring | Single-file Python dialect of the LangGraph Graph API, AST compiler, CLI and offline tests | Editor integrations and an optional MCP interface for agents |
| Integrations | Curated GitHub and Filesystem packages | More popular servers, remote connections and managed authorization |
| Execution | Manual runs of sequential graphs of MCP calls | Branches, parallel joins, bounded iteration, custom nodes in `micropython-wasm`, schedules and webhooks |
| Operations | Revision history, run and step inspection through the CLI | Web console, notifications and richer recovery tools |
| Hosting | One private workspace with scoped data access | Shared SaaS with identity, tenant isolation and quotas |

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
| R04 | Check state references against explicit edges. | Values preserve their JSON types. Compilation rejects unknown endpoints, duplicate IDs, input collisions, unreachable steps, cycles and reads of unavailable results. Fixture and live runs use the same LangGraph execution path. |

### Check and publish a change

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R05 | Make errors repairable without guessing or parsing prose. | A misspelled argument produces a stable code, step ID, source location, expected name and a correction. Uncertain output paths are identified for runtime checking. |
| R06 | Compile, preview and test offline without executing recipe source. | With the network disabled and no credentials, an agent can inspect the route and possible writes and assert exact calls using fixtures, including zero write attempts on expected failures. Changing only the tool or connection fails the original fixture, including a changed binding ID under the same alias when testing with a lock. An unexpected call fails the test even if it produces an error. Missing fixtures and unsupported syntax fail closed. No imports run, servers start or live calls occur. |
| R07 | Publish an immutable, reviewable revision. | Two changes based on the same revision cannot silently overwrite one another. A run can still select the earlier revision. Each package version remains immutable. After a catalog update or connection alias retarget, the fetched revision previews its pinned plan. An argument-only edit preserves its bindings or reports a conflict. Changed package versions, connection bindings, policy versions or runtimes require explicit review. A change to the policy version alone invalidates the previously accepted plan digest. |

### Operate a workflow

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R08 | Require deliberate live execution. | A manual request names the revision and supplies valid inputs. It must explicitly authorize its write steps. Repeating the same request key and payload returns the same run. Reusing the key for a different payload fails. |
| R09 | Check current access and tool compatibility. | Pre-dispatch checks detect a disabled connection, missing tool or changed contract and prevent the affected call, including changes between steps. A received tool-list change notification or loss of a required subscription invalidates a pending check. Servers without notification support still require fresh checks. A failed prerequisite prevents subsequent calls. An absent, null, empty or whitespace-only release body never triggers an overwrite. |
| R10 | Preserve evidence when a run fails or is interrupted. | Inspection shows revision, step order, timing, outcome and safe failure details. After a lost write response, the run reports an unknown outcome and the engine issues no automatic second write. After worker ownership is lost, a replacement cannot dispatch while the previous worker or its tool processes might still dispatch. Restoring an older backup pauses execution until lost run history and request deduplication records are reconciled. A previously dispatched write is never replayed automatically, even if the backup predates its dispatch. |
| R11 | Keep operational credentials and private data out of authoring and diagnostics. | A test token appears in none of the recipe exports, previews, logs, errors or run summaries. Raw tool payloads are excluded from routine inspection. Only explicitly selected outputs are returned to an authorized caller. |
| R12 | Own all private state within one workspace. | With two synthetic workspaces using the same names, each can access only its own connections, revisions, jobs, runs and outputs. A recipe cannot select a workspace or launch a server. |

All authoring and operational commands must offer machine-readable results,
documented exit codes and a non-interactive path. A release candidate passes
only when an agent can complete the [editing exercise](plan.md#agent-editing-exercise)
using the shipped interface and an operator can demonstrate the live workflow.

## Graph extensions after the MVP

Each child step invocation has its own history and outcome, even when many
items use the same subgraph. Each step executes at most once per invocation of
its graph. Concurrent paths require a join before converging on a common step.
Authorizing a repeated write identifies the graph-qualified step and bounds
its total invocations per run. A partial batch
failure preserves completed writes and reports an unknown outcome if any
dispatched write is unresolved. Dependent writes require successful completion
of their prerequisites.

## Custom Python nodes after the MVP

Each `@node` invocation runs in a fresh `micropython-wasm` sandbox. The
function receives only its declared JSON arguments and returns a JSON value.
Provider access stays in visible MCP steps. An unsupported MicroPython
feature, invalid result or resource limit must fail the step before any
dependent tool runs. There is no fallback to host Python.

## Conditions for shared hosting

These are launch requirements for a multi-tenant service. The private MVP
needs only the ownership and access boundaries above.

| ID | Required before hosting unrelated customers together |
| --- | --- |
| S01 | Authenticate people and service accounts, check workspace membership and separate rights to view, publish, execute and administer connections. Revocation applies to queued work. |
| S02 | Enforce isolation across storage, workers, secrets, filesystem access, caches, logs and exports. Verify it under concurrent requests and worker reuse. |
| S03 | Limit concurrency, runtime and storage per tenant. A busy tenant must leave execution capacity for others. Meter consumption by workspace. Recover lost worker leases without allowing stale dispatch or replaying unresolved writes. |
| S04 | Audit privileged actions and support tenant-specific export, retention, deletion and recovery with tested procedures. |
