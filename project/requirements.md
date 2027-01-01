# Orcheo product requirements

**Status** Private MVP in progress: M0–M4 verified on 2026-12-18; remote servers, schedules and webhooks, agent notifications and public access remain before release · [Acceptance report](acceptance.md) · [Technical design](design.md) · [Delivery plan](plan.md)

Orcheo turns selected tools from Model Context Protocol (MCP) servers into
repeatable workflows. A person or an AI agent writes a workflow that names the
tools, supplies their arguments and connects their results. An operator can
review that workflow, run a specific revision and see what happened.

The primary product experience is editing one Python file. Orcheo uses
LangGraph's graph-building vocabulary so authors can review nodes and
edges separately. A compiler reads the file's abstract syntax tree (AST)
without importing or executing it. LangGraph runs the resulting graph
without requiring a language model.

## What the first release should prove

A maintainer wants the latest GitHub release notes available to a documentation
build. They give an agent the repository name and an approved export directory.
The agent finds two nodes, connects the release body to a file write and tests
the workflow against a sample release. The maintainer reviews the destination,
authorizes the write and gets a run record containing the release tag.

Later, the maintainer asks for a different filename. The agent changes one
argument, updates the expected destination in the test and publishes a new
revision. The old run still explains exactly which workflow wrote the old file.
If a release has no notes, the existing file must remain intact.

The maintainer also tracks releases in Linear. In the console they add
Linear's hosted MCP server by its URL and sign in. Orcheo lists every tool
the server offers and treats the tools the server marks as read-only as
reads. An agent writes a workflow that turns the latest release into a Linear
issue, tests it with fixtures and publishes it. The maintainer reviews the
issue write and approves it once, on a webhook trigger that GitHub calls
whenever a release is published, so each release files its issue with
nobody watching. Weeks later Linear changes the arguments of its issue
tool. The next triggered run stops before calling that tool, the trigger
pauses, and Orcheo notifies the agent. The agent updates the workflow,
publishes a fix and points the trigger at the new revision with that
revision's approval. The maintainer does all of this from a browser and an
agent session, through the public HTTPS address of their own Orcheo server.

## Product vocabulary

| Term | Meaning |
| --- | --- |
| Node package | A versioned selection of tools from one MCP server. A curated package has reviewed descriptions, schemas and examples. A remote server's package is generated from the tools the server lists. |
| Node definition | A reusable operation, either a registered MCP tool or a custom `@node` function defined in the workflow and run in MicroPython. |
| Local server | An MCP server that the worker launches on the Orcheo host from a curated, pinned build, inside a sandbox. |
| Remote server | An MCP server that its provider runs, reached over HTTPS with the Streamable HTTP transport. |
| Connection | A workspace's configured access to a server, with a stable connection ID, its permitted tools, a policy version and its credential: a reference to a host secret for a local server, or a sign-in for a remote server. An alias names one connection at a time. |
| Sign-in | The OAuth tokens or static token that a remote connection presents to its server. Orcheo stores them encrypted and never returns them. |
| Tool fingerprint | A hash of a tool's name, input schema, output schema and read-only hint. A step that calls a remote tool pins its fingerprint. |
| Event | A record of a run reaching its final state, with the code of any failure, or of a trigger pausing, which agents receive as a notification. |
| Trigger | A schedule or webhook that starts runs of one revision with the write approval stored on it. |
| Firing | One time a trigger was due or received a delivery, recorded with the run it started or the reason it started none. |
| Policy version | A never-reused version of a connection's reviewed restrictions. |
| Workflow | One Python source file with input declarations, node definitions, named steps and a root graph whose name identifies the workflow. |
| Step | A named use of a definition with bound arguments. The first argument to `add_node` is its stable ID. |
| Step invocation | One execution of a step. Repeated child steps have distinct invocation identities within a run. |
| Binding | The connection ID and policy version that a step uses in a revision. |
| Pin | A resolved fact that the workflow source does not determine: a step's package version, contract and any tool fingerprint, or its binding. |
| Route | The execution order, branches and joins declared by the graph's edges. |
| Revision | An immutable published workflow with its exact node contracts, bindings and passing fixtures. |
| Lock file | The pinned resolution context of a revision or candidate revision, used for offline review and editing. |
| Plan digest | A hash of an execution plan and its reviewed pins. Accepting pin changes names it. |
| Write set | The write steps that a run request authorizes. |
| Write approval | The workspace, workflow ID, revision ID and plan digest that a run request or a trigger names to authorize its write set. It is valid for that revision of that workflow alone. |
| Request key | A submission identifier containing its originating restore epoch and a random ID. Retries reuse the entire key. |
| Run | One execution of one revision with a particular set of inputs. |
| Workspace | The boundary for ownership and access. One workspace corresponds to one tenant. |

## Scope decisions

The MVP serves a single trusted team in a private deployment. Agents
and people can author and test locally. A deployment operator configures
connections and controls live execution. A person may perform both roles,
and may do all of it through the web console and agents rather than a shell
on the host.

| Capability | MVP | Later |
| --- | --- | --- |
| Authoring | Single-file Python dialect of the LangGraph Graph API, AST compiler, CLI, MCP server and offline tests | Editor integrations |
| Integrations | The curated Filesystem package and the bundled browser server, which reads public web pages, run on the host, and any remote MCP server reached over HTTPS with OAuth or a token, using the tools and read-only hints that server publishes | Reviewed restrictions for popular remote servers, moving a remote connection or its alias to another server, and local servers added without curation |
| Execution | Manual, scheduled and webhook-triggered runs of sequential graphs of MCP calls | Branches, parallel joins, bounded iteration, custom nodes in `micropython-wasm`, and other trigger sources |
| Operations | Revision history, run inspection and cancellation through the web console and MCP server, and notifications of run outcomes to agents | Notifications to people by email or chat, and richer recovery tools |
| Hosting | One private workspace on a Linux host, served over public HTTPS behind a TLS reverse proxy with Orcheo's own sign-in | Shared SaaS with identity, tenant isolation and quotas |

Orcheo includes a [web console](../README.md#web-console) through which
people publish and run workflows and manage triggers and users, and an
[MCP server](../README.md#mcp-server) through which agents author, publish,
run and operate them. Both act through the API with the permissions of a
grant. The CLI sets up and administers the host and checks workflows offline,
and has no commands to publish, run or manage triggers. People sign in with an access
token or a code emailed to the address on their grant, and agents connect
with a token or with OAuth, approved by a signed-in person. Because the API
is served on the public internet, that sign-in is its only access control.

For remote servers the MVP trusts the provider. Orcheo cannot inspect or pin
what a hosted server runs, so it relies on the tool list the server
publishes, including each tool's `readOnlyHint`. A tool the server marks
read-only runs without a write approval. A provider that mislabels a write
as read-only can therefore make a write run without one. The project owner
accepted this risk on 2026-12-21. Agents keep workflows working as providers
change their tools: a changed tool stops the run before the call, Orcheo
notifies the agent, and the agent publishes a corrected revision.

Both bundled browser tools require write approval because URLs and script
arguments can send run data to public hosts. Earlier browser read revisions
must be resolved and published again under the write policy before running.

A drag-and-drop editor is outside the product scope. The MVP also excludes
arbitrary scripts, self-installing servers, an open package marketplace,
recurring billing and autonomous tool selection during a run. The one
exception to arbitrary scripts is `browser.run_script`, which runs the
literal JavaScript that a workflow gives as its `script` in each web page the
step opens, inside the bundled browser server.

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
| R06 | Compile, preview and test offline without executing workflow source on the host. | With the network disabled and no credentials, an agent can inspect the route and possible writes and assert exact calls using fixtures, including zero write attempts on expected failures. Changing only the tool or connection fails the original fixture, including a changed connection ID under the same alias when testing with a lock. An unexpected call fails the test even if it produces an error. Missing fixtures and unsupported syntax fail closed. No imports run, servers start or live calls occur. |
| R07 | Publish an immutable, reviewable revision. | Two changes based on the same revision cannot silently overwrite one another. A run can still select an earlier revision while its pins remain valid. Each package version remains immutable. After a catalog update or connection alias retarget, the fetched revision previews its pinned plan. An argument-only edit preserves its step-specific pins or reports a conflict, including when two steps using the same selector have different pins after a targeted refresh. A new workflow and any changed package version, binding or policy version require explicit acceptance of the reviewed plan digest. A change to the policy version alone invalidates the previously accepted plan digest. Publication may omit fixtures. When supplied, every fixture must pass and is stored with its inputs. At least one must expect the run to succeed, and successful fixtures together reach every write step. Runtime and server-build upgrades rerun stored fixtures and contract tests without changing any revision's pins. A revision with fixtures runs only with passing fixture evidence for the active runtime and server builds. All revisions require applicable contract evidence, including after a disabled connection is re-enabled. A remote server has no build to test, so steps that use one require no local contract evidence. The bundled browser server also has no local contract tests, except that once a runtime check finds that its Chromium doesn't start, revisions that call it don't run until a check on that runtime starts it. |

### Operate a workflow

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R08 | Require deliberate live execution. | A manual request names the revision and supplies valid inputs. It must explicitly authorize its write set with a write approval for the reviewed revision. Preview yields an approval only for the exact published source and revision lock. An approval for another revision fails, including the same revision number of another workflow, even when both have the same plan digest. With verified, unpaused history, repeating the same request key and payload returns the same run. Reusing the key for a different payload, including a different write approval, fails. A run started by a trigger uses the approval stored on the trigger, as R20 and R21 describe. |
| R09 | Check current access and tool compatibility. | Each server process is verified against the pinned contracts before its first call. Before every call, a disabled connection, revoked access, a received tool-list change notification or a lost subscription prevents the call, including changes between steps. No request begins sending after an applicable access revocation or disable is acknowledged. A server without notification support either has a tool list shown to be fixed for its build and launch settings or is checked again before each call. A failed prerequisite prevents subsequent calls. An absent, null, empty or whitespace-only release body never triggers an overwrite. |
| R10 | Preserve evidence when a run fails or is interrupted. | Inspection shows revision, step order, timing, outcome and safe failure details, and lists completed and unresolved writes first when a run did not succeed. After a lost write response, or an error reply that does not show the write had no effect, the run reports an unknown outcome and the engine issues no automatic second write. Cancelling a step or run never abandons a dispatched call without recording its outcome. No new request for a run begins sending after its cancellation is acknowledged, including when cancellation races with a committed dispatch reservation. After worker ownership is lost, a replacement cannot dispatch while the previous worker or its tool processes might still dispatch. A restored database starts paused, even if nobody announced the restore or the service kept running, until its history is shown to be complete or an operator acknowledges the loss. Two histories with the same transaction count cannot substitute for each other, even during an uncertain commit or restore. A previously dispatched write is never replayed automatically, even if the backup predates its dispatch, and a run cancelled after the backup never starts. After an acknowledged loss, retrying a request key whose run was lost fails, even if a fresh client retries it after receiving the new epoch. |
| R11 | Keep operational credentials and private data out of authoring and diagnostics. | Neither a test token nor a remote connection's sign-in appears in any workflow export, preview, log, error, event or run summary. Raw tool payloads are excluded from routine inspection. Only explicitly selected outputs are returned to an authorized caller. |
| R12 | Own all private state within one workspace. | With two synthetic workspaces using the same names, each can access only its own connections, revisions, jobs, runs and outputs. A workflow cannot select a workspace or launch a server. |

### Connect remote servers

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R13 | Connect a remote MCP server by its URL. | An administrator adds an HTTPS URL in the console and signs in with the server's OAuth flow or a static token. Orcheo lists every tool the server offers and allows all of them unless the administrator disables some. A workflow calls a remote tool as `server.tool`, like a curated one, and offline validation and tests work from the workspace's catalog snapshot without contacting the server. Plain HTTP URLs are refused. |
| R14 | Generate each tool's contract from the server. | Arguments are checked against the tool's input schema at compilation and before dispatch. A tool is a read only when the server sets `readOnlyHint` to true, and a write otherwise, including when the hint is absent. A result is the structured content when present, otherwise the reply's text, parsed as JSON when it is valid JSON. A reference to a result field that no output schema declares is checked at run time and fails before any step that depends on it. Agents search and inspect generated tools as they do curated ones. |
| R15 | Stop when a remote tool changes. | Publication pins each remote step's tool fingerprint. Before every call the worker compares the live tool with its pin. Any difference, including a changed read-only hint or a removed tool, fails the step before sending. Changes to tools that a revision doesn't call never block it. Resolving with a pin refresh reports changed fingerprints for review and requires acceptance of the new plan digest. |
| R16 | Keep sign-ins working and private. | Orcheo stores sign-in tokens encrypted, sends them only to the server they were issued for and refreshes them before they expire. A failed refresh fails the step before sending and marks the connection as needing sign-in, and the run's event carries `SIGN_IN_REQUIRED`. Signing in again lets existing revisions run without republishing. |
| R17 | Test remote writes with fixtures only. | No publication, upgrade or compatibility check calls a remote server. Publication and upgrades rerun stored fixtures. Any error reply or lost reply from a remote write after dispatch leaves its outcome `unknown`, because no reply is known to guarantee that nothing was written. |

### Run without anyone watching

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R20 | Run a revision on a schedule or a webhook. | Someone with execute access creates a trigger for one revision, with fixed inputs and, for a webhook, inputs taken from JSON fields of each delivery. A webhook verified by a signature or its own secret may also set equality conditions on other fields; one that takes a workspace API key sets none, and its workflow decides what to act on. A schedule fires at the times of a cron expression in its timezone. It skips a firing while the trigger's previous run is unfinished or execution is paused, and never makes up a missed firing. A webhook delivery is accepted only with a valid signature, secret or workspace API key that allows execution, starts at most one run per delivery ID, and is refused while execution is paused. Every firing is recorded with the run it started or why it started none. |
| R21 | Authorize unattended writes for one revision only. | A trigger stores the write approval from its revision's preview and authorizes exactly that write set. Publishing a new revision never moves a trigger; pointing it at the new revision requires that revision's approval. A trigger pauses, recording an event, when one of its runs fails or ends `unknown`, when its revision can no longer run, when its owner loses execute access and when a loss is acknowledged. Only someone with execute access resumes it, and each firing checks the owner's access again. A webhook secret is shown once, in the console, and never through the MCP server. |

### Work from anywhere

| ID | Requirement | Acceptance test |
| --- | --- | --- |
| R18 | Notify agents of outcomes. | When a run reaches a final state or a trigger pauses, Orcheo records an event in the same transaction, with the safe diagnostic code of any failure, such as a changed tool or an expired sign-in, and the trigger that started the run. An agent subscribed through the MCP server is notified within five seconds. An agent that reconnects reads every event after its cursor, and a cursor from before a restore is rejected with a diagnostic. Events carry IDs, states and safe codes, never inputs, outputs or credentials, and reach only callers with read access. |
| R19 | Serve the public internet directly. | The API runs on a production HTTP server behind a TLS reverse proxy that adds no access control of its own. Oversized, slow and excess concurrent requests are cut off at documented limits while signed-in requests keep being answered. Forwarded client addresses are trusted only from the proxy. Every route except sign-in, OAuth, discovery metadata, the remote sign-in callback, webhook deliveries and the console's static files requires a valid token. |

All authoring and operational commands must offer machine-readable results,
documented exit codes and a non-interactive path. A release candidate passes
only when an agent passes the [authoring and editing exercises](plan.md#agent-exercises)
using the shipped interface and an operator can demonstrate the live workflow,
including a workflow that uses a remote server, on the production host.

GitHub uses the hosted MCP server through an OAuth connection. The former
local GitHub integration was verified in M0–M4 and accepted on 2026-12-18.
The [acceptance report](acceptance.md) records that historical evidence.
Existing local GitHub pins require migration as described in the
[operator guide](../deploy/README.md#migrate-local-github-pins).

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
