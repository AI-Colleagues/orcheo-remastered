# Console and MCP test (ORCH-106)

Against the production host, 2026-12-25, first at revision `719db05`; the console
row is for the later email sign-in change. **Incomplete.**

| Path | Step | Result |
| --- | --- | --- |
| Console | Open `https://app.orcheo.cloud` | Pass: the sign-in page offers email only; signing in and everything after it not yet run |
| MCP, stdio over SSH | Initialize (2025-11-25) | Pass |
| MCP | List tools | Pass: 26 tools |
| MCP | `workspace_status`, `list_connections`, `list_recipes`, `search_nodes` | Pass, on an empty workspace |
| MCP | `validate_recipe` on `project/examples/release.py` | Pass: plan digest, inputs, write set and one `RUNTIME_STATE_CHECK` warning |
| MCP | Publish, run and inspect a workflow | Not run: no connection exists |
| MCP over HTTPS `/mcp` | Discovery and unauthenticated challenge | Pass |
| MCP over HTTPS `/mcp` | Sign in with OAuth and use tools | Not run: needs the owner's approval in the console |

Intentional gap, not a failure: agents cannot add or change remote
connections; that is done in the console.

The two connections were declared from the host, so **Add remote server** has not
been tried yet.

To confirm in the console: GitHub's remote MCP server advertises OAuth but no
client registration, so **Add remote server** would offer only an OAuth sign-in
that cannot work, with no field for a token. Declaring it in a file with
`auth = "token"` and then choosing **Replace token** is the documented way
around.
