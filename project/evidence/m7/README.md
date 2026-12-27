> Historical evidence. The local GitHub probe was retired in ORCH-119.
> Current hosted behavior is covered by the synthetic GitHub OAuth tests and
> the [operator migration guide](../../../deploy/README.md#migrate-local-github-pins).

# M7 GitHub PR triage curation

On 2026-12-26, the [probe](../../checks/curate_pr_triage.py) ran the official
GitHub MCP Server 2.4.1 Darwin arm64 binary against a loopback GitHub API.
The [release archive](https://github.com/github/github-mcp-server/releases/tag/v2.4.1)
was checked against its published SHA-256. The probe verifies the upstream
tool fingerprints before calling them. It uses a synthetic credential and
does not contact GitHub during the MCP calls.

The [public snapshot](github-pr-triage-public.json) used PR
[#4118](https://github.com/github/github-mcp-server/pull/4118), its check runs,
reviews and combined status. The [synthetic run](github-pr-triage-synthetic.json)
also exercised two pages of checks and reviews and a truncated status list.
Only counts and fingerprints are retained here.

## Contract findings

- `list_pull_requests` accepts owner, repo, state, page and perPage. Request
  only the fields needed and page until a short result. Use PR number as the
  unique identifier.
- `pull_request_read` requires owner, repo, pullNumber and method. The triage
  methods are `get_check_runs`, `get_reviews` and `get_status`. Each
  curated tool must fix its method and reject other methods.
- Checks return an object with `total_count` and `check_runs`. Reviews
  return an array. The probe rejects duplicate IDs, changing counts and
  incomplete check results. Bound the number of pages and fail closed.
- The server did not forward page arguments for `get_status`. Its status
  list can be shorter than `total_count`, so use the combined `state` for
  legacy commit statuses. GitHub documents the combined state separately
  from the paginated list. See the [status API](https://docs.github.com/en/rest/commits/statuses#get-the-combined-status-for-a-specific-reference)
  and [check runs API](https://docs.github.com/en/rest/checks/runs#list-check-runs-for-a-git-reference).
- A pending combined status with zero statuses means no commit statuses
  were reported. The public sample had 21 check runs and zero commit
  statuses. The synthetic sample returned a failure state with only 30 of
  31 statuses, demonstrating why the list alone is insufficient.

GitHub package 1.1.0 now ships the three curated reads. The checks decoder
compares the PR head before and after the reads with the combined status
SHA. GitHub's MCP check-run result omits the individual head SHA. Each
additional live request rechecks access and cancellation. The probe exercises
the shipped contracts against the pinned binary, including empty reviews.
The [sequential example](../../examples/github_pr_reads.py) and its
[fixture](../../examples/github-pr-fixtures/success.json) verify the normalized
contracts offline. The graph compiler extensions remain separate M7 tasks.

## Reproduce

Download the matching release archive from the linked release. The probe
accepts the published Darwin arm64, Linux arm64 and Linux x86_64 checksums.

```sh
uv run --locked python project/checks/curate_pr_triage.py --archive /path/to/github-mcp-server_Darwin_arm64.tar.gz
```

For the public snapshot, fetch the PR and the three REST responses into a
directory as `pr.json`, `checks.json`, `reviews.json` and `status.json`.
Use the PR's head SHA for the check-runs and combined-status endpoints, and
`per_page=100` for checks and reviews. Pass that directory with
`--samples /path/to/snapshot`. The current public results may differ from
the recorded snapshot.
