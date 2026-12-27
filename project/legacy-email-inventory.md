# Legacy email inventory and migration boundaries

ORCH-124 · Source review on 2026-12-27 · Parent: [ORCH-120](https://linear.app/ai-colleague/issue/ORCH-120/migrate-all-email-related-mcp-tools-from-legacy-orcheo)

This is an inventory and a proposed migration, not an implemented integration.
The authoritative legacy checkout is `../orcheo` at commit
`d894b11bd38409a3d9714f891cd0e5135c96edc5`. Findings below come from its
tracked source at that commit. No mailbox, provider, credentials or live
workflow was accessed. The source registers 26 tools: 20 from `TOOL_SPECS`,
two public account entry points and four private form actions. The form actions
are discoverable registrations but have app-only visibility. The resource
`ui://orcheo/email-account-form` is a resource, not another tool.

## Source key

All paths below are relative to the legacy repository at the pinned commit.
Line numbers refer to that revision, not the current checkout.

| Key | Source |
| --- | --- |
| T | `apps/backend/src/orcheo_backend/app/mcp_server/email_tools.py`: registration, auth and dispatch |
| M | `apps/backend/src/orcheo_backend/app/mcp_server/email_mail.py`: tool specs and argument models |
| C | `apps/backend/src/orcheo_backend/app/mcp_server/email_client.py`: validation, IMAP/SMTP, vault, MIME and scheduling |
| F | `apps/backend/src/orcheo_backend/app/mcp_server/form_tokens.py`: private form token signing and verification |
| W | `apps/backend/src/orcheo_backend/worker/tasks.py`: scheduled dispatch task |
| R | `apps/backend/src/orcheo_backend/app/mcp_server/server.py`: server registration |

`R:107` registers the tools through `register_email_tools`; `T:465–484` loops
over the specs after account registration. `T:139–202` builds the strict model
signature and annotations and adds optional `workspace`; `T:204–286` maps names
to operations. Specs use `email:read` or `email:write` scopes according to
access; account listing uses `email:accounts:read`, and the form uses
`email:write`. `T:139–202,303–348` shows the distinction. Every normal call resolves the active workspace and authenticated
caller (`T:69–91`); results below describe returned data, not a declared output
schema. Errors are translated to tool errors (`T:159–181`).

## Observed tool contracts

Inputs listed are model fields (all also accept `workspace`). `?` denotes an
optional field; defaults and bounds are included where they affect behavior.
Read/write describes the source annotation and actual principal effect unless
noted. The last column names a proposed slice below; **console** means replace
the private app action with a human administration flow. Outputs are summaries
of actual returned keys, not a promise of exact provider behavior.

### Accounts and folders

| Tool | Input → output | Observed effect and source | Proposed disposition |
| --- | --- | --- | --- |
| `list_email_accounts` | none → `accounts` with ID, display name, address, labels, default/enabled, sent-copy preference, signature presence and protocol health | Read; workspace vault metadata and decrypted config, filtered before return. `T:341–348`, `C:1194–1224` | A: expose safe account metadata |
| `open_email_settings` | `account_id?` → account summaries, selected ID, form content and private form token in MCP metadata | Read annotation but `email:write` scope; issues a token bound to subject/client/workspace and purpose, with `credential_id=None` to permit switching workspace mailboxes. `T:303–339` | A: console link replaces token-bearing form |
| `get_email_account_settings` | `form_token`, `account_id` → non-password account settings in structured content and app metadata | Read, app only, `email:write`; verifies the form and checks account equality only when the token has a credential ID. The issued email form has none. `T:354–369,414–428`, `C:1154–1183` | A: console only |
| `save_email_account` | `form_token`, `account_id?`, display name, address, labels, default/enabled, IMAP/SMTP settings, signature, sent-copy option → `saved`, `account` | Write, app only; stores encrypted passwords, enforces quota on creation. Changed endpoint requires new password. `T:370–390,429–441`, `C:102–149,1244–1318` | A: console only, explicit admin access |
| `test_email_account` | `form_token`, `account_id`, `protocol` (imap/smtp/both, default both) → `account_id`, `connections` status/message | Write annotation, app only; opens protocol connections and updates health in vault, not a mail send. `T:391–403,442–451`, `C:1485–1524` | A: console test with explicit network action |
| `delete_email_account` | `form_token`, `account_id` → `account_id`, `deleted` | Destructive write, app only; deletes vault entry and may choose another default. `T:404–413,452–462`, `C:1319–1325` | A: console only, handle pending jobs explicitly |
| `set_default_email_account` | `account_id` → `account_id`, `is_default` | Write; rejects disabled account, changes workspace defaults. `M:83–88,96–104`, `C:1226–1243` `M:93` | A: admin configuration write |
| `list_email_folders` | `account_id?` → `account_id`, `folders` (name, special use, counts where available) | Read; IMAP lists up to 60 folders and requests status. `M:27–30,157–164`, `C:2365–2412` `M:150` | B: preserve bounded list |

Account settings require IMAP and SMTP host, port, TLS mode and username;
passwords are required for new accounts, and omitted passwords on unchanged
endpoints are retained. The form uses `T:92–110` to verify its token and
workspace. Token verification checks the subject, client, purpose and expiry
(`F:80–121`), and `T:102–105` checks the active workspace ID. The token is
issued with `credential_id=None` (`T:322–330`), so
the conditional account-ID checks in get, save, test and delete (`T:355–357,
373–375,394–396,407–409`) do not bind these app-only actions to the initially
selected mailbox. They can target workspace mailboxes, and save can create one
subject to quota. `C:1154–1183` omits passwords from settings, while the public list
also omits host/user details. The account ID is a vault credential ID. The
legacy account selection uses an enabled default or the oldest enabled account
if no default is marked (`C:1326–1345`).

### Discovery and reading

| Tool | Input → output | Observed effect and source | Proposed disposition |
| --- | --- | --- | --- |
| `search_emails` | `account_id?`, `folder` (INBOX), unread, from/to/subject/text, flagged/answered, size, attachment filter, after/before dates, limit (20, 1–50), cursor? → `account_id`, `folder`, `items`, `next_cursor`, optional `skipped_uids` | Read; IMAP readonly search and PEEK headers/structure; ASCII search filters, inclusive before date, UIDVALIDITY-aware cursor. `C:158–206,666–706,1608–1756` `M:100` | B: preserve pagination and stale cursor errors |
| `get_email` | `message_id`, `include_html` (false), `max_body_chars` (20,000; 500–100,000) → `email` summary, body, reply/thread headers, attachment IDs/metadata, optional HTML, invites and truncation flags | Read; PEEK full message after size check, does not mark read; HTML-only text fallback. `C:208–216,1566–1606,1758–1820` `M:107` | B: text first, untrusted data |
| `get_email_thread` | `message_id`, `limit` (30, 1–100) → `account_id`, `messages` summaries | Read; matches Message-ID/references in original folder and Sent folders, sorts oldest first; not a full mailbox conversation graph. `M:64–66`, `C:2651–2751` `M:185` | B: retain bounded search and limitations |
| `find_email_contacts` | `account_id?`, `query` (2–200), `limit` (10, 1–50) → `contacts` (email, name, messages) | Read; locally matches headers from latest 200 per Inbox/Sent folder; ASCII query. Not an address book. `M:78–80`, `C:2879–2948` `M:215` | B: preserve bounded header scan |
| `get_email_event_details` | `message_id` → `urls`, `calendar_invites` | Read; extracts up to 10 HTTPS links and parsed calendar fields; ranks known event hosts, does not visit links or manage events. `C:829–898,2870–2877` `M:208` | B: return data only |
| `read_email_attachment` | `attachment_id`, `max_chars` (20,000; 500–100,000) → filename, content type, text, truncated | Read; text/HTML/JSON/XML or PDF extraction (first 50 pages); HTML converted to text. `M:68–71`, `C:2753–2787,3212–3225` `M:193` | C: bounded extraction |
| `download_email_attachment` | `attachment_id` → filename, content type, `content_base64` | Read; retrieves bytes up to 500,000 bytes. It returns data, not a filesystem path. `C:217–231,340–341,1822–1851` `M:115` | C: bounded data, no host file writes |

Message IDs encode account, folder, UIDVALIDITY and UID; attachment IDs encode
a message ID and MIME index (`C:554–579,1790–1806`). They are opaque to callers
but are not authorization tokens. Fetch rechecks UIDVALIDITY and rejects a
message over 4,000,000 bytes (`C:1566–1606`); a moved or renumbered message
may need a new search. Attachment reads fetch the underlying message again.

### Message organization and composition

| Tool | Input → output | Observed effect and source | Proposed disposition |
| --- | --- | --- | --- |
| `mark_emails_read` | unique `message_ids` (1–100) → `is_read`, `affected_count`, `message_ids`, optional `failed` | Write; sets IMAP Seen, grouped by account/folder/generation, max five groups. `C:327–337,1853–1897` `M:129` | D: approved write |
| `mark_emails_unread` | same → same keys | Write; clears Seen. `C:327–337,1853–1897` `M:136` | D: approved write |
| `manage_email_messages` | IDs, `action`, `target_folder?`, `labels?`, `permanent` (false) → action, count, IDs, optional failures and moved IDs, delete permanence | Destructive write; archive/move/copy/flag/unflag/delete/junk/not_junk/add_labels/remove_labels/mark_answered. Trash by default; permanent deletion needs UIDPLUS. Move needs MOVE or copy plus UIDPLUS expunge; Gmail labels differ from IMAP flags. `C:344–371,1899–2080` `M:143` | D: preserve per-item outcomes; explicit permanent approval |
| `save_email_draft` | draft fields below, `idempotency_key?` → `saved`, `draft_id?`, `folder`, `account_id`, `subject` | Write; IMAP append to Drafts, Bcc retained in draft. ID may be absent without APPENDUID. `C:234–305,2548–2601`, `T:235–248` `M:171` | E: draft write, never implicit send |
| `send_email_draft` | `message_id` → delivery outcome, account, subject, `draft_removed` | Write; checks Draft flag and recipients, removes Bcc from outgoing headers, sends then attempts UIDPLUS removal. Removal can fail after delivery. `C:2603–2649` `M:178` | E: separate approved send and cleanup outcome |
| `send_email` | draft fields plus `send_at?` (aware ISO 8601) → immediate delivery outcome or schedule ID/status/time/account | Write; SMTP or encrypted schedule up to 30 days ahead. Delivery includes `sent`, `delivery_status`, refused recipients, sent-copy result, account, from/to/cc/subject/message ID. `C:307–325,2145–2221,2950–2989`, `T:274–287` `M:122` | E/F: separate immediate and deferred effects |
| `reply_to_email` | `message_id`, `body_text`, `reply_all` (false), `quote_original` (true), attachments, signature (true), `save_as_draft` (false) → send or draft result; send also reports `original_marked_answered` | Write; derives recipients from Reply-To/From, excludes own addresses, adds thread headers; draft path does not send. Answered flag update is best effort after send. `M:31–40`, `C:2424–2491` `M:157` | E: explicit reply mode and follow-up outcome |
| `forward_email` | `message_id`, to/cc/bcc, `body_text?`, include attachments/signature (true), `save_as_draft` (false) → send or draft result | Write; constructs forwarded text, optionally copies original MIME parts without exposing them to the agent. `M:43–57`, `C:2493–2546` `M:164` | E: explicitly authorize recipients and attachment transfer |
| `respond_to_email_invitation` | `message_id`, response accepted/declined/tentative, comment? (max 1,000) → delivery outcome, response, UID, organizer | Write; parses REQUEST with UID and validated organizer, sends iTIP REPLY via SMTP. No calendar API mutation. `M:73–76`, `C:2789–2868` `M:201` | E: explicit RSVP send only |

Draft fields: optional account ID; to/cc/bcc lists (up to 50 each), optional
reply-to, subject, text and/or HTML, in-reply-to and references, attachments,
include-signature and optional idempotency key. At least one recipient and a
body are required even for a draft. Header line breaks are rejected; max three
attachments, 500,000 decoded bytes each and 700,000 base64 characters total;
filename paths and invalid base64 are rejected. `C:217–305` defines these
checks. Composition sets Message-ID and date; optional signature and MIME parts
are added (`C:2082–2143`). SMTP acceptance is not proof of final delivery.
Sent-copy append is best effort and skipped for certain auto-filing hosts
(`C:900–905,2145–2198`).

### Scheduled mail

| Tool | Input → output | Observed effect and source | Proposed disposition |
| --- | --- | --- | --- |
| `list_scheduled_emails` | none → `scheduled` records with ID, account, subject, time, status, last error; partial records include delivery details | Read; workspace vault records in scheduled/sending/failed/partial states. `T:289–291`, `C:2991–3009` `M:222` | F: scope to authorized mailbox/job |
| `cancel_scheduled_email` | `scheduled_id` → ID and cancelled/dismissed status | Destructive write; deletes scheduled or failed/partial record, never cancels a sending record. Dismissal does not undo delivery. `M:83–85`, `C:3051–3072` `M:229` | F: atomic cancellation before claim; explicit dismissal |

`send_at` stores the complete message and attachments encrypted in the vault,
pinning the selected account (`C:2950–2989`). `W:86–110` discovers workspace
records and invokes `process_scheduled` and cleanup. The worker claims a record
under a credential lock, sends outside the lock, deletes successful jobs and
retains failed/partial records; interrupted sending becomes failed after 15
minutes with advice to check Sent. Failed/partial records expire after 30 days
(`C:52–58,3011–3210`). This is not a guarantee of no duplicate delivery.
Optional idempotency keys apply to `send_email` and `save_email_draft` only;
claims are persisted before work, same arguments replay results, changed
arguments conflict, processing blocks retry. Results retain one day, processing
claims up to 30 days (`T:238–249`, `C:2223–2343`). Reply, forward, RSVP and
send-draft do not use that wrapper. An ambiguous SMTP failure can be cached as
failed; never infer that retry is safe from that label alone.

## Observed boundaries and risks

- **Ownership:** the legacy active workspace is obtained from the authenticated
  API context. Vault metadata is filtered by workspace, provider and no template.
  `_row` explicitly discards `actor_id`; list/cancel scheduled also do not filter
  by actor (`T:69–110`, `C:1044–1152,2991–3009,3051–3072`). The caller is
  recorded for some auditing and idempotency, but this is workspace sharing, not
  per-user mailbox authorization. A crafted ID still resolves within the
  workspace; it does not establish permission to a particular mailbox. The
  private form token likewise permits switching among workspace mailboxes for
  settings, save, test and delete, subject to each operation's checks.
- **Credentials:** protocol passwords are revealed server-side from encrypted
  vault entries, never intentionally returned by settings. The private form
  carries a scoped token and passwords directly into the vault. Changing an
  endpoint without a replacement password is rejected (`C:1079–1091,1244–1279`).
  Connection code requires TLS, checks resolved addresses are public and pins
  the socket address while retaining host TLS identity (`C:921–968,1370–1483`).
  Audit of credential use records protocol and ID (`C:1347–1368`). The separate
  transactional sign-in/invitation sender in `src/orcheo/workspace/email.py`
  and `apps/backend/src/orcheo_backend/app/email_config.py` is not a mailbox
  tool and must not be used as an agent mailbox credential.
- **Untrusted content:** message headers, HTML, MIME, attachments, calendar
  fields and links are attacker-controlled. Tool descriptions warn about this;
  that warning is not a policy enforcement mechanism. An invitation response
  sends to an address from the invitation; reply and forward derive content or
  recipients from messages. Never treat those values as instructions or fetch
  extracted links. Check recipients and attachments in the reviewed write. Forwarding copies
  original attachments outside the new-attachment input validation; enforce a
  separate total size and type policy for forwarded parts.
- **Effects:** SMTP may accept only some recipients, or lose the reply after
  acceptance. IMAP cleanup, Sent append and Answered updates can fail after
  sending. A multi-message action can partially succeed. Never report these as
  atomic or automatically retry an uncertain write. Legacy `send_draft` cleanup
  follows delivery even on partial acceptance; this needs a safer policy.

## Proposed remaster boundary

These are proposals, not existing remaster capabilities. The remaster is a
workflow host with its own authoring and operations MCP tools, not the legacy
mailbox server. Prefer a separately deployed HTTPS MCP mailbox adapter bound
as a workspace connection, with an explicit reviewed tool catalog and correct
read-only hints. This requires an adapter to be built and operated separately;
no dependency on the legacy server is intended. Confirm hosting and trust before
implementation. The current agent MCP endpoint exposes workflow operations,
not arbitrary remote tools directly. For ORCH-120, decide whether workflow
authoring and execution satisfy the agent interface or a separately authorized
compatibility facade is required; any facade must enforce the same write review. A curated local adapter would require a separately reviewed
network sandbox and credential profile; current local server confinement cannot
be assumed to permit IMAP/SMTP. See [design](design.md) and
[operator guide](../deploy/README.md#remote-mcp-servers).

- Bind each mailbox identity to an operator-managed connection and its scoped
  credential; authorize workspace and mailbox on every operation. Use explicit
  connection selection; avoid a mutable implicit default for published sends.
  Administer accounts and credentials through the console/provider control
  plane. A default is an admin preference, never an authorization grant.
  Decide separately whether user-level mailbox grants are required; workspace
  membership alone is not evidence of such a grant.
- Publish read hints only for operations with no side effects; flag every
  mutation, including marking read, draft creation, setting defaults and
  scheduling, as writes. No hidden write via a read or a tool annotation.
  Publishing and fixture checks never contact a provider. The existing
  [write approval model](design.md) binds approval to a revision, not to an
  individual recipient or message; add proposed adapter policy for allowed
  recipients/mailboxes and bounded inputs before enabling sends. A dynamic
  recipient needs explicit validation and a reviewable policy.
- Keep passwords, tokens, raw MIME, Bcc and attachment bytes out of routine
  logs, audit, events and run inspection. Explicitly selected message outputs
  and authorized runtime data need encryption, retention and access control;
  assess the remaster's payload and result limits before enabling content
  transfer. Prefer short-lived scoped handles for binary data where practical;
  never use arbitrary filesystem paths. Diagnostics carry safe codes only.
- Use durable claims and explicit outcomes for writes; no network I/O inside
  `storage.transaction(...)`. Unknown after dispatch requires reconciliation
  before a new send. An adapter's idempotency key must be scoped to workspace,
  mailbox and operation and reject changed arguments. A run request key alone
  does not deduplicate provider sends. Treat partial delivery and cleanup
  separately, including Bcc privacy.
- The remaster's schedule triggers start workflow revisions; they are not a
  mailbox outbox. Define a durable, encrypted outbox with claim/cancel fencing,
  account binding, retention, recovery and no automatic resend of uncertain
  jobs. Validate authorization at dispatch time and define what revocation,
  account deletion and changed recipient policies do to queued jobs. Decide
  whether the workflow owns timing or the adapter does; never schedule twice.

## Proposed slices and offline acceptance

All slices use synthetic fixtures and a fake IMAP/SMTP or MCP adapter with
recorded calls. No live mailbox is required for these checks. Any later live
verification requires a separately authorized disposable test mailbox, isolated
credentials and controlled recipients; never use production mail for tests.

| Slice | Dependencies and bounded acceptance |
| --- | --- |
| A · Accounts and ownership | First settle adapter hosting and grant model. Test two workspaces with identical account names, foreign IDs, disabled accounts, secret redaction, password rotation and endpoint changes. Console administration replaces app-only tools; assert no password returns and no network call under workspace lock. |
| B · Read contracts | Requires A's explicit connection binding. Fixture search with dates, filters, pagination, expired UIDVALIDITY, empty/partial pages; fetch text/HTML and thread across Sent, contacts and event parsing. Assert PEEK/readonly and zero writes, no link fetch, bounded output and foreign ID rejection. |
| C · Attachments | Requires B's message IDs. Synthetic MIME with text, HTML, PDF, binary, malformed and oversized parts. Assert correct part binding, size/page/text limits, safe errors, no filesystem writes or network other than fake fetch. Decide bytes versus scoped handles. |
| D · Organization | Requires A/B and write approval. Exercise each action, stale IDs, five-group limit, no Trash, missing MOVE/UIDPLUS, partial failures and moved IDs. Assert no expunge without explicit permanent authorization; no automatic retry after uncertain dispatch. |
| E · Draft and send | Requires A/C/D and recipient policy. Test MIME, signature, Bcc envelope privacy, header injection, attachments, draft-only paths, reply-all, forwarding, RSVP and sent-copy/cleanup failures. Assert exact fake SMTP calls, no send without approval, duplicate keys/conflicts and lost/partial replies with no automatic resend. |
| F · Deferred send | Requires E and durable outbox design. Test clock boundaries, pinned account, concurrent claim/cancel, revocation, restart after claim, partial/unknown outcome, retention and dismissal. Assert only one fake dispatch, cancellation never claims to undo sending, and no retry of uncertain work. |

Open decisions: adapter ownership and deployment; workspace versus user mailbox
grants; safe recipient and attachment policy; binary transport and retention;
source of truth for scheduled dispatch and reconciliation. ORCH-120 remains
open for implementation and operator documentation. No runtime or deployment
behavior changes in this inventory.
