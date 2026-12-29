> Historical contract. The standalone adapter is no longer distributed.
> Existing external connections retain their binding checks. New deployments
> use [direct Stalwart enrollment](../deploy/stalwart.md).

# Email adapter hosting and authorization contract

The implemented interface preserves the 17 legacy mailbox operation names.
OAuth enrollment uses an external authorization server and operator-bound
subjects, as described in the [operator guide](../deploy/mail-adapter.md).
Account administration and scheduled sends use the separate control and
trigger interfaces. The sections below retain the original inventory and
proposals for context.


**Status** Implemented as a separately hosted adapter and integrated remote
connection. The sections below retain the original design and acceptance
criteria. See the [operator guide](../deploy/mail-adapter.md) for the actual
commands, supported operations and limitations. The [legacy inventory](legacy-email-inventory.md)
documents the source behavior and intentional compatibility changes.
The [remote server design](design.md#remote-servers)
and [operator guide](../deploy/README.md#remote-mcp-servers) describe existing
Orcheo capabilities. The additional controls below are release gates for the
mailbox integration.

## Hosting and trust

Operate a separately deployed HTTPS Streamable HTTP MCP mailbox adapter.
Its operator owns the provider connection, IMAP/SMTP or provider credentials,
mailbox allowlist, recipient policy, protocol timeouts and secret storage.
Orcheo is a client of that adapter, using a remote connection with OAuth or
a mailbox-specific static access token. OAuth subjects are bound to mailboxes
by the adapter operator. The adapter does not share the Orcheo
database or host filesystem. Deploy it behind TLS with a fixed, reviewed
origin and restrict egress to approved provider endpoints. The adapter must
validate TLS identity and protect against private-address access and DNS
rebinding when connecting to external mail hosts. Provider-specific OAuth
refresh, where supported, belongs to the adapter.

The adapter is trusted to enforce authorization, classify effects and protect
mail data. Orcheo checks tool fingerprints and write approvals, but cannot
inspect the hosted adapter build or prove its hints truthful. Review the
adapter build, tool list and policy before enabling it. An ordinary remote
connection alone does not establish mailbox authorization. The proposed
enrollment and dispatch checks below must exist before any mailbox is enabled.
The sign-in email sender is a separate facility and supplies no mailbox access.

## Identity and enrollment

An authorized operator explicitly approves one tuple of workspace ID,
immutable mailbox ID and adapter origin. The mailbox ID denotes one provider
account, not an address that can be silently reassigned. Create one Orcheo
remote connection per tuple, with a unique connection ID and a visible alias.
The connection's token is issued by the adapter for that tuple and a bounded
set of operations. It cannot authorize another workspace or mailbox. Mailbox
IDs and message IDs are identifiers, never credentials.

At enrollment, a trusted operator control plane verifies the adapter's
authenticated token binding against the server-owned workspace ID, immutable
mailbox ID and approved origin. Use a protected adapter administration channel
for this verification. Reject missing or mismatched bindings, shared tokens
and unapproved origins. Store only the encrypted token and non-secret binding
metadata in the workspace connection. The adapter stores a verifier and maps
the token to its own authoritative binding and policy. Never take the workspace
or mailbox authority from tool arguments, a caller header or message content.
The adapter authenticates and authorizes every request against that mapping,
including when a transport session is reused. Enrollment must not be possible
by an agent publishing a workflow. Generic remote connection enrollment does
not yet perform these mailbox-specific checks. The integration must recognize
the approved adapter origin and reject unbound connections to it, including
connections created through the generic remote path.

For this private deployment, access is shared by explicitly authorized
workspace actors with the applicable Orcheo permissions. An administrator
must explicitly enable each mailbox connection for the workspace. Publish
access permits reviewing bindings, and execute access permits running
authorized revisions; neither grants connection administration. This first
slice has no per-person mailbox ACL or end-user impersonation. Do not enroll
a mailbox if the workspace's publishers or executors must be kept from it.
Per-person grants would require separate enforcement at resolution and every
dispatch, including queued runs, before use in such a workspace.

The revision pins the connection ID and policy version for each step.
The adapter token selects exactly one mailbox, and tools omit workspace,
account and default-mailbox arguments. Missing, disabled or revoked bindings
fail closed. Alias changes, a default setting or removal of another mailbox
must never retarget an existing pin. A changed mailbox or origin requires a
new connection and a new reviewed revision. Enforce the binding on ID-bearing
operations too. Resolve an opaque message or attachment ID only within the
authenticated mailbox, folder and current UID generation, where applicable.
Reject mismatches before fetching content or making changes.

## Rotation, revocation and dispatch

Rotate a token for the same tuple through the adapter's protected control plane
and the Orcheo connection administrator. Verify the replacement binding before
switching the encrypted token, then revoke the old token at the adapter.
Use a bounded overlap only when needed. A credential-only rotation preserves
the connection identity and authority; never widen policy as part of rotation.
A changed permission set, recipient policy or mailbox authority requires a
new policy version or a new connection as appropriate, and renewed pin review
and write approval. The adapter must reject a stale policy binding rather than
silently apply a broader policy. Record the adapter policy version in protected
binding metadata, separately from Orcheo's connection policy version. Issue
tokens for that adapter version and reject them when it is superseded. Verify
the current binding before dispatch.

Disable the Orcheo connection to stop new dispatches and revoke the adapter
token to stop its use outside Orcheo. Adapter revocation must invalidate active
sessions and synchronize its final authorization check with the start of each
provider operation. Acknowledgment means no later provider operation can
start under the revoked grant. Orcheo uses its existing dispatch fence for
connection disable and actor revocation. A call already started may settle
after acknowledgment. Record its outcome conservatively and investigate any
uncertain write before a deliberate retry. Re-enabling requires a fresh valid
binding and current policy checks. Never substitute a different mailbox.

## Agent interface and proposed contracts

Use reviewed Orcheo workflows for all agent access in the first release.
Agents discover the adapter's tools through the workspace catalog, bind an
explicit connection, test with fixtures, publish a reviewed revision and submit
with its write approval. The existing MCP endpoint offers workflow operations
and does not proxy arbitrary mailbox calls. No direct compatibility facade
is planned for the first release. If a later facade is needed, it must submit
through the same authorization, revision and write gates, or define an
equivalent per-operation approval and durable dispatch contract. It must not
forward raw calls with a workspace credential.

The following examples illustrate the adapter boundary. The operator guide
describes the implemented enrollment commands.
Non-secret enrollment metadata might look like this:

```json
{
  "workspaceId": "ws_demo",
  "connectionId": "conn_mail_ops",
  "adapterOrigin": "https://mail-adapter.example.invalid",
  "mailboxId": "mbx_ops",
  "policyVersion": "mail_policy_1",
  "operations": ["search_emails", "get_email", "send_email"],
  "allowedRecipients": ["reports@example.invalid"]
}
```

This is a binding record, not a workflow input or an existing API request.
The adapter's trusted binding must agree with the workspace, mailbox, origin
and policy version. Do not expose the token or provider settings in catalogs,
locks or fixtures. A proposed MCP tool contract for a bounded search has
`readOnlyHint: true`, requires `folder` and `limit` (1–50), accepts an
optional opaque cursor, and returns bounded message summaries and a next
cursor. Search and fetch use read-only/PEEK semantics and do not mark mail read.
The send contract has `readOnlyHint: false`, rejects unknown properties, and
requires explicit `to`, `subject` and `bodyText`. The first contract allows
1–10 distinct ASCII address specifications, a subject of 1–200 characters
and a text body of 1–10,000 characters. Reject header line breaks and display
names in addresses. The adapter checks every recipient against its mailbox
policy before sending. The first send contract
supports only `to`; adding cc, bcc, attachments or HTML requires a separate
review of limits and disclosure policy.

An illustrative MCP call to the adapter has the following shape. The
authenticated connection selects the mailbox. Neither the arguments nor a
caller-supplied header can select a different one.

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": {
    "name": "send_email",
    "arguments": {
      "to": ["reports@example.invalid"],
      "subject": "Daily report",
      "bodyText": "Synthetic report"
    }
  }
}
```

This illustrates the adapter interface. Agents cannot call this
endpoint through Orcheo's MCP server directly.

```python
from orcheo import END, START, Input, StateGraph, state, tool

send = tool("mail_ops.send_email", connection="ops-mail")
graph = StateGraph(inputs={"summary": Input(str, min_length=1)})
graph.add_node("notify", send(
    to=["reports@example.invalid"], subject="Daily report", bodyText=state.summary
))
graph.add_edge(START, "notify")
graph.add_edge("notify", END)
workflow = graph.compile(name="mail-report", output={})
```

Here `mail_ops` is the package and `ops-mail` the explicitly selected
connection alias. A synthetic fixture step would contain the following fields.

```json
{
  "expectTarget": {
    "tool": "mail_ops.send_email",
    "connection": "ops-mail",
    "connectionId": "conn_mail_ops"
  },
  "expectArgs": {
    "to": ["reports@example.invalid"],
    "subject": "Daily report",
    "bodyText": "Synthetic report"
  },
  "returns": {"status": "accepted"}
}
```

The example is the `notify` entry in a fixture's `steps`, with
`inputs.summary` set to the synthetic text, `expectCalls: ["notify"]` and a
matching expected output. The connection ID comes from independent operator
review. A revision approval binds the revision and write steps, not the
resolved input values. The adapter must enforce recipient policy on the actual
resolved arguments at dispatch, even for scheduled runs. Review dynamic body
sources and data disclosure before approval. In the first slice permit only
literal approved recipients, and reject dynamic recipient expressions during
review or validation. A future dynamic-recipient policy needs its own review
and enforcement. SMTP acceptance means accepted for delivery, and can be
partial. Return a bounded, safe per-recipient outcome without exposing secrets.
Never automatically retry a write after dispatch if the result is ambiguous.

## Synthetic acceptance scenarios

Use an in-process fake adapter and fake provider with two workspaces and two
mailboxes. Count provider calls independently of workflow fixture assertions.
No real credentials, addresses, payloads or network services are needed.

| Scenario | Required evidence |
| --- | --- |
| Correct binding | A reviewed read and a separately approved send select only the pinned mailbox; the fake provider records the expected calls. |
| Cross-workspace or mailbox ID | A token or connection from the other workspace fails enrollment or dispatch. A foreign message ID fails before any provider read or write. |
| Default or alias changes | Change the preferred mailbox and retarget an alias. An old revision retains its original connection or fails if disabled. Missing selection is rejected. |
| Revocation and rotation | Rotate the same tuple, reject the old token, then revoke the mailbox grant while a run is queued. No subsequent provider call starts after acknowledgment. Exercise a send racing revocation and record any already-started outcome. |
| Recipient policy | An unapproved recipient or stale policy version is rejected before the fake send. A new policy version requires review. |
| Redaction | Seed distinct fake tokens, passwords, message text and attachment bytes. Scan responses, errors, logs, events, audit and routine run summaries. Only authorized, explicitly selected outputs may contain mail data; protect stored run payloads and restrict their access and retention. |
| Uncertain write | Simulate acceptance followed by a lost reply, partial recipient acceptance and failed Sent cleanup. Record unknown or explicit partial outcomes as appropriate, preserve completed effects, and issue no automatic second send. |
| Offline checks | Publication, fixture execution and compatibility checks never contact the adapter. Unexpected fixture calls fail closed. |

## Compatibility and later slices

The adapter deliberately omits the legacy private account form tokens,
implicit default selection, and direct mailbox MCP facade. Account creation,
credential tests, deletion and default preferences move to the operator
control plane. Legacy IDs are not authorization tokens. No local file writes
are implied by attachment download. Legacy scheduled-message storage and
idempotency keys do not transfer automatically. Use Orcheo triggers for
reviewed future execution; they do not guarantee exactly-once mail delivery.

The proposed operation boundaries follow the inventory. Account settings and
credential tests belong to administration, and account listing may expose
only the workspace's enrolled safe summaries. Folder, search, message,
thread, contact and event-detail reads require the selected mailbox's read
permission. Attachment reads require the same permission and separate size
limits. Marking read or unread, moving, copying, flagging, deleting, changing
labels and marking answered are writes. Draft creation and draft sending are
separate writes. Sending, replying, forwarding and responding to invitations
require send permission and validation of every derived recipient. Cleanup
after send is a separate effect. Scheduled-job listing and cancellation
remain deferred with the legacy scheduler.

Subsequent implementation proceeds in bounded slices.

1. Build the separately operated adapter's binding administration, token
   verification, revocation fence and synthetic provider tests. Add Orcheo's
   mailbox-specific enrollment and dispatch binding checks.
2. Add read-only folder, search, message, thread, contact and event-detail
   operations with bounded pagination and untrusted-content handling.
3. Add bounded attachment text and byte retrieval, followed by separately
   approved message organization and draft writes.
4. Add send, reply, forward, draft-send and invitation response with explicit
   recipient review, partial/unknown outcome handling and synthetic failure
   tests. Review cleanup separately from delivery.
5. Evaluate scheduled-job migration and any direct facade as independent
   changes. Do not import legacy pending sends or assume safe replay.
