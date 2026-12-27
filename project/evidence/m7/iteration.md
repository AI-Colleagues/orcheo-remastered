# M7 iteration and sandbox verification

Verified locally on 2026-12-26 using Python 3.12 and disposable PostgreSQL 17.
The full suite reported 751 passed and 74 skipped. Physical restore drills
were not enabled.

## Offline graph and fixture checks

The [triage harness](../../checks/m7_triage.py) combines the curated GitHub
contracts with synthetic Linear and notification responses. The Linear
arguments follow the [M6 verified recipe](../m6/release-to-issue/recipe.py).
The notification boundary uses a synthetic tool because Slack was excluded
from this work. No external issue or message is created by these checks.

The [no-Slack recipe](../../examples/pr_triage_no_slack.py) returns the
digest directly for a live test with the GitHub and Linear bindings.

The [fixture suite](../../examples/pr-triage-fixtures/) covers empty, single
and mixed batches. The mixed batch has two failing PRs and checks both
distinct ticket calls, the ordered verdicts and a single digest. The
[graph tests](../../../tests/test_m7_triage.py) also change `classify` to
return `pending` for a failed PR and verify the fixture fails. They check
scope isolation, item limits and independent tool and item concurrency.

The pinned GitHub MCP 2.4.1 archive was also rechecked against both local
snapshots. The synthetic probe passed with 101 checks and 101 reviews,
and the public snapshot passed with 21 checks and 4 reviews. Both
upstream fingerprints matched the [curation evidence](README.md).

## Durable dispatch

The [PostgreSQL worker tests](../../../tests/test_m7_worker.py) simulate
two writes with one lost reply and a separate child failing while a sibling
write is awaiting its reply. They check persisted invocation paths, the
successful and unknown outcomes, no digest dispatch, and no replay after
a new worker acquires ownership. Reservation tests cover the wrong path,
duplicate invocation and exhausted limit. A worker test also rejects a
wrong-path approval and confirms that a one-write limit sends only one
ticket request. The migration test removes paths
from stored records, runs migration twice and checks the fenced backfill
and idempotence. Another test publishes and runs a custom node through the
worker without a connection.

## Sandbox

The [node tests](../../../tests/test_nodes.py) cover isolated state, output
and fuel limits, unsupported syntax and imports, malformed output, traps
and invalid result types. They verify failed nodes block dependent writes.
The parent deadline is exercised separately from fuel exhaustion.
The pinned standalone check is run in CI with
`uv run --script project/checks/micropython_nodes.py`.

## Remaining live check

On 2026-12-26 the owner authorized `AI-Colleagues/orcheo-test` and the
Orcheo (`ORCH`) Linear team for the live run. The Linear connector listed
the team. The signed-in GitHub browser showed the private repository with
zero open and zero closed PRs. The GitHub connector returned 404 for the
repository. No test issues were created.

The owner requested an OAuth-only approach. The
[OAuth recipe](../../examples/pr_triage_oauth.py) now uses curated aliases
derived from the hosted GitHub connection's tool listing. The aliases pin the
upstream fingerprints, constrain methods and retain the normal pagination and
head checks. Disabling an upstream tool disables its aliases.

The [OAuth tests](../../../tests/test_github_oauth.py) exercise the worker
with synthetic OAuth providers for GitHub and Linear, including one failing
PR, one ready PR, one issue and a returned digest. They also cover paginated
reads and upstream tool restrictions. This is a simulated integration check.

The live run remains pending. The isolated local test workspace has GitHub
and Linear OAuth endpoints configured. Its GitHub App client must be
registered for the test instance's callback and installed on the test
repository before sign-in. See the [operator guide](../../../deploy/README.md#remote-mcp-servers).
The test repository also needs open PRs with representative check results,
including a failing check. Verify the resulting issue count and returned
digest using the OAuth recipe.
Slack remains excluded.
