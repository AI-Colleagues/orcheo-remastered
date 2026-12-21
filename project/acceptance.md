# MVP implementation and release verification

**Status** M0–M4 verification accepted on 2026-12-18. The MVP is not yet released: remote servers, schedules and webhooks, agent notifications and public access ([M5](plan.md#m5--connect-remote-servers-and-work-from-anywhere)) and the release on the production host ([M6](plan.md#m6--release-the-mvp)) remain. This report records the M0–M4 evidence; M6 adds the release evidence.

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
provides generic CLI workflow guidance (validate an existing recipe, search
the catalog, inspect the matching contract, preview, and test). It supplies
none of the answers or expected tool argument values. This made the
documented discovery sequence explicit. The initial independent editing
trials repaired the recipe correctly but frequently skipped the required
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

## Requirements traceability

| Requirement | Evidence |
| --- | --- |
| R01 | Both curated upstream binaries executed through MCP using a scoped synthetic public-data gateway and disposable filesystem volume. The third-party fixture package compiles through the generic DSL. |
| R02 | Catalog discovery and inspection in 20 final independent agent trials; copied step examples, reviewed upstream schemas and selected tool fingerprints. |
| R03–R05 | Sequential route, registration-order independence, JSON value preservation, generated native graph names, source-location diagnostics, structured repair commands and rejection of unsupported syntax. |
| R06 | Five original fixtures, changed-target assertions, observed calls on failure and exact authoring/editing artifacts across the final independent gate. |
| R07 | Revision publication and base conflicts, fixture coverage, targeted binding refresh, policy changes, pin preservation, stored fixture evidence, compatible upstream patch checks and candidate regressions. |
| R08 | Explicit write set and revision-specific approvals, cross-recipe approval rejection, duplicate submission payload conflicts, complete request keys and wait exit codes. |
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
in M6. Nothing has been merged to `main` or deployed.
