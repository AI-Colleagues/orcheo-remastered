# Upstream Linux release-gate evidence

The disposable Ubuntu 24.04 arm64 machine used PostgreSQL 17.12, systemd,
cgroup v2 and bubblewrap 0.9.0. Its history-state directory was mounted from
a separate host volume. The upstream builds and exact artifact/contract
fingerprints are recorded in [builds.json](builds.json).

The GitHub MCP binary was obtained from
[GitHub MCP Server v2.4.1](https://github.com/github/github-mcp-server/releases/tag/v2.4.1)
and verified against the published Linux arm64 archive SHA-256. Its selected
tool advertised a legacy text result schema. The Filesystem package was
[2.5.0](https://www.npmjs.com/package/@modelcontextprotocol/server-filesystem/v/2.5.0)
with the committed [npm dependency lock](../../../deploy/filesystem-server/package-lock.json)
and checksum-verified Node 24.12.0. The compatible patch used Node 24.13.0.

## Results

| Evidence | Observed outcome |
| --- | --- |
| [GitHub schema](github.json) | Exactly one selected read-only tool, legacy protocol, no tool-list notifications. |
| [Public release gateway](github-public-gateway.json) | The actual GitHub MCP binary decoded the freshly fetched public v2.4.1 release, an absent-body case and a 404 case. The gateway served the fetched public response and controlled error cases under a route-scoped synthetic credential. |
| [Filesystem schema and raw replies](filesystem.json) | The actual Filesystem MCP binary wrote the expected bytes to the disposable test volume and refused directory and outside-directory targets. The sandbox had only loopback networking and protected read-only mounts. |
| [Patched Filesystem and roots](filesystem-patched.json) | Identical contract fingerprint under Node 24.13.0, out-of-scope client-supplied root rejected, existing inode preserved during overwrite. |
| [Live workflow](live-workflow.json) | Published the release recipe and its edited destination. Each approved run wrote exactly 1,874 bytes, reported tag v2.4.1, and preserved the original file on absent notes. Unapproved and revoked queued writes were blocked. |
| [Worker takeover](worker-takeover.json) | Lost PostgreSQL advisory session; replacement refused while worker held the slot; replacement refused again while an actual upstream MCP peer survived; after cleanup the interrupted reservation was unknown and the next queued run succeeded. |
| [Actual upstream lost reply](lost-reply.json) | The actual file overwrite completed before its reply was deliberately withheld. Recovery marked the run unknown, an identical retry returned that run, and the destination was not overwritten a second time. |
| [Final installation](final-installation.json) | The non-editable installed wheel passed runtime evidence checks and both retained revisions produced the verified bytes. |
| [Upgrade](upgrade.json) | Compatible build approved against existing revisions; missing fixture evidence blocked execution; fixture-regressing and raw-decoder-regressing runtime candidates blocked the affected revisions; restored runtime succeeded. |
| [Schema drift](contract-drift.json) | A deliberately changed upstream schema fingerprint prevented candidate build approval and new write submission. |
| [Host snapshot](host-snapshot.json) | Real copy-on-write VM clone restored a queued run while the independent volume contained the later cancellation. Submissions, resume and supervised claims were rejected, and inspection was explicitly unverified. |
| [Replacement volume](replacement-without-state.json) | The same VM clone with a new empty state volume began paused and blocked execution. |
| [Original host resume](original-host-resume.json) | The original database and external state were verified and execution could be explicitly resumed. |

The upstream Filesystem changelog documents the in-place overwrite semantics.
An interrupted write can leave a partly updated file, so ambiguous writer
errors remain unknown for operator reconciliation.
[Upstream Filesystem changelog](https://github.com/modelcontextprotocol/servers/blob/main/src/filesystem/CHANGELOG.md)

## Acceptance decision

On 2026-12-18, the project owner accepted the public-release gateway evidence
as sufficient for the private MVP. The GitHub provider release gate is closed.
The [acceptance report](../../acceptance.md) records the decision. Review
repository-scoped read-only credentials and permitted repositories during
each production deployment.
