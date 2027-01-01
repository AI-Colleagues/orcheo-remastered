# MVP implementation and release verification

**Status** M0–M4 verification accepted on 2026-12-18. The [M5 exit run](#m5-exit-run) passed locally on 2026-12-21. The owner accepted the [M6 release gate](plan.md#m6--release-the-mvp) on 2026-12-26 with the recorded waivers.

The final package was installed from its wheel on a disposable Ubuntu 24.04
arm64 machine. Verification used Python 3.12.3, the locked LangGraph 1.2.15
runtime, PostgreSQL 17.12, systemd with cgroup v2, bubblewrap 0.9.0, and a
separate host-mounted history-state volume. The upstream server builds were
verified using their published artifact checksums and a committed npm lock.

## Results

| Gate | Result | Evidence |
| --- | --- | --- |
| Automated acceptance | **79 distinct tests passed** (67 core tests and 12 physical restore drills) | [Full final Linux run, 78 passed](evidence/final-linux-tests.txt), [two additional/revised restore checks passed](evidence/physical-restore-extra.txt) |
| Pinned graph engine and supplied fixtures | **7 semantics checks and 5 fixtures passed** | [Installed-package offline run](evidence/final-linux-offline.txt) |
| Independent agent authoring | **10/10 passed** | [Authoring summary and transcripts](evidence/agent-authoring-final/summary.json) |
| Independent agent editing | **10/10 passed** | [Editing summary and transcripts](evidence/agent-editing-final/summary.json) |
| Real upstream MCP binaries and Linux confinement | **Passed with a scoped public-release gateway** | [Upstream curation and Linux evidence](evidence/upstream/README.md) |
| Private service, revision history and exact release export | **Passed** | [Live public-release workflow](evidence/upstream/live-workflow.json), [final installed-runtime run](evidence/upstream/final-installation.json) |
| Supervision, interrupted writes and recovery | **Passed** | [Cgroup takeover](evidence/upstream/worker-takeover.json), [actual upstream lost reply](evidence/upstream/lost-reply.json), [physical restore tests](../tests/test_physical_restore.py) |
| Build and runtime upgrades | **Passed** | [Approval and regression checks](evidence/upstream/upgrade.json), [schema drift rejection](evidence/upstream/contract-drift.json) |
| Physical host snapshot and replacement volume | **Passed** | [VM snapshot](evidence/upstream/host-snapshot.json), [missing external volume](evidence/upstream/replacement-without-state.json), [original host resume](evidence/upstream/original-host-resume.json) |
| GitHub provider release gate | **Closed by owner acceptance** | On 2026-12-18, the project owner accepted the [scoped public-release gateway](evidence/upstream/github-public-gateway.json) as sufficient for the MVP. The verified GitHub MCP binary returned the authentic public release through a synthetic route-scoped credential. |

The initial local suite passed 66 checks. The final Linux suite was expanded
for the actual upstream profiles, restore drills and newly observed
regressions. A tmpfs-backed test cluster exhausted the disposable VM's 4 GiB
memory limit during a repeated physical restore run. Moving physical backup
directories to disk-backed storage resolved the test-environment issue.
The GitHub test gateway was also restarted after that memory-pressure event,
and the final installed runtime passed its raw contract and fixture checks.

## Independent agent gate

Both final exercise sets used the packaged CLI, model `gpt-6.1-sol` with
medium reasoning, Codex CLI 0.159.3, the same recorded grader source digest,
and an isolated working directory for each attempt. The model's command
sandbox had network access disabled. The fixed budget was 40 tool calls;
the largest observed counts were 8 for authoring and 14 for editing.

The original exercise task instructions were preserved. The final harness
provides generic CLI workflow guidance (validate an existing workflow, search
the catalog, inspect the matching contract, preview, and test). It supplies
none of the answers or expected tool argument values. This made the
documented discovery sequence explicit. The initial independent editing
trials repaired the workflow correctly but frequently skipped the required
catalog search because the qualified tool name already appeared in source.
The exploratory and intermediate gate summaries are retained for regression
review. The CLI now also exposes structured catalog repair commands in
argument diagnostics.

The independent grader verified the resulting files and commands, including
the original success fixture rejection after the edit, connection alias
mismatch rejection, exact planned changes, and unchanged failure fixtures
with one observed read and zero writer calls.

## Reproduce

Install the locked package and run the core and opt-in physical checks.
Use a dedicated PostgreSQL database for the core tests and disposable
disk-backed directories for physical backups. Run as a non-root user with
PostgreSQL 17's binary directory on PATH, or named in `ORCHEO_PG_BINDIR`
when several versions are installed. The physical drills also run on macOS,
and CI runs them on every push in the `restore-drills` job.

```sh
uv sync --locked --no-editable
uv run --locked python project/checks/langgraph_semantics.py

ORCHEO_TEST_DSN=postgresql://orcheo@localhost/orcheo_test \
ORCHEO_PHYSICAL_RESTORE=1 \
ORCHEO_TEST_EXTERNAL_ROOT=/mnt/orcheo-independent-state/test-workspaces \
uv run --locked pytest --basetemp=/path/on/disk/orcheo-tests -q
```

The `ORCHEO_TEST_EXTERNAL_ROOT` volume must be separate from PostgreSQL
data and snapshot storage. Physical tests create and restore standalone
PostgreSQL clusters; the supplied DSN is used only by the core integration
tests. The Linux operator probes are under [checks](checks/) and require the
isolated deployment and approved upstream test profiles described in the
[operator guide](../deploy/README.md).

For independent agent exercises, use an installed non-editable Orcheo CLI
and an authenticated Codex CLI. The model, tool-call ceiling, transcripts,
final artifacts, and results are recorded by the harness. Run the two
exercise sets against the same installed package.

```sh
python project/checks/agent_exercises.py \
  --cli /path/to/installed/orcheo --model gpt-6.1-sol --effort medium \
  --attempts 10 --jobs 2 --out /path/to/new/evidence-directory
```

The harness can resume a gate interrupted by the model service's usage
limit with `--resume`, preserving the interrupted attempts and rerunning
only the infrastructure-interrupted trials.

## M5 exit run

On 2026-12-21 the remote workflow ran end to end through `orcheo serve`
behind a local TLS proxy on macOS. It started with adding the connection
through the console's API, then ran through a webhook-triggered run that
failed on a changed tool, to the agent's republished fix and re-pointed
trigger. The [run's record](evidence/m5-exit/README.md) describes the
setup, every step and what it found.

| Check | Result | Evidence |
| --- | --- | --- |
| Automated suite with PostgreSQL | **192 passed, 12 skipped** (the opt-in physical restore drills) | `pytest -q` on the same build |
| Sign-in through the public URL | **Passed** | Client ID metadata document, PKCE S256, `resource`, provider redirect through the proxy to the console's callback route ([scenario](evidence/m5-exit/scenario.json)) |
| Changed tool on a webhook run | **Passed** | `TOOL_CONTRACT_CHANGED` before the send, one paused trigger, `503 paused` for the next delivery, notification after 0.19 s |
| Agent's repair | **Passed** | Diagnostic and `show_node` reveal the new argument; republished with the new plan digest; trigger re-pointed with the new approval; next delivery files the issue |
| Secrets | **Passed** | The provider's tokens appear nowhere in the evidence, the 23 tables, the state files or the logs |
| Console in a browser | **Passed on loopback** | The browser couldn't trust the run's CA, so the console's pages and its add-and-sign-in form were checked on the server's loopback port ([screenshot](evidence/m5-exit/console-tools.jpg)) |

The run found one bug, now fixed: right after `resolve_workflow` recorded a
changed tool, the MCP server kept serving its cached catalog for up to 30
seconds.

To reproduce, use a PostgreSQL role that can create databases and a run
directory outside the repository. Then start the services in the operator
guide's order: the worker starts after the runtime check.

```sh
export ORCHEO_M5_RUN=/tmp/orcheo-m5
export ORCHEO_M5_ADMIN_DSN=postgresql://orcheo@localhost/postgres
uv run python project/checks/m5_exit/setup.py
sh project/checks/m5_exit/host.sh
uv run python project/checks/m5_exit/harness.py &
(set -a; . "$ORCHEO_M5_RUN/workspace.env"; uv run orcheo serve --synthetic) &
sh project/checks/m5_exit/admin.sh
(set -a; . "$ORCHEO_M5_RUN/workspace.env"; uv run orcheo worker --synthetic) &
uv run python project/checks/m5_exit/scenario.py
```

The proxy listens on port 8443, the API on 8745, the synthetic server on
9300 and its control endpoint on 9301. `--synthetic` lets the runtime check
and the worker start the controlled synthetic local test server without the Linux
sandbox. It doesn't change remote calls.

## Requirements traceability

| Requirement | Evidence |
| --- | --- |
| R01 | Both curated upstream binaries executed through MCP using a scoped synthetic public-data gateway and disposable filesystem volume. The third-party fixture package compiles through the generic DSL. |
| R02 | Catalog discovery and inspection in 20 final independent agent trials; copied step examples, reviewed upstream schemas and selected tool fingerprints. |
| R03–R05 | Sequential route, registration-order independence, JSON value preservation, generated native graph names, source-location diagnostics, structured repair commands and rejection of unsupported syntax. |
| R06 | Five original fixtures, changed-target assertions, observed calls on failure and exact authoring/editing artifacts across the final independent gate. |
| R07 | Revision publication and base conflicts, fixture coverage, targeted binding refresh, policy changes, pin preservation, stored fixture evidence, compatible upstream patch checks and candidate regressions. |
| R08 | Explicit write set and revision-specific approvals, cross-workflow approval rejection, duplicate submission payload conflicts, complete request keys and wait exit codes. |
| R09 | Verified tool schemas, legacy notification handling, repeated verification, actual changed-schema rejection, absent release suppression, approved destination restrictions, roots confinement, disabled or revoked access. |
| R10 | Conservative lost/error write handling, cancel/send race, actual cgroup supervisor takeover with a surviving upstream process, physical PostgreSQL base backups and retained-WAL replay, exact pending and divergent histories, interrupted file replacement and loss acknowledgments, actual VM snapshot and new volume, and old epoch rejection from a fresh CLI. |
| R11 | Safe provider diagnostics and run evidence, selected outputs, encrypted payload expiry with deduplication preserved. The retained evidence was scanned for the synthetic provider/test secrets and common credential prefixes. |
| R12 | Foreign revision and run IDs are inaccessible across synthetic workspace boundaries. |

## Verification decision

On 2026-12-18, the project owner explicitly accepted the scoped
public-release gateway as sufficient GitHub provider integration evidence
for the private MVP. The test exercised the verified upstream GitHub and
Filesystem MCP binaries, authentic public release data, route-scoped
synthetic authorization, the Linux sandbox, and the complete reviewed
workflow. Production GitHub connections require repository-scoped read-only
credentials and reviewed repository permissions during deployment.

Milestones M0 through M4 are accepted. The recorded evidence closes the
M4 verification gate. On 2026-12-21 the owner added remote servers, schedules
and webhooks, agent notifications and public access to the MVP, so the release gate now closes
in M6. The MVP's code, through M5, was merged to `main` on 2026-12-25, ahead
of that gate. The full release was deployed on 2026-12-26.

## M6 review evidence

The [console and MCP review](evidence/m6/interface-test.md) (ORCH-106)
records the supported workflow and the public OAuth exercise. The
[operator review](evidence/m6/operator-experience.md) (ORCH-107) records the
production deployment, health checks, and classified findings. These reviews
are complete. The owner accepted the [M6 release gate](plan.md#m6--release-the-mvp)
on 2026-12-26 and confirmed that the Ubuntu host used for verification is
the production machine.

[M6 host verification, 2026-12-26](evidence/m6/verification-2026-12-26.md)
adds partial evidence for R10, R13, R18, R19, R20 and R21. Public ingress
passed. The owner accepted the observed schedule firings and worker restart
and waived the full 24-hour window. Restore verification was skipped at the
owner's request.

Public OAuth MCP authoring, editing, maintenance and resource subscription
passed on 2026-12-26. A signed synthetic webhook also passed over public HTTPS.
The real GitHub release delivery also passed, including a live MCP event
notification. The owner skipped the static-token connection. See the
[host verification](evidence/m6/verification-2026-12-26.md).

## M6 requirements traceability

The [requirements](requirements.md) and [host verification](evidence/m6/verification-2026-12-26.md)
record the scope and limits of each check. The R01–R12 results above cover the
core service. The [M5 exit run](#m5-exit-run) and its
[scenario](evidence/m5-exit/README.md) cover remote connections and triggers.

| Requirement | M6 evidence and remaining work |
| --- | --- |
| R13 | Linear and GitHub OAuth connections worked. The owner skipped the separate static-token connection. |
| R14–R15 | The M5 scenario verified remote contracts, changed-tool rejection and repair. The real GitHub release run also succeeded. |
| R16 | Console OAuth sign-ins worked. The owner skipped the restore after refresh-token rotation. |
| R17 | The installed runtime check passed for six revisions. The [isolated candidate drill](evidence/m6/verification-2026-12-26.md#candidate-upgrade-drill) passed with synthetic adapter and server candidates, including regression blocking and recovery. |
| R18 | A public OAuth MCP subscription and a live subscriber received resource updates for completed runs. |
| R19 | Public HTTPS, authentication boundaries and ingress checks passed on the host. |
| R20–R21 | Approved GitHub release deliveries produced one run and one issue per release. The observed schedule firings and worker restart passed. The owner waived the full 24-hour window. |

The hosted-database guide and permission protection passed on an isolated
empty hosted database. The database-only patch was deployed to production on
2026-12-26. The token and CDN policies are recorded in the design and operator
guide. The token policy changes in PR 3 were subsequently deployed with the
[full release](evidence/m6/full-rollout-2026-12-26.md).
The local PostgreSQL 17 suite passed with 696 tests and 74 skips on macOS.
The owner accepted M6 on 2026-12-26 and waived the independent-volume
requirement for this production installation. The single-disk
`STATE_VOLUME_NOT_INDEPENDENT` warning remains. Restore and static-token
verification were skipped, and the full 24-hour schedule window was waived.

## M7 development checks

The [GitHub PR curation](evidence/m7/README.md) passed against the pinned MCP
binary with synthetic and public snapshot data. The [graph route checks](evidence/m7/graph-routes.md)
cover forks, joins and restricted conditions. The full local suite with a
disposable PostgreSQL 17 database passed 724 tests with 74 skipped on
2026-12-26. These changes have not been deployed to production.

## M7 verification

The [M7 iteration evidence](evidence/m7/iteration.md) records the offline
triage, sandbox and PostgreSQL worker checks and the live OAuth run.
The run created one Linear issue and returned one digest. Slack curation
and live notification verification were excluded by the owner on 2026-12-26.

The [Linux browser checks](evidence/browser-linux-2026-12-27.md) cover
production doctor, sandbox refusal, request filtering, worker cleanup, OOM
recovery and the API runtime check. A cold kernel-boot measurement remains
open after the OrbStack machine restart probe.

## MCP dialect discovery

On 2026-12-27, a synthetic stdio client read the dialect resource, inspected
tool contracts, validated and previewed the release workflow, tested its
fixture, and changed the export filename and matching fixture. It also
validated and tested the documented child graph with branching and iteration.
An in-process HTTP server check verified that dialect reads need no workspace
permission and event reads still require read access.

The Python 3.12 locked environment passed the LangGraph semantics check,
`ruff check --select F,E9 src tests` and the synthetic suite (574 passed,
260 skipped). No database, live provider, production workflow or physical
restore drill was used. Run the checks as described in the README; database
and platform dependent tests require their documented prerequisites.

The stdio discovery test also retrieves the examples from the actual
`validate_workflow` and `test_workflow` tool descriptions, checks their versions
against `show_node`, and validates and runs the fixture together. The
2026-12-27 synthetic rerun passed 574 tests with 260 skipped.

## ORCH-119 · Hosted GitHub migration

The former local GitHub acceptance results above are historical. The hosted
connection uses the provider's current tool listing and OAuth permissions.
Synthetic catalog and fixture checks cover the migrated release and PR examples.
Live GitHub access, production migration and deployment require separate
verification on an authorized workspace.

## ORCH-109 · Workflow terminology

On 2026-12-27, the earlier isolated run without PostgreSQL passed 608 tests
and skipped 267. At head `2395e72`, the synthetic suite on a disposable,
loopback-only PostgreSQL 17 container passed 808 tests and skipped 74. Both
runs deselected the environment-example shell test to avoid reading environment
files. The package metadata follow-up reproduced 808 passed, 74 skipped and
1 deselected on PostgreSQL 17.10. The remaining skips cover Chromium and its
Linux sandbox, Linux-only address-space checks and opt-in physical restore
drills. The container was removed. The LangGraph semantics check passed all 9
tests and `ruff check --select F,E9 src tests` passed.

The new checks exercise canonical and legacy MCP calls, permission filtering
and identical API route handlers. Existing signed locks and stored records
retain their original fields.

## ORCH-112 · Private persistent reminders

On 2026-12-28, the locked Python 3.12 suite on disposable PostgreSQL 17 and
Redis passed 934 tests, skipped 75 and deselected one. The environment example
shell test was deselected to avoid reading environment files. The skips include
Chromium, platform-specific checks and opt-in physical restore drills.
The LangGraph semantics check passed all 9 tests. Ruff F/E9 and the diff check
passed. CI covers the documented Linux and restore prerequisites.

## ORCH-130 · Celery background maintenance

On 2026-12-28, the locked Python 3.12 suite on disposable PostgreSQL 17 and
Redis passed 943 tests, skipped 75 and deselected one. The environment example
shell test was deselected to avoid reading environment files. The skips include
Chromium, platform-specific checks and opt-in physical restore drills.
The LangGraph semantics check passed all 9 tests. Ruff F/E9 and the diff check
passed. The focused workflow and background suites passed 22 tests.
CI covers the documented Linux and restore prerequisites.


## ORCH-131 · Remote sign-in completion fencing

On 2026-12-28, the locked Python 3.12 suite passed 955 tests, skipped 75 and
deselected one on disposable PostgreSQL 17.12 and Redis 7 containers bound to
loopback. The environment example shell test was deselected to avoid reading
environment files. Skips include Chromium, platform-specific checks and opt-in
physical restore drills. The LangGraph semantics check passed all 9 tests,
Ruff F/E9 and the diff check passed, and 11 focused concurrent OAuth and
refresh tests passed.

The synthetic provider tests pause an issued authorization-code exchange
while disconnect, removal or a newer sign-in proceeds. They verify canceled
credentials cannot return, newer grants survive, and re-enabling during cleanup
cannot use the disconnected generation. Discovery and static-token replacement
are also tested across disconnect.

## ORCH-131 · Canceled reauthorization cleanup

On 2026-12-28, the locked Python 3.12 suite passed 958 tests, skipped 75 and
deselected the environment example on disposable PostgreSQL 17 and Redis 7.
Eight focused PostgreSQL tests passed, including provider-wide revocation,
subsequent refresh and a new sign-in completing before disconnect cleanup.
The LangGraph semantics check passed 9 tests, and Ruff F/E9 and the diff check
passed. Physical restore and platform dependent checks remain skipped.

## ORCH-131 · Interrupted disconnect recovery

On 2026-12-28, the locked Python 3.12 suite passed 960 tests, skipped 75 and
deselected the environment example on disposable PostgreSQL 17.12 and Redis 7.
All eight focused OAuth refresh tests passed. The regression interrupts
cleanup after disconnect, re-enables seven connections and verifies their
sign-ins are required while a healthy due connection refreshes. LangGraph
semantics passed 9 tests, and Ruff F/E9 and the diff check passed. Physical
restore, Chromium and platform-dependent checks remain skipped.

## ORCH-131 · Unreadable credential recovery

On 2026-12-28, the locked Python 3.12 suite passed 963 tests, skipped 75 and
deselected the environment example on disposable PostgreSQL 17.12 and Redis
7.4.12 bound to loopback. Skips include Chromium, platform checks and opt-in
physical restore drills. The LangGraph semantics check passed 9 tests; Ruff
F/E9, JavaScript syntax and the diff check passed. The focused OAuth and
disconnect checks passed 37 tests.

Synthetic credentials encrypted with different keys verify that healthy
connections refresh, unreadable sign-ins appear required, and doctor reports
the mismatch. The tests cover refusal before an OAuth exchange, recovery by
disconnecting and signing in again, and preservation of a newer credential
encrypted under another key during delayed disconnect cleanup.

## ORCH-131 · Partial revocation reporting

On 2026-12-28, the locked Python 3.12 suite passed 981 tests, skipped 75 and
deselected the environment example on disposable loopback PostgreSQL 17 and
Redis 7. The focused OAuth suite passed 29 tests. Synthetic provider responses
cover failures and exceptions for each current and deferred token, missing
endpoints, and disconnect cleanup after partial revocation. The LangGraph
semantics check passed 9 tests. Ruff F/E9, JavaScript syntax and the diff check
passed. Chromium, platform checks and opt-in physical restore drills remain
skipped.

## ORCH-131 · Cached dispatch and replacement grants

On 2026-12-28, the locked Python 3.12 suite passed 985 tests, skipped 75 and
deselected the environment example on disposable loopback PostgreSQL 17.12
and Redis 7.4.12. Chromium, platform checks and opt-in physical restore
drills remain skipped. The focused OAuth suite passed 33 tests. The
LangGraph semantics check passed 9 tests, and Ruff F/E9 and the diff check
passed.

Synthetic tests cover a prepared header across disconnect and re-enablement,
including a provider reusing the same token in a later generation. A
concurrent PostgreSQL test interrupts disconnect cleanup after preparation
and verifies no tool call is sent. Reauthorization tests verify that both
grants survive until disconnect and are revoked with token-specific and
provider-wide revocation.

## ORCH-120 · Mailbox migration

On 2026-12-28, the locked Python 3.12 suite passed 962 tests and skipped 75
against disposable PostgreSQL 17 and Redis containers. The containers were
removed after the run. The skips cover optional browser, platform and physical
restore prerequisites. The LangGraph semantics check passed all 9 tests.
Ruff F/E9 and the diff check passed.

The mailbox checks use a synthetic mailbox over loopback TLS for IMAP and
SMTP, along with an in-memory provider for failure cases. They cover search,
reading, threads, attachments, drafts, reply, forwarding, invitation responses,
message organization, recipient policy, grant isolation, revocation and
uncertain writes. A database-backed workflow test exercises enrollment,
reviewed sending, encrypted scheduled inputs, one-off firing and revocation.
No live provider mailbox was accessed. Provider-specific authentication,
folder conventions and real delivery still need verification with a separately
authorized disposable mailbox before deployment. See the
[operator guide](../deploy/mail-adapter.md) for configuration and recovery.

### Protected trigger review

On 2026-12-28, synthetic tests verified that protected webhook previews withhold
resolved inputs for read-only and execute grants. They also cover validation
path redaction, rejection of re-pointing without fresh inputs and ordinary
unprotected previews. The integrated locked Python 3.12 suite passed 1004 tests
with 75 skipped against task-owned PostgreSQL 17 and Redis 7 containers.
One environment-file test was deselected. The semantics check passed all 9
tests, Ruff F/E9 and the diff check passed, and all 12 physical restore drills
passed in an isolated Linux PostgreSQL 17 container.

## ORCH-133 · Bounded IMAP address fallback

On 2026-12-28, the locked Python 3.12 suite passed 1,040 tests against disposable
PostgreSQL 17 and Redis 7. It skipped 75 optional tests and deselected the
environment-file example. The focused synthetic mailbox and transport suites
passed 90 tests. A resolver regression verifies that a failed checked public
address leaves time to try the next address under the same deadline. All 9
LangGraph semantics checks, Ruff F/E9 and the diff check passed. Physical
restore and browser checks remain subject to their documented CI prerequisites.

The subsequent transport recovery fix passed 1,057 tests with 75 skipped and
the environment-file example deselected against task-owned PostgreSQL 17.12
and Redis 7.4.12. The mailbox provider suite passed 72 tests, including literal
limit aborts and later SEARCH failures. All 9 semantics checks, Ruff F/E9,
the lockfile check and `git diff --check` passed. The suite used a copied
Python 3.12 environment with `uv run --locked --no-sync --offline`.

## ORCH-131 · Integration with mailbox enrollment

On 2026-12-28, the merged OAuth refresh and mailbox administration changes
passed 1,062 tests with disposable PostgreSQL 17 and Redis 7. The suite skipped
75 optional tests and deselected the environment-file example. The focused
remote, OAuth and mailbox binding suites passed 294 tests with 2 skipped.
The regression test verifies that OAuth enrollment preserves mailbox authority
and rejects retargeting on reauthorization. All 9 LangGraph semantics checks,
Ruff F/E9 and the diff check passed. Physical restore and browser checks remain
subject to their documented CI prerequisites.

## ORCH-136 · Supabase persistence contract

The [contract](supabase-persistence-contract.md) specifies a restricted typed
operation and scoped credentials. The offline SQLite reference model checks
concurrent duplicates, conflicts, scope isolation, lifecycle closure and
readback after a lost reply. Run
`uv run --locked pytest -q tests/test_supabase_persistence_contract.py`.
This model does not verify Supabase permissions or an installed function;
no hosted connection or migration was used. ORCH-137 supports the scoped
inspection URL. Verify the project grant and required read tools before
enabling inspection.

## ORCH-134 · Direct Stalwart OAuth

On 2026-12-29, synthetic TLS IMAP and SMTP tests exercised XOAUTH2 alongside
the existing password transport. The direct enrollment tests cover PKCE,
profile isolation, refresh rotation, revoked consent and recipient checks.
The database-backed test in `tests/test_stalwart.py` exercises enrollment,
reviewed execution and disconnect with a synthetic OAuth provider.

Run the checks with a disposable PostgreSQL 17 database as described in the
operator setup above. A real Stalwart mailbox was unavailable for this run.

## R2 transfer contract investigation

The [R2 contract investigation](r2-transfer-contract.md) records public
documentation reviewed on 2026-12-29 and the limits of the evidence. Run
`uv run --locked pytest -q tests/test_r2_contract.py` for synthetic boundary
checks. These checks do not contact Cloudflare or validate a deployed adapter.

## ORCH-138 · Integrated mailbox tools

The [verification record](evidence/orch-138-2026-12-29.md) covers direct
discovery, authorization, exact approval, recipient changes, durable claims,
scheduled sends and revocation. Tests use synthetic mail and OAuth providers
with a disposable PostgreSQL 17 instance. No live mailbox was contacted.

### ORCH-138 review follow-up

The [review verification record](evidence/orch-138-review-2026-12-29.md)
covers two-actor access, signed cancellation and the workspace pause fence.

## ORCH-139 · Deployment review follow-up

The [recovery and trust verification](evidence/orch-139-recovery-2026-12-29.md)
records the latest synthetic checks, physical restore results and remaining
Ubuntu deployment limits.

The subsequent namespace review and its verification limits are recorded in
[the 2026-12-29 follow-up](evidence/orch-139-namespace-2026-12-29.md).

The [2026-12-29 verification record](evidence/orch-139-review-2026-12-29.md)
records the deployment regression checks, suite results and platform limits.

The [bootstrap provisioning guide verification](evidence/orch-139-bootstrap-guide-2026-12-29.md)
records the documentation checks, deployment unit tests and platform limits.

## ORCH-140 · Stalwart identity enrollment

On 2026-12-29, the focused enrollment, legacy profile, IMAP and SMTP TLS tests
passed 47 checks using synthetic OAuth and mail services and disposable
PostgreSQL 17. The checks cover confirmation, workspace and subject binding,
reassignment, abandoned-grant revocation, policy changes, recipient limits
and certificate verification. No live mailbox was contacted.

Run `uv run --locked pytest -q tests/test_stalwart_enrollment.py
tests/test_stalwart_starttls.py tests/test_stalwart.py
tests/test_mail_imap_transport.py tests/test_mail_smtp_transport.py` with
`ORCHEO_TEST_DSN` pointing to a disposable PostgreSQL 17 database.

## CI sharding and timing (2026-12-29)

ORCH-141 addresses the core acceptance job's critical path. The successful
[baseline run](https://github.com/AI-Colleagues/orcheo-remastered/actions/runs/52513165218)
took 742 seconds for acceptance, including 672 seconds for pytest, 27 seconds
for container initialization, 21 seconds for browser dependencies and 4 seconds
for browser installation. The restore job took 66 seconds. The
[second baseline](https://github.com/AI-Colleagues/orcheo-remastered/actions/runs/52506045242)
took 652 seconds for acceptance, including 586 seconds for pytest, and 54
seconds for restore. Job durations include setup; queue time is separate and
depends on runner availability.

Four independent shards preserve the full collection and service prerequisites.
A local Python 3.12 collection contained 1,370 tests, assigned 334, 343, 349
and 344 to the respective shards, with no overlap or omissions.

The successful [hosted PR run](https://github.com/AI-Colleagues/orcheo-remastered/actions/runs/52532968098)
at `a4f0081` passed all four shards, the aggregate acceptance check and
restore drills. Pytest reported 1,357 passed and 13 skipped across shards.

| Measurement | Baseline 52513165218 | Baseline 52506045242 | Sharded 52532968098 |
| --- | --- | --- | --- |
| Acceptance job / longest shard job | 742s | 652s | 256s |
| Pytest / longest pytest shard | 672s | 586s | 204.91s |
| Restore job | 66s | 54s | 51s |

The shard pytest times were 126.66s, 178.82s, 156.58s and 204.91s
for shards 0–3. The baseline pytest log timings were 670.32s and 585.08s. The longest
pytest shard was about 69% and 65% shorter than those timings. The aggregate job took 2s and
restore pytest took 18.56s. The workflow was created at 13:41:01 UTC and
updated at 13:45:39 UTC, an elapsed 278s on 2026-12-29. This includes
workflow scheduling and completion overhead. Job logs span approximately
270s from first shard start to aggregate completion, excluding initial queue
time. Baseline acceptance job times and the sharded longest job time compare
job durations, while the 278s figure describes the whole workflow.

Shard setup before pytest took approximately 38–49s each. Browser and triage
tests feature among the slowest phases, and the 78s spread between fastest
and slowest pytest shards leaves room for better balancing. Each shard
repeats setup and services, increasing total runner cost. Runner availability,
queue time and setup vary between runs. This is one successful hosted
measurement at `a4f0081`; the subsequent documentation-only head requires
its own CI run.

To reproduce selection locally, use
`uv run --locked python -I -m pytest -p project.checks.pytest_shard --ci-shard=0/4 --durations=20`
and repeat for indices 1 through 3 with the same disposable service
prerequisites as the full suite. Run `uv run --locked pytest -q` for the
unsharded suite.

## Browser dependency setup bounds (ORCH-150, 2026-12-29)

The duplicate push runs for [#35](https://github.com/AI-Colleagues/orcheo-remastered/actions/runs/52548878601)
and [#37](https://github.com/AI-Colleagues/orcheo-remastered/actions/runs/52562643776)
showed prolonged `install-deps` setup while their PR runs passed. These were
runner setup stalls; a targeted retry of #35 succeeded. They do not establish
a code failure or a guaranteed package installation time.

Each shard now permits two attempts of 240 seconds, with a five second delay
and bounded TERM and KILL cleanup periods of 15 seconds each. The supervisor
waits for descendants and checks apt and dpkg locks before retrying. It reports
safe failure categories without printing installer output. SIGINT and SIGTERM
trigger a separate cleanup budget of 1.5 seconds for TERM and 3 seconds total,
and prevent retries. The workflow replaces its entry shell with the wrapper
so runner signals reach it. The wrapper reports a fixed diagnostic if the
supervisor fails to start or exits unsuccessfully, preserving its exit status.
The step has a ten minute
outer timeout. A failed setup fails its shard and the required aggregate check;
Chromium installation and tests still run only after successful setup.
Run `uv run --locked python -I project/checks/browser_setup_bound.py` for the
synthetic check. Linux checks include a detached TERM-ignoring child and a
held advisory lock, including cancellation by both signals. A fake sudo
exercises wrapper startup failure and cancellation forwarding. The Linux check
also signals the workflow's outer shell and verifies that a detached child
ignoring TERM is stopped within the runner's cancellation window, including
when cancellation arrives during timeout cleanup. No check invokes real sudo
or installs packages.

[Run 52565964413](https://github.com/AI-Colleagues/orcheo-remastered/actions/runs/52565964413)
completed successfully: all four shards, the aggregate acceptance check and
restore drills passed. Dependency and Chromium installation succeeded on all
shards. The available job summaries do not include step durations; timing of
the new cancellation changes remains to be verified in the next hosted run.

To retry a failed setup, inspect the failed shard's step and its timeout or
exit status, then use **Re-run failed jobs** in the GitHub Actions run (or
`gh run rerun RUN_ID --failed`). Check that all four shards, the aggregate
acceptance check and restore drills pass on the new attempt. Persistent
failures need runner or package repository investigation. Hosted timing for
the new limit must be measured on the resulting PR run; network and apt mirror
availability remain external dependencies.

## ORCH-152 · Stale schedule pause (2026-12-30)

The synthetic PostgreSQL regression intervenes after the firing transaction
rolls back and before the pause transaction locks the trigger. It covers
repair, resume, manual pause and a recovered evaluator. The existing
single-invalid-schedule test also verifies that other due schedules fire.

Run `pytest -q tests/test_triggers.py -k 'invalid_schedule_pause_rechecks_after_rollback or one_schedule_never_stops_the_others'` with a disposable PostgreSQL 17 UTF-8 database in `ORCHEO_TEST_DSN`. All five cases passed locally. The LangGraph semantics check and `ruff check --select F,E9 src tests` also passed.

The local Python 3.12 suite passed 1,277 tests with 82 skipped against the
isolated PostgreSQL 17 database. The deploy and operator test modules were
excluded to avoid reading environment files. Locked environment sync could
not download dependencies because DNS access was unavailable, so the existing
Python 3.12 environment was used. Physical restore remains opt-in.


## ORCH-163 · Optional inference MCP (2026-12-31)

The synthetic tests in `tests/test_inference_mcp.py` cover ordered scoring,
overlap, thresholds, selection limits, fallback, malformed replies, strict schema
validation, refusal, incomplete responses, URL preservation, and offline stdio
contracts. They use mocked HTTP and synthetic text. Run
`uv run --locked pytest -q tests/test_inference_mcp.py tests/test_diagnostic_codes.py tests/test_mcp.py`.
The LangGraph semantics check and `ruff check --select F,E9 src tests` also
passed locally. The deploy and operator test modules were excluded from the
local suite to avoid reading environment files.

Representative authorized evaluation and verification of the private workflow
binding remain pending. No live provider request was made. The binding must
keep raw source out of persisted workflow source, run inputs and final outputs.

Review follow-up: synthetic subprocess tests verify that discovery and contract
checks reject broken or differing production tool lists while matching fixtures
pass. Selection limits expressed as integral JSON numbers are normalized before
the provider call. The focused command above, the LangGraph semantics check and
the Ruff check passed locally.

The operator guide's synthetic workflow and fixture are compiled and run
offline by `tests/test_inference_binding.py`. The check verifies the upstream
mapping, both inference calls and the derived output projection. Run
`uv run --locked pytest -q tests/test_inference_binding.py`. This verifies the
example, while the private binding and representative evaluation remain pending.

The schema regression tests reject root `anyOf` before any provider call and
exercise nested `anyOf` with a synthetic response. The focused inference,
binding, diagnostic and MCP tests passed (65 tests), as did the 9 LangGraph
semantics checks and Ruff. The dated plan entries retain the private binding
and authorized evaluation as open work.

URL regression tests cover nested strings and keys, Markdown links, multiple
URLs, balanced brackets, sentence punctuation, and invented or changed URLs.
The extraction test uses a synthetic provider and confirms no URL fetch is
made. Run `uv run --locked pytest -q tests/test_inference_mcp.py`.

Additional synthetic cases verify apostrophes in URL paths and queries,
including quoted prose and Markdown, and reject altered suffixes. The focused
inference, binding, diagnostic and MCP suite passed 95 tests, along with nine
LangGraph semantics checks and Ruff F/E9.

Further synthetic regression cases preserve trailing punctuation in standalone
URLs, Markdown links, angle brackets and quotes, and reject changed queries.

## ORCH-164 · Persistent console sign-in

The console tests cover shared storage, expired access, concurrent renewal,
interrupted responses, sign-out, revoked sessions and unavailable Web Locks.
The Chromium test closes and reopens a temporary browser profile and exercises
real cross-tab locks. PostgreSQL tests cover recovery of the same exchange,
replay detection, expiration and OAuth isolation.

Run `uv run --locked pytest -q tests/test_console_session.py
tests/test_console_session_browser.py tests/test_auth.py` with Chromium
installed and `ORCHEO_TEST_DSN` pointing at a disposable PostgreSQL 17 database.
The seven-day absolute default remains configurable for new sessions.

## ORCH-167 · Official SDK for built-in MCP servers

On 2027-01-01, Python 3.12.6 and `uv sync --locked` installed `mcp` 2.2.0.
The SDK wire tests compare the full tool listings and fingerprints with the
reviewed contracts, exercise successful and failed calls through `StdioSession`,
and verify the filesystem boundary and request size limit. Built-in runtime
checks passed with synthetic inference and a disposable export on PostgreSQL
17. The custom client and agent MCP endpoint were unchanged.

The synthetic regression suite passed **1,595**, with **86 skipped**, using
disposable PostgreSQL 17 and Redis 7. Deployment and operator modules were
excluded to avoid reading environment files. The browser suite with a temporary
Chromium installation passed **231**, with **1 skipped** (Linux only). Nine
LangGraph semantics checks and Ruff F/E9 passed. The macOS run did not exercise
Linux bubblewrap confinement or physical restore drills; those remain CI checks.

```sh
uv sync --locked --python 3.12
uv run --no-env-file --locked python project/checks/langgraph_semantics.py
ruff check --select F,E9 src tests
# Set ORCHEO_TEST_DSN and ORCHEO_TEST_REDIS_URL to disposable instances.
uv run --no-env-file --locked pytest -q \
  --ignore=tests/test_deploy.py --ignore=tests/test_deploy_upgrade_recovery.py \
  --ignore=tests/test_operator.py
# Install Chromium in a temporary directory, then run local browser fixtures.
PLAYWRIGHT_BROWSERS_PATH=/tmp/orcheo-test-chromium uv run --no-env-file --locked orcheo browser install
PLAYWRIGHT_BROWSERS_PATH=/tmp/orcheo-test-chromium uv run --no-env-file --locked pytest -q \
  tests/test_browser.py tests/test_builtin_mcp_sdk.py
```

### ORCH-167 · Wire compatibility follow-up (2027-01-01)

Synthetic stdio tests cover unknown methods before and after initialization,
deep browser arguments and results through 900 levels, and UTF-8 output near
the client frame limit. They use `StdioSession` and the real browser tool
handler with a synthetic page visitor. All **22** SDK tests passed. The local
Chromium suite with the SDK tests passed **218**, with **22 skipped** (no test
database and platform-specific checks). The nine LangGraph semantics checks
and Ruff F/E9 passed. The browser checks used a temporary Chromium install.

```sh
uv sync --locked --python 3.12
uv run --no-env-file --locked python -m pytest -q tests/test_builtin_mcp_sdk.py
uv run --no-env-file --locked python -m pytest -q tests/test_browser.py tests/test_builtin_mcp_sdk.py
```
