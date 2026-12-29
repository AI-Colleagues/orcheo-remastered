# Mailbox adapter operations

The mailbox adapter runs separately from the Orcheo API and worker. It exposes
an HTTPS Streamable HTTP MCP endpoint at `/mcp`. Agents access its tools through
reviewed Orcheo workflows. The sign-in email sender has no mailbox access.

## Configure an installation

Run the adapter on a separate host or in an isolated service account. Terminate
TLS at a trusted reverse proxy and expose `/mcp`,
`/.well-known/orcheo-mailbox-binding` and the OAuth protected-resource metadata
routes. Forward the Authorization header without logging it. Restrict ingress
to Orcheo and restrict egress to the reviewed mail and identity servers.
The adapter requires public mail-server addresses and validates TLS hostnames. It pins the checked address for each connection. Private mail
servers are unsupported.

Create an operator-owned JSON configuration outside the repository. This example
uses synthetic values. Supply secrets through the named environment variables.

```json
{
  "identifierKeyEnv": "MAIL_IDENTIFIER_KEY",
  "mailboxes": [{
    "workspace": "ws_demo",
    "mailbox": "mbx_ops",
    "settings": {
      "address": "ops@example.invalid",
      "imap": {
        "host": "imap.example.invalid",
        "port": 993,
        "usernameEnv": "OPS_IMAP_USER",
        "passwordEnv": "OPS_IMAP_PASSWORD"
      },
      "smtp": {
        "host": "smtp.example.invalid",
        "port": 465,
        "tls": "ssl",
        "usernameEnv": "OPS_SMTP_USER",
        "passwordEnv": "OPS_SMTP_PASSWORD"
      },
      "draftsFolder": "Drafts",
      "sentFolder": "Sent",
      "archiveFolder": "Archive",
      "trashFolder": "Trash",
      "junkFolder": "Junk",
      "inboxFolder": "INBOX"
    }
  }]
}
```

Use a random identifier key of at least 32 bytes. Keep it stable to preserve
message IDs. Never reuse a mailbox ID for a different provider account. A
changed provider account needs a new mailbox ID, token and reviewed connection.
SMTP supports `ssl` and `starttls`. Folder names must match the provider.
IMAP folder names and search terms currently require ASCII.

## Connect with OAuth

Configure a trusted OAuth authorization server for the adapter. Add an
`oauth` object to the private configuration above, using your own issuer and
introspection endpoint. These values are examples.

```json
{
  "oauth": {
    "origin": "https://mail.example.invalid",
    "issuer": "https://identity.example.invalid/realm",
    "introspectionEndpoint": "https://identity.example.invalid/introspect",
    "clientId": "mail-resource",
    "clientSecretEnv": "MAIL_INTROSPECTION_SECRET"
  }
}
```

The issuer must support authorization code with S256 PKCE, refresh tokens,
and either dynamic client registration or Orcheo's client metadata document.
Alternatively configure an OAuth client in Orcheo for this server. Configure
the authorization server to issue access tokens for the exact `/mcp` resource
with the `mailbox` scope. The authenticated RFC 7662 introspection response must
include `active`, `iss`, `sub`, `aud`, `iat`, `exp` and `scope`. The
introspection endpoint must share the issuer's HTTPS origin. Supply the
introspection client secret through the named environment variable.

An operator binds each issuer and subject to one workspace and mailbox on
this adapter. Different subjects can connect different mailboxes through the
same server. The subject comes from the authorization server, never from a
workflow argument. The operator chooses the allowed tools and recipients.

```sh
uv run --locked orcheo-mail-adapter oauth-bind \
  --issuer https://identity.example.invalid/realm --subject subject-one \
  --workspace ws_demo --mailbox mbx_ops --origin https://mail.example.invalid \
  --policy policy_v1 --operation search_emails --operation get_email \
  --operation send_email --recipient reports@example.invalid

uv run --locked orcheo-mail-adapter serve \
  --config /private/mail/config.json
```

Bind before signing in. The adapter requires a token issued after binding.
In the Orcheo console, add `https://mail.example.invalid/mcp` with a unique
package and alias, then sign in through the usual OAuth flow. Orcheo stores
and refreshes the encrypted token and verifies the mailbox binding before
listing tools. Repeated connections to the same URL can sign in as different
subjects. The same connection cannot be retargeted to a different mailbox.
Select the connection explicitly in each workflow and review writes normally.

The OAuth flow authorizes **Orcheo to the adapter**. The adapter still connects
to the mail provider using the configured IMAP/SMTP credentials. Gmail or
Outlook provider OAuth for those protocols is not implemented here.

The grant database contains policy records and write claims. Set
`ORCHEO_MAIL_GRANTS_DSN` through the operator's secret manager for every
adapter and administration process. It must point directly to PostgreSQL 17
or a session-mode pooler. The adapter creates the `orcheo_mail` schema on
first use. Use one database per installation, restrict database access to
the adapter operators and service account, and back it up securely. Use
`--database-env NAME` before the command to select another environment
variable. Never put the DSN in command history.

Existing SQLite installations must stop all adapter and administration
processes before switching. Reconcile writes that could be retried against
the provider and preserve the old database securely for audit. Do not reuse
old idempotency keys in the new database. Reissue grants and bind
subjects in PostgreSQL with new policy versions, then enroll new Orcheo
connections. Claims and grants are not automatically imported.
To revoke a subject, run `oauth-unbind --issuer ... --subject ...` against
the same grant database. Revoke the authorization-server session as well when
needed. Rebinding requires a new policy version and a newly issued token with
`auth_time` after rebinding. Configure the issuer to include `auth_time` in
introspection and sign in again with a fresh authentication when rebinding.
Policy changes invalidate older grants for that mailbox and require a new
Orcheo connection and reviewed revision.

### Static token alternative

Without the `oauth` configuration, the adapter accepts operator-issued static
bearer tokens. Generate a high-entropy token in a secret manager and enter it
at the prompt. The token must contain 32–256 URL-safe characters. Do not put
it in shell history or a configuration file.

```sh
uv run --locked orcheo-mail-adapter issue \
  --workspace ws_demo --mailbox mbx_ops --origin https://mail.example.invalid \
  --policy policy_v1 --operation search_emails --operation get_email \
  --operation send_email --recipient reports@example.invalid
```

Configure `ORCHEO_MAILBOX_ADAPTERS` on both the Orcheo API and worker before
enrolling either connection type. The value is operator configuration and must
match the adapter's origin and intended workspace and mailbox.

```json
{"https://mail.example.invalid": {"ws_demo": ["mbx_ops"]}}
```

## Administer accounts and grants

The operator commands below use the same private configuration and grant
database. Account listing returns IDs and addresses only. The test command
opens authenticated protocol connections without sending mail.

```sh
uv run --locked orcheo-mail-adapter accounts \
  --config /private/mail/config.json
uv run --locked orcheo-mail-adapter test \
  --config /private/mail/config.json --workspace ws_demo --mailbox mbx_ops \
  --protocol both
uv run --locked orcheo-mail-adapter revoke
```

Add or remove account configuration under operator control. Disable the Orcheo
connection and revoke its tokens before removing the account. There is no
mutable default mailbox. Connection aliases are display names and cannot
retarget an existing revision.

For static token rotation, issue a new token with the same mailbox, policy
version and permissions. Replace the token in the existing Orcheo connection,
then revoke the old token. Changing permissions or recipients requires a new
policy version. Issuing that version revokes older grants for the mailbox.
Create a new Orcheo connection and review a new revision. A revoked policy
version cannot be reactivated after all its tokens are revoked.

Revocation waits for an already-started operation to finish. Once revocation
returns, no new provider operation can start under that token. A timeout or
lost response after a write requires manual reconciliation. Inspect the
provider's Sent or Drafts folder before authorizing a replacement action.
SMTP acceptance does not guarantee delivery. Partial acceptance and failed
sent-copy or draft cleanup are reported separately.

## Workflow behavior and limits

The adapter lists only operations granted to the token. Read operations use
read-only selection and PEEK. Message, cursor and attachment IDs are signed
and bound to the workspace, mailbox, origin and policy version. IDs from the
earlier format or a changed policy must be obtained again. A changed
UIDVALIDITY invalidates old IDs. Search pagination can return an empty page with a next cursor when an
attachment filter scans its bounded window.

Direct sends and drafts accept up to ten total recipients, three attachments
and 500,000 decoded attachment bytes. Recipients must match the grant's
allowlist. Direct recipient arguments must be literals in published workflows.
Reply recipients and invitation organizers come from untrusted mail and are
checked against the same allowlist. Review the message source and the entire
allowlist before approving a derived-recipient operation. Forwarded attachments
are size limited. Bcc is omitted from outgoing headers.

Optional idempotency keys on `send_email` and `save_email_draft` are scoped to
workspace, mailbox and operation. An interrupted claim blocks replay. Claims
are retained in the grant database until an operator reconciles them. Never
remove a claim to retry an uncertain send without checking the provider.

Use a one-off Orcheo schedule with DTSTART and no RRULE to send later.
Select the published send revision and fixed inputs, and approve its writes.
Fixed inputs for mailbox workflows are encrypted in trigger storage and
omitted from trigger responses. Enter them again to replace them or to review
a new revision. API and MCP callers must also supply fixed inputs when
re-pointing a protected trigger. Webhook previews withhold resolved inputs.
Protected input validation paths are withheld from previews and firing records.
Review selected workflow outputs carefully because authorized run inspection
can show them.
List schedules with `list_triggers` and cancel a pending schedule with
`update_trigger` to pause it or delete the trigger. Inspect queued runs before
cancelling them separately. Pausing a schedule cannot undo a send already
started. Legacy pending sends are not imported automatically. A schedule
does not guarantee exactly-once delivery.

Mail content, HTML, attachments and event fields are untrusted data. The adapter
never visits extracted links. PDF extraction is bounded to 50 pages in a
resource-limited subprocess. Portable IMAP supports flags and folders.
Gmail labels require the X-GM-EXT-1 extension. Moving and permanent deletion
require the appropriate server capabilities. Folder moves and batch operations
can partially succeed. The adapter retains the draft after partial sending and
only attempts removal after acceptance when UIDPLUS is available.
An unsuccessful or uncertain batch mutation returns an MCP error. Orcheo marks
the dispatched write unknown. Inspect the mailbox and per-item statuses before
retrying. Thread reads include ancestors and related replies found in the
bounded scan of the selected and sent folders. Saved drafts retain their
plain-text and HTML alternatives when sent. Invitation replies preserve the
event sequence and supported recurrence IDs. Unsupported or ambiguous
instances are rejected before sending.
Search may return an empty page with a continuation cursor when traversing
sparse UID ranges or reaching its per-page budget. Follow the cursor to continue.
Each page allows 16 search and fetch commands, 8,000,000 inbound bytes
including unsolicited responses and literals, and 4,096 response lines. A
10-second deadline covers connection setup, login, selection and search together,
including partial socket responses. This leaves time for HTTP overhead within
the default 30-second client deadline.
Search parsing runs in a subprocess bounded by the remaining deadline. Sections
with more than 256 encoded-word markers or 128 Content-Type markers are
rejected before parsing. A failed parse keeps the message eligible for a later
page. If it is the first message, the request fails. An administrator may need
to correct the message before that search can continue.
If a later search or fetch times out, the page returns completed results with a
cursor before the unfinished work. An IMAP abort or socket failure closes the
connection and follows the same rule. A refused or malformed fetch also resumes
before the failed UID when progress can be returned. Without progress the request
fails; retry
with the previous cursor when the provider is responsive. Search connections close
without waiting for LOGOUT. Other operations retain a 30-second connection and
login limit. Providers that exceed the inbound limits fail the request.
If a checked public address fails to connect, the adapter tries the remaining
checked addresses within the same connection deadline.
Attachment filters
may need several pages even when no messages match. Ordinary searches batch
headers, each limited to 256,000 bytes. Thread and contact scans
cover at most ten windows of 1,000 UIDs and can omit older messages in sparse
folders. They fetch headers in batches of eight; a message over 4,000,000 bytes
or a malformed response causes the
scan to fail. New arrivals can be found with a fresh search.

PostgreSQL session advisory locks coordinate adapter processes. Do not use
transaction-mode pooling or terminate lock sessions while calls are active.
Provider calls may run concurrently. Revocation and policy changes
close admission while waiting for started calls to finish and committing the
change. Later calls then check the updated grant before dispatch. Stop older
adapter and control plane processes before upgrading so every process uses
the same admission protocol.

Each active dispatch uses a dedicated PostgreSQL session for its lock.
Size the connection limit for concurrent dispatches and short transactions.
If PostgreSQL restarts or fails over, locks can disappear while a provider
call is still running. Stop adapter traffic, reconcile any uncertain writes
with the provider, and restart all adapter processes before resuming traffic.

## Legacy capability mapping

| Legacy tool | Remastered operation |
| --- | --- |
| `list_email_accounts` | `list_connections` shows enrolled connections. The adapter's `accounts` command lists configured accounts. |
| `open_email_settings`, `get_email_account_settings`, `save_email_account`, `test_email_account`, `delete_email_account` | Operator configuration, `accounts`, `test`, and grant revocation replace the private form. |
| `set_default_email_account` | Select a connection explicitly in each workflow. Defaults are intentionally unavailable. |
| `list_email_folders`, `search_emails`, `get_email`, `get_email_thread` | Same names on the adapter. |
| `find_email_contacts`, `get_email_event_details`, `read_email_attachment`, `download_email_attachment` | Same names on the adapter. |
| `mark_emails_read`, `mark_emails_unread`, `manage_email_messages` | Same names on the adapter. |
| `save_email_draft`, `send_email_draft`, `send_email`, `reply_to_email`, `forward_email`, `respond_to_email_invitation` | Same names on the adapter. |
| `list_scheduled_emails` | List the corresponding workflow triggers. |
| `cancel_scheduled_email` | Pause or delete the corresponding trigger. Inspect and cancel queued runs separately. |

The 17 operation names are preserved. Argument and result shapes can differ
from the legacy API. The adapter uses explicit connections and opaque IDs,
and provides no account or workspace selector in tool arguments. A legacy
scheduled message must be reconciled before an operator creates a replacement
schedule. The adapter does not import legacy pending jobs or their idempotency
keys.


## Migrate to direct Stalwart

Existing adapter connections remain available unchanged. For Stalwart,
follow the [direct connection guide](stalwart.md) to create a new connection,
review and publish revisions using its alias, and retire the old connection
after checking the impact on pinned revisions and triggers.
