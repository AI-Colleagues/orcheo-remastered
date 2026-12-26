# M6 host verification

On 2026-12-26, the production host ran revision `b885c69`. Both services were
active. `orcheo doctor` passed with `STATE_VOLUME_NOT_INDEPENDENT`. The host
has a single disk. Restore verification was skipped at the owner's request.

## Takeover

An isolated workspace on the host used a synthetic HTTP MCP server and
transient systemd worker units. The server held a remote write in flight.
After the worker was killed, a replacement recovered the run as `unknown`.
The server received one write call. The production worker was not used for
this drill. The candidate-upgrade drill is recorded below.

## Webhook and event

A revision-specific approved webhook received a signed synthetic release
delivery twice over loopback. The responses were 202 and 200. One run
succeeded and one matching event was recorded and observed by an event
listener. The trigger was paused afterward. The delivery used the existing
GitHub and Linear OAuth connections.
Both configured GitHub token variables returned 401 when checked against the
existing test repository. No static-token connection was established.

The first public requests returned Cloudflare 403 with error 1010 because
Python used its default User-Agent. Retrying with a descriptive application
User-Agent succeeded. A signed synthetic delivery sent twice over public HTTPS
returned 202 and 200, with one successful run and one observed event. The
trigger was paused afterward.

## MCP

A scoped OAuth client used loopback transport with the configured public
resource identifier. It listed tools, published a read-only recipe, edited and
published a second revision, tested fixtures, previewed the revision and read
events. The test token was revoked afterward.

The same exercises passed through public HTTPS with the descriptive
User-Agent. A public OAuth MCP subscription acknowledged `orcheo://events` and
received a resource update for a read-only verification run. The matching
run succeeded and its event was recorded. The test token was revoked.

## Schedule

The read-only `m6-release-observe` recipe was scheduled every 15 minutes in UTC
at 13:35. The first firing succeeded at 13:45. The idle production worker was
restarted and returned to active. The trigger was pinned to the original
revision. A systemd timer was set to pause it on 2026-12-27.

At 15:09 UTC on 2026-12-26, six distinct due times from 13:45 through 15:00
had started and all six runs succeeded. No firing lacked a run. At the
owner's request, the trigger was subsequently paused and the timer and
follow-up verification automation were disabled on 2026-12-26. The owner
accepted the observed check and waived the full 24-hour window.

## Hosted database and operator findings

On 2026-12-26, the installed build initialized and migrated a uniquely named
empty database on the hosted PostgreSQL cluster. The check simulated default
grants for the three web API roles, followed the guide's revocation steps,
and found no effective table access for those roles across 24 tables.
The isolated database was removed afterward. Production data was unchanged.

The new migration protection and doctor check are covered by disposable
PostgreSQL tests. They have not been deployed to the production host.
The updated package was also tested from a private temporary directory on
the host against a uniquely named empty hosted database. Initialization
removed default grants for all three web roles across 24 tables. Doctor
detected a deliberately added PUBLIC grant, and migration removed it.
The isolated database and temporary package were removed afterward.
New grant tokens now require at least 32 characters. Existing tokens remain
valid until rotated or removed. Grants do not expire automatically.
The operator policy is to keep the CDN bypass rule for the Orcheo hostname.
Public requests to the console, JavaScript and CSS returned `no-cache` on
2026-12-26. JavaScript and CSS also retained their ETags.

The local PostgreSQL 17 suite passed with 696 tests and 74 skips on macOS.
The LangGraph semantics check and Ruff's F and E9 checks passed. The focused
permission tests also verified removal of default grants and doctor reporting.
Linux and opt-in physical restore checks were not run in this local suite.

## Requirement coverage

| Requirement | Evidence and limits |
| --- | --- |
| R10 | Isolated systemd takeover with a synthetic remote write returned unknown. Restore was skipped. |
| R13, R16 | Existing OAuth connections worked. The owner skipped static-token sign-in and restore verification. |
| R18 | A public OAuth MCP subscription and a live MCP subscriber both received resource updates. |
| R20, R21 | Signed delivery deduplicated and the approved revision ran once. Schedule passed its observed firings and worker restart. The owner waived the full 24-hour window. |
| R19 | Public ingress passed after using a descriptive User-Agent. |

## GitHub access

The existing Orcheo GitHub OAuth connection works. The GitHub connector
returned 404 for the private test repository and does not expose release or
webhook creation. A repository administrator can register the webhook and
publish a test release in GitHub. The owner subsequently skipped the
separate static-token check.

## Real GitHub release and live notification

On 2026-12-26, the test repository's GitHub webhook was registered for
release events and the Orcheo trigger was resumed. Publishing `v0.1.1` produced
one successful run (`run_658e5818fc1a47c2b55525d0ba5c8f34`) and one Linear
issue ([ORCH-116](https://linear.app/ai-colleague/issue/ORCH-116)). Other
release actions and the tag push were not matching deliveries and started no
runs. A second test release, `v0.1.2`, was published with a temporary MCP
agent subscribed to `orcheo://events`. The agent received a resource update
and read the matching successful run `run_6dbe955198f14dc4ba8b4ab6c80b8932`.
The second release created [ORCH-117](https://linear.app/ai-colleague/issue/ORCH-117).
Each published release started one run and created one issue. The temporary
subscriber was stopped afterward. The older test trigger remains paused.

The GitHub and Linear connections used OAuth. The owner skipped the
separate static-token connection. The isolated candidate-upgrade drill
passed below.

## Current runtime compatibility

The production workspace had no running or queued runs. Execution was paused,
the idle worker stopped, and `orcheo runtime check` passed for six revisions
with no blocked revisions. Execution resumed and the worker restarted. Four
schedule firings had started at their due times through 14:30 UTC, with no
skips. This checks the installed runtime. The isolated candidate-upgrade
exercise is recorded below.

## Candidate upgrade drill

On 2026-12-26, the [host drill](../../checks/m6_candidate_upgrade.py) ran
against a uniquely named PostgreSQL schema, a temporary copy of the installed
runtime, a loopback API and synthetic MCP peers. The production runtime and
workspace were unchanged. The temporary schema and files were removed after
the test, and both production services and the schedule timer remained active
at that time. The schedule and timer were later paused as recorded above.

| Check | Result |
| --- | --- |
| Baseline | Two revisions published and ran successfully. |
| Compatible server build | A patched synthetic Filesystem peer was approved after contract and fixture checks for both revisions. Both ran. |
| Missing evidence | Removing one revision's fixture evidence blocked submission. Rechecking restored the evidence and the run succeeded. |
| Disabled connection | The check covered both revisions while the connection was disabled. Re-enabling it allowed execution. |
| Compatible adapter candidate | A refactor changed the runtime ID. Both stored fixtures passed and both revisions ran. |
| Fixture regression | An injected failure blocked the affected revision. A run queued before the change failed before any calls, while the other revision succeeded. |
| Raw decoder regression | The raw contract check failed and blocked both revisions. Restoring the adapter made both revisions executable again. |

The drill uses synthetic server builds and an in-copy adapter change. It does
not install a newer LangGraph distribution or upgrade production. Run the same
compatibility checks against the actual candidate build before deploying it.

To repeat, review the script and run it as the Orcheo service account with the
host workspace environment loaded and `ORCHEO_M6_CANDIDATE_DRILL=1`. The
configured database account needs permission to create and drop the temporary
schema. The script expects the installed source and test fixtures under
`/opt/orcheo`.

## Release acceptance

On 2026-12-26, the owner accepted the M6 release gate and confirmed the Ubuntu
host used for verification is the production machine. The owner waived the
independent execution-state volume requirement for this installation.
The single-disk warning remains accurate. Restore verification and the
static-token check were skipped, and the full 24-hour schedule window was
waived. The new database permission protection passed isolated hosted tests.

## Production database protection rollout

On 2026-12-26, the database-only patch from PR 3 was applied to the installed
`b885c69` build. The patch changes table privilege handling in `storage.py`
and adds the database permission check to the existing `doctor.py`. Other
PR 3 changes, including the token policy, were not deployed.

Execution was paused and the idle worker stopped. Migration succeeded, the
API restarted, and the runtime check passed for six revisions with none
blocked. Doctor reported 17 passes, no failures and the accepted
`STATE_VOLUME_NOT_INDEPENDENT` warning. The database permission check passed,
with zero effective table grants to PUBLIC or the three known web API roles.

Execution resumed and both services were active. The public console asset
returned HTTP 200. The staging copy was removed and root-protected rollback
copies and check logs were retained on the host. The installed revision label
is `b885c69+db-permissions-c05ef76`.
