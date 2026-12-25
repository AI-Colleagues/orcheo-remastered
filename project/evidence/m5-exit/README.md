# M5 exit run

On 2026-12-21 the [remote recipe](../../design.md#a-recipe-that-uses-a-remote-server)
ran end to end through the production server behind a local TLS proxy. It
started with adding the connection in the console and passed through a
webhook-triggered run that failed on a changed tool. It finished with the
agent's republished fix and re-pointed trigger, as the
[M5 exit](../../plan.md#m5--connect-remote-servers-and-work-from-anywhere)
requires. The scripts are in [checks/m5_exit](../../checks/m5_exit/).

## Setup

- The host was macOS 27.0.1 on arm64, with Python 3.12.6 from `uv sync --locked`,
  Uvicorn 0.58.0, Starlette 1.11.2 and PostgreSQL 17.10. The build was
  commit `5a1bf4e` plus the catalog fix below.
- `orcheo serve` served the API on `127.0.0.1:8745`. `orcheo worker`
  ran with `--synthetic`, which on macOS skips cgroups and local-server
  confinement and leaves remote calls unchanged.
- A TLS-terminating proxy at `https://localhost:8443` sat in front of the
  API ([harness.py](../../checks/m5_exit/harness.py)). It uses Python's
  `ssl` module and a certificate signed by a CA that
  [setup.py](../../checks/m5_exit/setup.py) creates with OpenSSL for the run.
  Caddy wasn't installed, so this stood in for the reverse proxy.
  `ORCHEO_PUBLIC_URL` was `https://localhost:8443`. Every client call in
  the scenario went through the proxy and verified its certificate against
  the run's CA, including the operator's CLI through `ORCHEO_URL`.
- The remote server was the tests' synthetic server
  ([remote_server.py](../../../tests/remote_server.py)), speaking the
  2026-07-28 revision and acting as its own OAuth authorization server. It
  signed Orcheo in through the client ID metadata document. The GitHub
  step used the tests' controlled stdio server, curated through
  `orcheo servers discover` and `orcheo connections apply`.
- Three actors took part. The operator held administer access. The agent
  held read, publish and execute access and spoke MCP 2026-07-28 to
  `/mcp`. GitHub sent release webhooks signed with HMAC.

## Results

[host.json](host.json) records the operator's steps:

- `migrate`, `init`, discovery, `connections apply` (dry run, then
  applied), the agent's grant, `workspace pause`, `runtime check`,
  `workspace resume`;
- `orcheo doctor`: 12 passed, 3 skipped, 1 warning, 3 failures. The
  failures are the platform (no Linux sandbox), the synthetic GitHub
  profile and a state directory on the same volume, all expected on this
  Mac. The warning (`PROXY_NOT_TRUSTED`) is expected because the test proxy
  adds no forwarded headers.

[scenario.json](scenario.json) records the scenario. Each step below is
one entry.

| Step | Result |
| --- | --- |
| Add and sign in | The console's API calls probed the server, added it as `tracker` and started sign-in. Sign-in used the metadata document as client ID, the public callback, the server as `resource` and PKCE S256. The provider's redirect reached `GET /connections/oauth/callback` through the proxy, which handed `code` and `state` to `#/connections/callback`. The console finished the sign-in. Four tools were listed, and `create_issue` was the only write. |
| Agent authoring | `search_nodes` marked the remote tools, and `show_node`'s example had no version. The agent's MCP tools include no remote-connection administration. The agent resolved and published `release-issue`, pinning `linear.create_issue` to a `remote-…` listing, with `file` as the only write. |
| Webhook trigger | The operator created a GitHub HMAC webhook with the preview's approval. It mapped `owner` and `repo` from the delivery and required `action` to be `published`. |
| Delivery 1 | `202 started`. The run succeeded and filed ENG-1. |
| Tool change | The agent subscribed to `orcheo://events`. The provider then made `description` required in `create_issue`. |
| Delivery 2 | `202 started`. The run failed with `TOOL_CONTRACT_CHANGED` on `file` before sending: the provider still had one `create_issue` call. The agent received `notifications/resources/updated` 0.19 s after the delivery. `list_events` showed `run.finished` and `trigger.paused`, both with the code. |
| Delivery 3 | `503 paused` with `TOOL_CONTRACT_CHANGED`. No run started. |
| Agent learns the change | Resolving the unchanged recipe with `refresh_steps` failed with `MISSING_ARGUMENT`, expecting `description`. `show_node` then showed the new listing with `description` required, and the corrected recipe validated. |
| Fix and re-point | The agent resolved with a refresh (the `file` fingerprint changed), published with the new plan digest, took the new revision's approval from `preview_revision` and re-pointed the trigger with `update_trigger`. The trigger was active again. |
| Delivery 4 | `202 started`. The run succeeded and filed ENG-2 with the release body as `description`. |
| Records | Firings recorded deliveries 1, 2 and 4 as `started` and delivery 3 as `paused`. The audit log recorded the remote connection's add and sign-in and the trigger's creation and update. |
| Secrets | The provider issued two tokens. Neither appeared in the evidence, the audit and firing records, any of 49 rows in 23 tables, the 4 state files or the service logs. The operator's and agent's tokens and the webhook secret didn't appear in the evidence either. The API and worker wrote nothing to their logs during the run. |

[console-tools.jpg](console-tools.jpg) shows the console's Connections page
on this workspace after the run. `linear.create_issue` is a write used by
the original revision, flagged `changed`, and by the agent's fix.

## Console in a browser

The browser available for the run didn't trust the run's CA, so it
couldn't open `https://localhost:8443`. Trusting a test CA is a change to
the machine's trust settings, so it wasn't made. Instead, the console was
checked in that browser on the production server's loopback port, on an
earlier run of the same scenario:

- the remote card, its Tools table and the Triggers page showed what the
  scenario had done;
- **Add remote server**, **Check server** and **Add and sign in** added a
  second server and sent the browser to the provider;
- the provider's redirect to `https://localhost:8443/connections/oauth/callback`
  stopped at the certificate.

The scripted run above carried that callback through the proxy. The full
browser sign-in, including the callback page, was checked earlier in M5
against a test server.

## Found and fixed

The first scenario run passed, but its agent had the fix written in. When
the agent had to learn the change from Orcheo instead, it hit a bug.
`resolve_recipe` with a refresh recorded the new listing, but the MCP
server served its cached catalog for up to 30 more seconds. During that
time `show_node` showed the old tool and `validate_recipe` rejected the
corrected recipe, expecting the old arguments. The MCP server now reads the
catalog again after every resolve.
[A test](../../../tests/test_remote.py) covers this; it fails without the
fix. The [design](../../design.md#remote-servers) records the behavior.

A first attempt from the committed scripts started the worker before the
runtime check. That check needs the worker's slot, so Orcheo refused it
with `WORKER_SLOT_HELD`, and the first delivery started no run because the
runtime wasn't approved. Orcheo behaved correctly. The recorded run follows
the operator guide's order and starts the worker last.
