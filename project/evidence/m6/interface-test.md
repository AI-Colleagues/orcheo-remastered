# Console and MCP test (ORCH-106)

Against the production host, 2026-12-25. The first MCP rows are at revision
`719db05`; the console rows and the live run are after the email sign-in and
GitHub App changes. The ORCH-106 review is complete. The public HTTPS OAuth
agent exercise remains open for the M6 release gate.

This repository is public, so `app.example.com` stands for the public address.
The [recorded fixture](release-to-issue/fixtures/success.json) has placeholders
for the two connection IDs; to run it, put in the IDs that your own connections
list.

| Path | Step | Result |
| --- | --- | --- |
| Console | Open `https://app.example.com` | Pass: the sign-in page offers email only |
| Console | Sign in with an emailed code | Pass: the code arrived and the owner signed in |
| Console | Overview, Connections, Catalog, Triggers, Runs | Pass: each loads with no browser errors, on an empty workspace |
| Console | Sign in to `tracker` (Linear) with OAuth | Pass: the connection is active |
| Console | Sign in to `github` with OAuth | Pass: the connection is active and lists 13 tools; the app is installed on one test repository |
| Console | Inspect the run published and submitted over MCP | Pass: both steps, the named output and timings, with no browser errors. The console does not publish |
| Console | Disconnect the unused `source` connection | Pass: it asks first, then shows the connection as disabled |
| API | Remove the unused `source` connection (25 December 2026) | Pass: the preview listed no revisions or triggers, the connection left the list, and `connections apply --dry-run` accepts the file without its entry. The console's Remove button was checked only on a local synthetic workspace |
| MCP, stdio over SSH | Initialize (2025-11-25) | Pass |
| MCP | List tools | Pass: 26 tools |
| MCP | `workspace_status`, `list_connections`, `list_recipes`, `search_nodes` | Pass, on an empty workspace |
| MCP | `validate_recipe` on `project/examples/release.py` | Pass: plan digest, inputs, write set and one `RUNTIME_STATE_CHECK` warning |
| MCP | Resolve, test with a fixture, publish, preview, run and inspect [release-to-issue](release-to-issue/recipe.py) | Pass: publishing required accepting the plan digest, and the run the preview's write approval. It read the test repository's `v0.1.0` release and created Linear issue ORCH-108 with the release notes, in 5.5 s (`run_b4108169773446a08d31b88b137ef855`) |
| MCP over HTTPS `/mcp` | Discovery and unauthenticated challenge | Pass |
| MCP over HTTPS `/mcp` | Sign in with OAuth and use tools | Not run: needs the owner's approval in the console |

Intentional gap, not a failure: agents cannot add or change remote
connections; that is done in the console.

The two connections were declared from the host, so **Add remote server** has not
been tried yet.

GitHub's remote MCP server advertises OAuth but no client registration, so at
`719db05` its sign-in could not work. It now uses a GitHub App that the operator
registers (finding 15 in the operator notes). The app here belongs to the
project's organization, can be installed only there, and reads repository
contents. A third connection, `github`, was declared from the host for it, and
the unused `source` was disabled and later removed.
