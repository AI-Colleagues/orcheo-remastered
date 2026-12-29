# Direct Stalwart mail

Orcheo connects to Stalwart directly using OAuth for IMAP and SMTP submission.
The Connections page enrolls an operator-configured mailbox. Existing adapter
connections remain supported.

## Register the client

In Stalwart, register an OAuth client with the authorization code and refresh
token grants. Register the exact callback URI formed from your Orcheo public
URL and `/connections/oauth/callback`. Enable S256 PKCE and allow the
`urn:ietf:params:oauth:scope:mail` and `openid` scopes. Use a public client
or a confidential client with a secret sent in the token request body.
See the Stalwart guides for [client registration](https://stalw.art/docs/auth/oauth/register-client/),
[authorization](https://stalw.art/docs/auth/oauth/authorization/) and
[mail protocols](https://stalw.art/docs/auth/oauth/mail-clients/).

The browser must reach Stalwart's `/login` and the Orcheo callback. API and
worker hosts must reach Stalwart's HTTPS `/auth/token`, `/auth/userinfo` and
`/auth/revoke` endpoints. Workers also need access to IMAP over TLS and SMTP
submission over implicit TLS or STARTTLS. Use certificates trusted by the host
and matching the configured names. Configure Orcheo's public URL and
credential encryption key on the API and worker hosts. Keep the key stable
and protect it with the same controls as other Orcheo credentials.

## Configure a mailbox

Set `ORCHEO_STALWART_MAILBOXES` in the API and worker environments to the
same JSON object. The first key is the Orcheo workspace ID and the second is
a mailbox ID. The example uses synthetic addresses and names.

```json
{
  "ws_demo": {
    "ops": {
      "issuer": "https://mail.example.invalid",
      "address": "ops@example.invalid",
      "clientId": "orcheo-client",
      "clientSecretEnv": "STALWART_CLIENT_SECRET",
      "policy": "v1",
      "imap": {"host": "imap.example.invalid", "port": 993},
      "smtp": {"host": "smtp.example.invalid", "port": 465, "tls": "ssl"},
      "operations": ["search_emails", "get_email", "send_email"],
      "recipients": ["reports@example.invalid"]
    }
  }
}
```

Omit `clientSecretEnv` for a public client. For a confidential client supply
the secret through the named environment variable on the API and worker.
Never put the secret value in the profile. Configure `tls` as `starttls` for
a submission listener that requires STARTTLS. Optional folder settings
include `draftsFolder`, `sentFolder`, `archiveFolder`, `trashFolder`,
`junkFolder` and `inboxFolder`. Match their names to the server.

Mail connections default to public addresses. For a trusted private
self-hosted mail server, set `allowPrivate` to true in that profile and
restrict network egress to the configured endpoints. TLS verification remains
enabled. HTTPS endpoints are explicitly configured by the operator.

In Connections, select **Connect Stalwart**, choose the mailbox and enter
a package and alias. Sign in as the configured primary email address and
approve consent. Orcheo checks the address and stable OIDC subject through
UserInfo before storing tokens. Signing in again requires the same subject,
even after disconnect. If an address has been reassigned, create a new
connection and review and publish replacement revisions. Review and publish a
workflow using the connection's tools. Sending
requires the normal write approval and the recipient must be allowed by the
profile. Empty recipients allow no sends.

Changing any profile setting invalidates its pinned connections. Disconnect
the old connection and enroll a new one, then review and publish affected
revisions. Keep the old profile available until disconnect has attempted
revocation. When revocation cannot be confirmed, revoke the grant in
Stalwart's Connected Applications. Revoked or expired grants may require
signing in again.

Transient mail connection failures and command errors do not require a new
sign-in. If a dispatched write has an unknown outcome, reconcile it before
submitting another write.

Signed message, attachment and cursor IDs belong to one enrollment. Refreshing
tokens preserves that enrollment. Search again to obtain new IDs after creating
a new connection. Connections created before enrollment identities were added
must be replaced with a new connection and reviewed revisions. A previously used
idempotency key cannot be reused under a new
enrollment. Reconcile any uncertain send against the original mailbox before
deliberately submitting a new operation with a new key and write approval.

## Migrate from the adapter

Create a direct connection with a new alias and package. Review and publish
replacement revisions using the new tools, and update triggers to the
reviewed revisions. Verify reads and an explicitly approved send to an
allowed test recipient. Disconnect the adapter connection after reviewing
its impact. Existing revisions retain their original connection and cannot
be silently redirected. If a send has an unknown outcome, check the mailbox
or Stalwart delivery records before deciding whether to send again.
