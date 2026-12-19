# Private MVP operator guide

## Installation

Use a dedicated Linux host running systemd with cgroup v2, PostgreSQL 17 or
later, Python 3.12, uv, bubblewrap, and unprivileged user namespaces. Install
a dedicated service account named `orcheo`. Place a clean copy of this project
in `/opt/orcheo` and install the pinned Python dependencies with
`uv sync --locked --no-dev`. Give the service account read access to the
installation and MCP artifacts. Use separate writable directories for
production exports and disposable contract-test exports.

Create a standalone PostgreSQL database and login for Orcheo. PostgreSQL must
have durable commits enabled. An example configuration is provided in
[workspace.env.example](workspace.env.example). Store its populated copy in
`/etc/orcheo/default.env` with restricted permissions and an independently
backed up encryption key. Create the key once with
`python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`
and generate a high-entropy operator token. Credentials belong in the service's
environment or credential store. Rotate a provider token at its credential
handle and restart the API and worker after pausing and confirming shutdown.

Mount the external execution state volume independently of the database and
system disk. Preserve it across restarts and exclude it from database backups
and host snapshots. The service account needs exclusive write access to this
volume, including the stable lock files. A lost volume requires the audited
loss procedure below.

Place a copy of the profile template at the configured profile path before
initialization. Complete the reviewed values during server curation.
Under the service account, with the environment file loaded, initialize a new
workspace once.

```sh
orcheo init --actor operator --json
```

Install [orcheo-api@.service](orcheo-api@.service) and
[orcheo-worker@.service](orcheo-worker@.service) in the systemd unit directory.
Reload systemd and start the API for the workspace.

```sh
systemctl daemon-reload
systemctl enable --now orcheo-api@default
```

The production worker requires a systemd cgroup. The dedicated external
execution slot and PostgreSQL advisory lock guard worker ownership. The
unit's mixed kill mode terminates the worker first, gives remaining processes
a bounded grace period, and then kills the surviving cgroup processes.
The replacement checks the durable previous execution-group identity. If
cleanup cannot be confirmed it refuses execution. Inspect the cgroup with
`systemctl status` and confirm all tool processes are gone before recovery.
A move to another host requires disabling the old supervisor and independently
confirming its entire execution group has terminated.

Use an SSH tunnel or an authenticated TLS reverse proxy for remote CLI access.
The API itself binds only to loopback. A client sets `ORCHEO_URL` and
`ORCHEO_TOKEN`. To create separate read/publish and execute identities, keep
their generated credentials in appropriately restricted environment variables
and apply grants through the operator credential.

```sh
orcheo grants apply editor --permission read --permission publish --token-env EDITOR_TOKEN
orcheo grants apply runner --permission read --permission execute --token-env RUNNER_TOKEN
```

Revocation uses the same command with the desired remaining permissions.
Connection restrictions, cancellation, revocation and execution pause share the
dispatch lock.

## Curate server builds

The bundled packages define normalized contracts for the two selected tools.
The curated upstream builds are
[GitHub MCP Server v2.4.1](https://github.com/github/github-mcp-server/releases/tag/v2.4.1)
and [Filesystem MCP Server 2.5.0](https://www.npmjs.com/package/@modelcontextprotocol/server-filesystem/v/2.5.0).
The [Linux curation evidence](../project/evidence/upstream/builds.json) records the verified arm64 artifact digests, protocol profiles and schema fingerprints. Verify the actual installation's artifacts before use.
Use the official release artifacts, retain their upstream checksums and verify
the actual installed Linux files. Install the Filesystem dependencies with the committed [npm lock](filesystem-server/package-lock.json), using Node.js 24.12.0 or the verified compatible 24.13.0 patch. Copy the package files into the server artifact directory, then run `npm ci --ignore-scripts --no-audit --no-fund`. Include Node, all dependencies
and the server in its artifact list. Avoid commands that install packages or
start containers through a daemon when the worker runs.

The [private MVP release gate](../project/acceptance.md) is closed. The
project owner accepted the verification of these upstream binaries with
authentic public release data through a route-scoped synthetic-credential
gateway and a disposable export volume. For each production installation,
review the actual read-only GitHub credential and permitted repositories,
then verify the configured connections and compatibility evidence.

Copy and adapt [profiles.example.toml](profiles.example.toml). The current
adapter negotiates the 2025-11-25 MCP legacy stdio profile and handles direct
tool-list change notifications. It re-lists tools before each call when the
server does not advertise notifications. Repeated pagination is retried once;
inconsistent or changed contracts block dispatch. The client never advertises
roots or interactive request capabilities.

The worker launches tools as children using bubblewrap with a new PID namespace,
a minimal environment, and reviewed read-only filesystem mounts. The Filesystem
process has no network and receives only the dedicated export volume as a
writable host mount. The GitHub process uses a read-only, repository-restricted
credential. Review its network and CA configuration. The profile's test export
directory must be disjoint from the production export directory.

With execution paused and test credentials configured, inspect each candidate.

```sh
orcheo servers discover github --json
orcheo servers discover filesystem --json
```

Record the exact build digest, tool schemas, fingerprints and protocol
capabilities. Inspect the GitHub tool's text or structured result and compare
its normalized tag/body to a frozen test release. Capture sanitized raw
success and failure replies separately from recipe fixtures. Configure both success and failure
contract test expectations in the profile. For Filesystem, check that test
writes produce the expected bytes in the disposable directory. Verify denied
paths and client roots behavior from the selected build inside the sandbox.
The writer's errors are treated conservatively as unknown outcomes after
dispatch, including tool-reported failures. Interrupted in-place overwrites
may damage the destination file.

A different normalized schema, decoder or upstream schema fingerprint requires
a new immutable package version. Operators can register a reviewed manifest
with `orcheo packages apply manifest.json --recommend`. A custom manifest
includes an `upstreamFingerprint` for each tool. The first published use of
the bundled version freezes its reviewed upstream fingerprint in the catalog.
Connection IDs remain stable across credential rotation and build patches.

Use `orcheo connections new-id` separately for each new connection. Fill
[connections.example.toml](connections.example.toml) with those IDs, the
independently reviewed fingerprints, artifact digests and restrictions. Keep
the IDs for subsequent edits. Apply the configuration.

```sh
orcheo connections apply connections.toml --dry-run --json
orcheo connections apply connections.toml --json
orcheo connections list --json
orcheo workspace pause --json
orcheo runtime check --json
orcheo workspace resume --json
systemctl enable --now orcheo-worker@default
```

Review any blocked revisions and provide `--accept-impact <impact-digest>`
when an applied connection change blocks existing revisions. To change only
policies in a recipe, resolve its candidate with `--refresh-policies`. An agent can export reviewed public package metadata
with `orcheo packages snapshot --out catalog.json` and set `ORCHEO_CATALOG`
to that snapshot for local search and compilation.

## Review and publish the release recipe

Copy the [example recipe](../project/examples/release.py) and its
[fixtures](../project/examples/fixtures) into a working directory. Retain the
example fixture inputs as synthetic data.

```sh
orcheo recipes resolve release.py --base new --lock-out release.candidate.lock.json --json
orcheo preview release.py --lock release.candidate.lock.json --json
```

Copy the reviewed source and docs connection IDs from your connection review
into the corresponding `expectTarget.connectionId` fields of the fixtures.
Each fixture must reflect independently reviewed targets. Keep the four
missing/null/blank body fixtures to prove the write never starts in those cases.

```sh
orcheo test release.py --lock release.candidate.lock.json --fixture fixtures --json
orcheo publish release.py --base new --lock release.candidate.lock.json \
  --accept-pin-changes "$reviewed_plan_digest" --fixture fixtures --json
```

Set `reviewed_plan_digest` to the candidate digest after review. Publication
stores the source, lock, passing fixture contents and immutable revision ID.
Retrieve that exact revision and prepare an input JSON file containing the
approved owner and repository.

```sh
orcheo recipes history release-notes --json
orcheo recipes get "release-notes@$revision" --out review.py --json
orcheo test review.py --fixture review.fixtures --json
orcheo preview review.py --input input.json --json
orcheo runs new-key --json
orcheo run "release-notes@$revision" --input input.json --allow-write save \
  --approval "$approval" --key "$request_key" --wait --json
orcheo runs get "$run_id" --json
```

Use the published revision ID, serialized approval object from its exact
preview, full request key and returned run ID. Save the original complete
request key before sending a request. Retries reuse it with the original
payload across clients. A deliberate new submission uses a newly generated
key. The approved write set and revision-specific approval are checked in
addition to the actor's access.

Compare the exported bytes and reported tag with the known release. Treat the
export as untrusted Markdown. In particular, avoid running embedded script
content in an MDX or other executable documentation build.

To edit the destination, update only the `path` argument and the corresponding
successful fixture expectation, rerun preview and fixtures, then publish
with `--base "$revision" --lock review.lock.json`. Argument-only changes
preserve the existing pins. Approve the new revision separately. Older
revisions retain their original source, route, targets and destination.

## Web console

The API serves an operations console at `/ui/` on its loopback port. From
another machine, forward the port over SSH and open
<http://127.0.0.1:8745/ui/> locally.

```sh
ssh -N -L 8745:127.0.0.1:8745 orcheo-host
```

The console also works behind the authenticated TLS reverse proxy described
above, including under a path prefix, because it addresses the API with
relative URLs. Email sign-in and agent OAuth need the API at the root of its
origin, so serve it there to use them. Its pages are served with a content security policy that allows
only the console's own scripts and styles and forbids framing.

Sign in with a code emailed to the address on your grant, or with a token
issued through a grant. The console keeps the token in the browser tab's
session storage until you sign out or close the tab, and sends it only to the
API. It shows only the controls the token's permissions
allow, and the API enforces the same permissions. Give people who only
inspect recipes and runs a read-only grant.

```sh
orcheo grants apply viewer --permission read --token-env VIEWER_TOKEN
```

Pausing and resuming execution from the console needs nothing on the host. The
worker keeps running while execution is paused and picks up queued runs once it
resumes. The console's compatibility check is `orcheo runtime check` and has the
same requirements: execution paused and the worker service stopped, because the
check takes the host's execution slot. Stop it with
`systemctl stop orcheo-worker@<workspace>` and start it again after resuming.
Publishing, connection and grant changes, server approval and loss
acknowledgment stay in the CLI.

## Sign-in by email

People can sign in to the console, and approve agents, with a one-time code
sent to the email address on their grant. Add an address to a grant, with or
without a token:

```sh
orcheo grants apply ada --permission read --permission execute --email ada@example.com
```

Set the `ORCHEO_SMTP_*` variables and `ORCHEO_PUBLIC_URL` in the workspace's
environment file (see `workspace.env.example`) and restart the API. Without
`ORCHEO_SMTP_HOST`, the console offers only token sign-in. For local
development only, `ORCHEO_AUTH_LOG_CODES=1` writes codes to the API's
standard error instead of sending them.

A code has six digits, expires after 15 minutes, works once and allows five
tries. The API answers a request for a code the same way whether or not the
address has a grant, and it limits requests per address and per client
address. Behind a reverse proxy, set `ORCHEO_TRUST_PROXY=1` so that the limits
use the `X-Forwarded-For` address the proxy adds. Never set it when clients can
reach the API without the proxy.

Signing in starts a session: an access token valid for 15 minutes, renewed by
the console with a refresh token that changes on every use. A session ends
after 12 hours, when you sign out, when the grant's email or token changes, or
when history is recovered from a backup. It always acts with the grant's
current permissions. The database stores only digests of codes and tokens.

## AI agents

Agents connect to the MCP server at the API's `/mcp` endpoint with OAuth, or
run `orcheo mcp` with a token, as the [README](../README.md#mcp-server)
describes.

With OAuth, the API is also the authorization server. A client discovers it
from the `401` answer at `/mcp`, registers itself, and sends a person to the
console to sign in and approve it with some or all of their permissions. The
person, or an administrator, disconnects it on the Workspace page or with
`orcheo agents disconnect <id>` (`orcheo agents list` shows the IDs). Agent
access tokens last 15 minutes and work only at `/mcp`. Refresh tokens last 30
days and change on every use; replaying an old one ends the agent's access.
Set `ORCHEO_PUBLIC_URL` to the address agents and browsers use. Plain HTTP is
accepted only for loopback, so remote agents need the TLS reverse proxy.
Approve only clients you are connecting yourself, since a client names itself.

`orcheo mcp` reaches the API at `ORCHEO_URL`, like the CLI, so run it on the
host or through the same SSH tunnel or proxy. Give each agent its own grant
with only the permissions its job needs.
An authoring agent needs read and publish. An agent that also runs recipes
needs execute, and each of its runs that writes still needs the approval for
that exact revision. Grant administer only to an agent you trust to pause
execution and run compatibility checks.

```sh
orcheo grants apply agent --permission read --permission publish --token-env AGENT_TOKEN
```

Set the token in the agent's environment, not in a committed configuration
file. The API checks the grant on every call, so revocation takes effect on
the agent's next call. The stdio server works out its tool list from the
grant once, at startup, so restart the agent's MCP server after changing the
grant to update the list. The HTTP endpoint lists tools from the caller's
current permissions on each request.

## Runtime and server updates

Pause execution, stop the worker and confirm its entire cgroup is gone.
Install the candidate runtime and run `orcheo migrate` before restarting the API with it while paused.
Run `orcheo runtime check` using the active profiles. It runs the raw MCP
contract cases and stored revision fixtures, including affected disabled
connections. A failing combination blocks execution without changing the
revision's pins. To approve a compatible patched server build, install its
reviewed artifacts and profile, calculate its exact build digest and run
`orcheo servers approve <profile> --build <digest>` while paused. The command
records contract and fixture evidence for the candidate combination and reports
blocked revisions. Retain identical contract fingerprints for compatible patches.
Resume and start the worker when the reviewed combination is ready.

Run payloads are encrypted using `ORCHEO_PAYLOAD_KEY`. Finalized inputs and
outputs expire after the configured retention period when the worker performs
cleanup; run IDs, request hashes and safe outcomes remain available. Provider
errors, stderr and intermediate tool values are excluded from routine run
inspection.

## Interrupted runs, backups and restoration

Use PostgreSQL base backups and continuous WAL archiving, with a retention
period that allows replay to the independent history head. Test the restore
procedure on an isolated copy of the database. Keep the external execution
state volume on a separate failure domain and out of database backups and
host snapshots.

Pause execution before restoration. Stop and reap the worker's entire
execution group. Stop the API and quiesce all other mutating database
sessions. Restore the base backup and replay the retained WAL. Restart the
API in the paused workspace and inspect the recovery status. A history head
includes a random epoch and unique transaction ID as well as a counter.
Matching a counter alone cannot verify a restore.

An external pending reservation is finalized only when a fresh database
snapshot contains its exact epoch, transaction number and ID. A pending
reservation with a preceding or divergent database head remains paused.
Recover that precise head from backups and WAL. If the external volume
vanishes, the API treats the available database as unverified. Run inspection
by an administrator is marked as a restored snapshot; execution stays blocked.

If the complete history is irretrievable, after confirming worker cleanup and
quiescing other mutating sessions, record an explicit audit acknowledgment.

```sh
orcheo workspace acknowledge-loss --reason "Describe the lost history and reconciliation" --json
```

The acknowledgment establishes a fresh epoch and marks any queued, running
or unresolved restored run unknown. Review current connection policies and
access grants and reconcile possible external writes before resuming.
Keep the previous key even after a new epoch is available. If its run survived,
an identical retry returns the prior run; if its run was lost, retry is rejected.

```sh
orcheo workspace resume --json
systemctl start orcheo-worker@default
```

An interrupted dispatch reservation represents a potentially dispatched write.
Inspect the destination and reconcile it manually before deliberately submitting
another run with a new key. Prior successful writes are preserved in run
inspection. An unknown write is never automatically replayed.
