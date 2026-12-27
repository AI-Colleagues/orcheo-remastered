# M7 issue and chat tools

The [M6 production recipe](../m6/release-to-issue/recipe.py) and its
[fixture](../m6/release-to-issue/fixtures/success.json) record the hosted
Linear tool as `linear.CreateIssue`, with `title`, `description` and
`team = {key = ...}`. The proposed triage recipe now uses those fields and
the `tracker` connection alias. Resolve it against the current connection
listing before publication.

Slack's [hosted MCP server](https://docs.slack.dev/ai/slack-mcp-server/)
supports sending messages and requires an approved Slack app with
`chat:write`. Its documented endpoint is `https://mcp.slack.com/mcp`.
The app must be an eligible internal or marketplace app. The example's
`slack.post_message` remains a placeholder until an authorized connection
provides its actual tool name and input schema. Use the connection's
`nodes show` listing to update the example and capture the reviewed
fingerprint. The server requires confidential OAuth with an app client ID
and secret, so confirm the deployed Orcheo connection supports that setup
before attempting sign-in.

The Linear call is covered by the [M7 offline fixtures](iteration.md), using
the contract verified in M6. Slack curation and live notification verification
are deferred at the owner's request on 2026-12-26. No issue or message was sent
during this curation.
