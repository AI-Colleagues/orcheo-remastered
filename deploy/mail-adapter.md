# Mailbox adapter operations

The mailbox adapter runs separately from the Orcheo API and worker. It exposes
an HTTPS Streamable HTTP MCP endpoint at `/mcp`. Agents access its tools through
reviewed Orcheo workflows. The sign-in email sender has no mailbox access.

## Configure an installation

Run the adapter on a separate host or in an isolated service account. Terminate
TLS at a trusted reverse proxy and expose only `/mcp` and
`/.well-known/orcheo-mailbox-binding`. Forward the Authorization header without
logging it. Restrict ingress to Orcheo and restrict egress to the reviewed mail
servers. The adapter requires public mail-server addresses and validates TLS
hostnames. It pins the checked address for each connection. Private mail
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

The grant database contains token verifiers, policy records and write claims.
Keep it on a private local filesystem with restrictive permissions and back it
up securely. Use one database per installation. Do not copy it between active
installations. Generate a high-entropy token in a secret manager and enter it
at the prompt. The token must contain 32–256 URL-safe characters. Do not put
it in shell history or a configuration file.

```sh
uv run --locked orcheo-mail-adapter --grants /private/mail/grants.sqlite issue \
  --workspace ws_demo --mailbox mbx_ops --origin https://mail.example.invalid \
  --policy policy_v1 --operation search_messages --operation get_message \
  --operation send_message --recipient reports@example.invalid

uv run --locked orcheo-mail-adapter --grants /private/mail/grants.sqlite serve \
  --config /private/mail/config.json
```

Configure `ORCHEO_MAILBOX_ADAPTERS` on both the Orcheo API and worker before
enrolling the connection. The value is operator configuration and must match
the adapter's origin and the intended workspace and mailbox.

```json
{"https://mail.example.invalid": {"ws_demo": ["mbx_ops"]}}
```

In the Orcheo console, add the remote server at the exact `/mcp` URL with the
mailbox token and a unique package and alias. The API verifies the binding
before storing the encrypted token. Review the listed tools and select the
connection explicitly in each workflow step. Publish and authorize writes
through the normal revision and run approval flow. Use synthetic fixtures for
offline testing. No mail is sent by publication or fixture testing.

## Administer accounts and grants

The operator commands below use the same private configuration and grant
database. Account listing returns IDs and addresses only. The test command
opens authenticated protocol connections without sending mail.

```sh
uv run --locked orcheo-mail-adapter --grants /private/mail/grants.sqlite accounts \
  --config /private/mail/config.json
uv run --locked orcheo-mail-adapter --grants /private/mail/grants.sqlite test \
  --config /private/mail/config.json --workspace ws_demo --mailbox mbx_ops \
  --protocol both
uv run --locked orcheo-mail-adapter --grants /private/mail/grants.sqlite revoke
```

Add or remove account configuration under operator control. Disable the Orcheo
connection and revoke its tokens before removing the account. There is no
mutable default mailbox. Connection aliases are display names and cannot
retarget an existing revision.

For credential rotation, issue a new token with the same mailbox, policy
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
and bound to the workspace and mailbox. A changed UIDVALIDITY invalidates old
IDs. Search pagination can return an empty page with a next cursor when an
attachment filter scans its bounded window.

Direct sends and drafts accept up to ten total recipients, three attachments
and 500,000 decoded attachment bytes. Recipients must match the grant's
allowlist. Direct recipient arguments must be literals in published workflows.
Reply recipients and invitation organizers come from untrusted mail and are
checked against the same allowlist. Review the message source and the entire
allowlist before approving a derived-recipient operation. Forwarded attachments
are size limited. Bcc is omitted from outgoing headers.

Optional idempotency keys on `send_message` and `save_draft` are scoped to
workspace, mailbox and operation. An interrupted claim blocks replay. Claims
are retained in the grant database until an operator reconciles them. Never
remove a claim to retry an uncertain send without checking the provider.

Use a one-off Orcheo schedule with DTSTART and no RRULE to send later.
Select the published send revision and fixed inputs, and approve its writes.
Fixed inputs for mailbox workflows are encrypted in trigger storage and
omitted from trigger responses. Enter them again to replace them or to review
a new revision in the console.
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
sparse UID ranges. Follow the cursor to continue. Thread and contact scans
cover at most ten windows of 1,000 UIDs and can omit older messages in sparse
folders. They fetch headers in batches of eight; a message over 4,000,000 bytes
or a malformed response causes the
scan to fail. New arrivals can be found with a fresh search.

## Legacy capability mapping

| Legacy tool | Remastered operation |
| --- | --- |
| `list_email_accounts` | `list_connections` shows enrolled mailbox IDs and aliases. The adapter's `accounts` command lists configured accounts. |
| `open_email_settings`, `get_email_account_settings`, `save_email_account`, `test_email_account`, `delete_email_account` | Operator configuration, `accounts`, `test`, and grant revocation replace the private form. |
| `set_default_email_account` | Select a connection explicitly in each workflow. Defaults are intentionally unavailable. |
| `list_email_folders` | `list_folders` |
| `search_emails` | `search_messages` |
| `get_email`, `get_email_thread` | `get_message`, `get_thread` |
| `find_email_contacts`, `get_email_event_details` | `find_contacts`, `event_details` |
| `read_email_attachment`, `download_email_attachment` | `read_attachment`, `download_attachment` |
| `mark_emails_read`, `mark_emails_unread` | `mark_messages` with `read` set to true or false |
| `manage_email_messages` | `manage_messages` |
| `save_email_draft`, `send_email_draft`, `send_email` | `save_draft`, `send_draft`, `send_message` |
| `reply_to_email`, `forward_email`, `respond_to_email_invitation` | `reply_message`, `forward_message`, `respond_invitation` |
| `list_scheduled_emails`, `cancel_scheduled_email` | List or pause the corresponding workflow trigger. Inspect and cancel any queued run separately. |

Tool names and result shapes differ from the legacy API. The adapter uses
explicit connections and opaque IDs, and provides no account or workspace
selector in tool arguments. A legacy scheduled message must be reconciled
before an operator creates a replacement schedule. The adapter does not import
legacy pending jobs or their idempotency keys.
