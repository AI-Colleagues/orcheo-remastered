# Supabase persistence contract

## Status and boundary

This is the contract for review before enrolling a persistence integration.
It does not install a function, grant access, or enable a Supabase connection.
The synthetic checks model the contract; they do not certify a hosted project.
No workflow may use arbitrary SQL as a typed write. Supabase MCP's
`execute_sql` accepts SQL, and project selection alone neither narrows the
underlying credential nor restricts statements. SQL calls do not share a
transaction: never send BEGIN, a mutation and COMMIT as separate tool calls.

Use one reviewed operation with one database transaction per call. Prefer a
preinstalled, restricted database function exposed through a separately
reviewed typed tool. Installation and schema changes belong to an operator
change process outside workflows. An atomic statement is acceptable only if
it enforces the same authorization, lifecycle and conflict rules under
concurrency. A function invoked through unrestricted execute_sql does not
remove the caller's ability to run other SQL. If the available transport cannot
enforce the restricted interface, do not enable writes.

## Authority and interface

Bind a connection to one approved project and application scope, with a
separate read credential where feasible. The service derives scope from the
authenticated principal; a workflow cannot select a project, tenant, role,
table, function or SQL text. Enforce scope on every read and write, including
lookups by ID. Review database grants, row policies and function execution
privileges: deny direct table writes, schema changes and access to other
scopes. Restrict function search paths and revoke default public execution;
if using a definer function, review its owner and explicit authorization.
Do not use a broad service-role key or account token as a scoped credential.

The proposed first operation is `put_record`: `resource_id` and
`operation_key` are 1–128 ASCII letters, digits, underscores or hyphens;
`generation` is an integer from 1 to 2^53−1; `value` is a string of 1–1024
Unicode code points without NUL or unpaired surrogates. Reject unknown fields.
No free-form SQL, arbitrary filters, bulk operations, deletion or lifecycle
changes. Return
only a stable record ID and status. A separate `get_operation` read accepts
`resource_id` and `operation_key` and returns the stable ID and canonical
content digest or a scoped not-found result. Review schemas, limits, data
classification, authorization and read-only hints before pinning the tools.
The write must be classified as a write and receive revision specific approval.
The read must have no side effects. These names describe the proposed adapter
interface; they are not built-in Supabase MCP tools.

## Transaction and lifecycle

In one database transaction, authenticate the scope, lock the scoped resource
row, check that it is active and its generation equals the supplied generation,
then insert the record and its operation receipt together. Enforce a unique
key on `(scope, resource_id, operation_key)`. Compute a digest on the server:
SHA-256 of compact ASCII JSON for `["put_record", generation, value]`,
with non-ASCII characters escaped as in Python's `json.dumps` with
`ensure_ascii=True` and `separators=(",", ":")`. An existing
key with the same digest returns the original ID without another mutation;
different content is a conflict. Reject missing or stale resources before any
mutation. Keep receipts and uniqueness for the supported retry and recovery
period; do not silently reuse expired keys. A stable key identifies one
logical operation across attempts and is distinct from Orcheo's run request key.

Lifecycle changes use a separate administrative authority and acquire the
same resource lock. Closing or changing a resource advances its generation;
old requests cannot write after the change commits. Never recreate a resource
with an old generation. Keep tombstones or equivalent generation history.
Reopening requires a new generation and review. Reads of existing receipts may
remain available to an independently authorized reader after closure.
Do not include external side effects in the transaction or promise exactly once
delivery outside the database.

## Unknown outcomes

After dispatch, a lost reply or error leaves the write unknown. Orcheo does not
automatically repeat it. Inspect the authoritative primary using the same scope,
resource and operation key; compare the receipt digest with the intended
operation. A matching receipt confirms the committed effect; a different digest
is a conflict requiring investigation. A missing receipt alone is not proof of
no effect: the original request may still be running or the read may lag.
Quiesce or fence the original operation and establish a fresh authoritative
read before deciding on a new attempt. If that cannot be established, leave
the outcome unknown and escalate to the operator. A deliberate, newly approved
attempt after reconciliation uses the same operation key and content; never
invent a new key to bypass a conflict. Retain the original run evidence.

## Credential and connection review

For a future inspection integration, Supabase MCP requires the approved project
reference and `read_only=true`, with only required feature groups, for example
`https://mcp.supabase.com/mcp?project_ref=YOUR_PROJECT_REF&read_only=true&features=database`.
The current connector rejects query strings on new connections via
`check_connection_url` for probe, add and declarations. This example cannot be
enrolled through Orcheo today. Existing connections may retain queries, but
they are not a supported creation path for a scoped connection. Keep inspection
disabled until a separately reviewed mechanism safely supports and validates
these options (ORCH-137). Never remove the options to make enrollment work.
Use a scoped OAuth grant limited to the specific project with `database:read`
and no `database:write`; add other scopes only when required. Supabase states
that `project_ref` limits the session, while the grant limits token authority.
For scoped OAuth apps, select specific projects and verify member permissions;
dynamically registered clients do not use scoped grants. `read_only=true`
causes database SQL to run as a read-only Postgres user. Neither URL options
nor tool hints replace database grants or establish table-level isolation.
Limit the connection's enabled tools to reviewed reads; the SQL option does
not make other administrative tools safe.
The proposed write adapter needs its own narrowly scoped credential with only
the reviewed function permission; do not reuse the inspection token. If that
credential and enforcement cannot be provisioned and verified, keep writes
disabled. Never put tokens, SQL, private values or connection secrets in
workflow source, fixtures, logs or diagnostic messages.

Sources: [Supabase MCP configuration](https://supabase.com/docs/guides/ai-tools/mcp)
and [scoped OAuth access](https://supabase.com/docs/guides/integrations/build-a-supabase-oauth-integration/mcp-scoped-access).
