# Direct Stalwart mail

Orcheo connects to Stalwart directly using OAuth for IMAP and SMTP submission.
The Connections page enrolls an operator-configured mailbox. Existing adapter
connections remain supported.

## Register the client

In Stalwart, register a client with ID `orcheo` for new enrollments. Enable the
authorization code and refresh token grants, S256 PKCE, and the
`urn:ietf:params:oauth:scope:mail` and `openid` scopes. Register the exact
callback URI formed from the Orcheo public URL and
`/connections/oauth/callback`. A public client is the default. New enrollments use a public client.

For a local console using `http://localhost:5230`, register
`http://localhost:5230/connections/oauth/callback` for client `orcheo`.
The hostname, scheme, port and path must match the authorization request.
If the registration requires a loopback IP, set `ORCHEO_PUBLIC_URL` to
`http://127.0.0.1:5230`, register the callback with that address, restart
the API and worker with the updated environment, and open the console at
that address. Register the actual public HTTPS callback for production.
Stalwart must have the client registered before starting a new sign-in.

See the Stalwart guides for [client registration](https://stalw.art/docs/auth/oauth/clients/),
[authorization](https://stalw.art/docs/auth/oauth/authorization/) and
[mail protocols](https://stalw.art/docs/auth/oauth/mail-clients/).

The browser must reach Stalwart's `/login` and the Orcheo callback. API and
worker hosts must reach the HTTPS `/auth/token`, `/auth/userinfo` and
`/auth/revoke` endpoints. Workers also need access to IMAP and SMTP submission.
Use certificates trusted by the host and matching the configured names.
Configure Orcheo's public URL and credential encryption key on the API and
worker hosts. Keep the key stable and protect it with the same controls as other
Orcheo credentials.

## Enroll a mailbox

In Connections, select **Connect Stalwart**, enter the HTTPS server URL and
sign in. After consent, confirm the email address returned by authenticated
UserInfo. Orcheo requires a valid email and stable subject and binds the
connection to the issuer and subject. Signing in again requires the same
subject and address. If an address has been reassigned, create a new
connection and review and publish replacement revisions.

The connection card shows the confirmed mailbox. An enrollment awaiting
confirmation shows **mailbox pending**; **Details** shows its mailbox state
and IDs. Existing direct connections show the address from their validated
legacy profile once their subject is confirmed. An unavailable profile is
reported in Details.

After confirmation, Orcheo discovers IMAP and SMTP settings from the configured
issuer's `/mail/config-v1.1.xml` using Stalwart's
[Mozilla autoconfig](https://stalw.art/docs/server/autoconfig/). The issuer needs
working HTTPS and a trusted certificate. Mailbox domains do not need discovery
records. The advertised hosts may differ from the OAuth issuer and from each
other. Orcheo prefers STARTTLS for SMTP and implicit TLS for IMAP when both
modes are advertised. STARTTLS must succeed before authentication.
Discovery receives the email address, never the OAuth token. If settings are
missing, ambiguous or unsafe, check the issuer's HTTPS certificate and advertised
services, or configure explicit endpoints below and create a new connection.
When only SMTP 465 is advertised, Orcheo uses it. Set an explicit SMTP host,
port and TLS mode to use 587 instead.
All 17 mailbox operations are enabled for new connections. Workspace read
permission permits reads. Writes additionally require execute permission and
an exact-argument approval. Review the intended recipients before approving
a send. The two scheduling tools follow the same permission rules.

## Configure nonstandard endpoints

Set `ORCHEO_STALWART_ENDPOINTS` to the same JSON on the API and worker hosts
to override discovery or configure listeners manually. Keys are workspace ID and
canonical HTTPS issuer origin. For example

```json
{
  "ws_demo": {
    "https://mail.example.invalid": {
      "imap": {"host": "imap.example.invalid", "port": 143, "tls": "starttls"},
      "smtp": {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"}
    }
  }
}
```

IMAP and SMTP support `starttls` and `ssl` with certificate verification.
An explicit host uses IMAP 993/ssl or SMTP 587/starttls for omitted fields.
Without a host, port and TLS fields override discovered settings. For trusted
private mail endpoints set `allowPrivate` to true and specify the host for
each private protocol. Restrict network egress to those endpoints.
STARTTLS must succeed before authentication. Optional folder
settings include `draftsFolder`, `sentFolder`, `archiveFolder`, `trashFolder`,
`junkFolder` and `inboxFolder`.

Endpoints are pinned when the mailbox is confirmed. Existing connections
retain their original endpoints, including issuer based defaults in earlier
enrollments. To use discovery or changed endpoints, create a new connection
and confirm the mailbox again. Existing connections retain their pinned restrictions, including configured
operations and recipients. The old `ORCHEO_STALWART_POLICIES` setting remains
in effect for those enrollments. Disconnect affected connections before
changing their configuration so revocation can use the old settings. To move
to the new defaults, enroll a new connection, confirm its address, review and
publish replacement revisions, and repoint triggers with their write approvals.
Verify reads and an explicitly approved send to a test recipient before
retiring the old connection. Confirm revocation. If revocation cannot be
confirmed, revoke the grant in Stalwart's Connected Applications.
Unconfirmed grants remain encrypted and unusable until confirmation.
Disconnect or remove an abandoned connection to attempt revocation.

Transient mail connection failures and command errors do not require a new
sign-in. If a dispatched write has an unknown outcome, reconcile it before
submitting another write.

Signed message, attachment and cursor IDs belong to one enrollment. Refreshing
tokens preserves that enrollment. Search again to obtain new IDs after creating
a new connection. A previously used idempotency key cannot be reused under a
new enrollment for the same mailbox. Reconcile any uncertain send against the
original mailbox before deliberately submitting a new operation with a new key
and write approval.

## Existing client IDs and connections

Existing `ORCHEO_STALWART_MAILBOXES` profiles and direct connections retain
their configured client IDs, addresses, endpoints and permissions. Keep their
configuration and registered clients available while those connections are in
use. Existing adapter connections also remain supported.

Sign-in ignores domain letter case when comparing a legacy profile address with
UserInfo. The local part must match exactly. Keep the configured profile
unchanged to preserve its policy digest.

To migrate a legacy direct connection, register `orcheo` as described above.
Configure any required endpoint overrides for the workspace and issuer. Enroll a new connection using the server URL and confirm the
address. Review and publish replacement revisions, then repoint triggers with
their write approvals. Verify reads and any explicitly approved send to a
permitted test recipient. Disconnect the old connection after reviewing its
impact and confirm revocation. Remove the old client and profile only after
all dependent connections have been retired. Check the original mailbox or
delivery records before retrying any uncertain send.

## Migrate from the adapter

Create a direct connection with a new alias and package. Review and publish
replacement revisions using the new tools, and update triggers to the
reviewed revisions. Verify reads and an explicitly approved send to an
allowed test recipient. Disconnect the adapter connection after reviewing
its impact. Existing revisions retain their original connection and cannot
be silently redirected. If a send has an unknown outcome, check the mailbox
or Stalwart delivery records before deciding whether to send again.


## Direct agent calls

The MCP tool list contains the enabled operations across the caller's workspace
connections. Use list_connections to identify a connection. Pass its ID as
connection and the operation fields as arguments. Read access is required for
all calls and execute access is required for writes.

For a write, choose a fresh requestKey of 16 to 128 letters, digits, underscores
or hyphens. Call the tool with preview=true. Review the arguments and returned
recipients with the user, then repeat the call with the same requestKey and
the returned approval. Reply, draft-send and invitation recipients are resolved
from the mailbox and checked again at dispatch. A changed recipient requires
a new preview. Repeating an identical approved request returns its recorded
result. An unknown result requires mailbox or delivery-log reconciliation.

Workflow sends, drafts and forwards must specify literal recipients in the
reviewed revision. Reply, draft-send and invitation response recipients come
from mailbox content, so workflow dispatch withholds those operations. Use
the direct tool preview to review and approve their resolved recipients.

## Schedule a send

Prepare and review a one-off workflow containing exactly one send_email call
on the selected connection. Preview the revision with the intended inputs.
Call send_email with the same arguments and a schedule containing the recipe,
revision, inputs, preview approval and an offset-aware ISO timestamp within
30 days. Preview this request and submit its approval as for any write.
The response contains the trigger ID and pending status.

list_scheduled_emails shows schedules created by the current actor.
Listing requires read access and cancellation also requires execute access.
Both tools remain available after the mailbox connection is disabled or removed.
Preview cancel_scheduled_email with the ID, then supply the returned approval.
A pending schedule or queued run can be cancelled. A running or completed
send is reported as dispatched_or_unknown. Check delivery records before
considering another send. Cancellation cannot recall mail. Generic run
cancellation cannot cancel managed sends. Use the signed schedule cancellation
operation as the creating actor.
To remove the closed schedule, set `remove: true` in both the cancellation
preview and submission. This lets a workflow publisher delete the workflow
afterward even if the creator lacks publish access. Historical activity stays
private to the creator. A running send cannot be removed until it finishes.

A workspace pause waits for admitted direct mailbox writes to settle. New
direct writes, including workflow writes, return WORKSPACE_PAUSED until
execution resumes. Reads and previews remain available.

## INBOX arrival notifications

The supervised worker polls each enabled, signed-in direct Stalwart connection
with `search_emails` permission every 15 minutes. Beat queues the scan and the
worker uses the connection's OAuth credentials and configured IMAP endpoint.
Keep both services running and allow the worker to reach IMAP. The first
successful scan records the current INBOX UID boundary without notifying for
existing messages. A changed UIDVALIDITY establishes a new boundary in the same
way. A failed scan leaves the boundary unchanged and retries with backoff.
Large backlogs are processed in bounded batches on subsequent scans.
Successful scans retain 15-minute slots without accumulating provider latency.
Beat checks once per minute; worker load can delay a scan. Missed slots are skipped.

Agents with read access can subscribe to `orcheo://mail/arrivals` using MCP
2026-07-28 over HTTP or stdio. Updates carry the resource URI and subscription
ID only. Read the resource or call `list_mail_arrivals` for metadata. Pass the
returned `cursor` as `after` to continue, and keep it across reconnects. The
history contains connection ID, UIDVALIDITY, UID and observation time.
It contains no sender, subject or message content. Use the existing mailbox
read tools with their own permissions if message content is needed.

Visibility follows the current workspace grant and enabled, signed-in
connection policy. Disconnecting or revoking a connection stops polling and
hides its history. Reauthorize the same connection to resume from its last
checkpoint. A new enrollment starts with a fresh baseline. After a workspace
restore, discard old cursors and read the history again. Notifications are
wakeups, so read from the saved cursor after any interruption.
