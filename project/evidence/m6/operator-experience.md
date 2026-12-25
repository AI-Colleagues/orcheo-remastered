# Operator experience on the production host (ORCH-107)

Notes taken while installing on 2026-12-25. Both services run and `orcheo
doctor` passes with one warning (`STATE_VOLUME_NOT_INDEPENDENT`), and the public
address reaches the API.

## Deployment

| | |
| --- | --- |
| Revision | `719db05` (`main`), upgraded twice: with the fix for finding 8 (`6747eb5`), then with email-only console sign-in (`e1934d1`), then with a hand-registered GitHub client (`src/orcheo/remotes.py` SHA-256 starting `d4e7390d99350b6f`); recorded in `/opt/orcheo/REVISION` |
| Host | Ubuntu 24.04.4, x86_64, 2 CPUs, 3.7 GiB, one 80 GB disk, shared with other services |
| Ingress | `app.orcheo.cloud` to port 5230 through the host's Cloudflare tunnel |
| Database | Supabase (hosted PostgreSQL), through its session pooler |
| MCP servers | Remote only for now, so no profile file |
| Services | `orcheo-api@default` and `orcheo-worker@default`, enabled and active; history verified after two restarts |
| Added by hand | uv 0.11.26 in `/usr/local/bin`; `/usr/local/sbin/orcheo-set-db-password` and `orcheo-set-smtp-password`, hidden prompts for the database and mail passwords; `orcheo-set-github-client`, one for the GitHub App's client secret |

## Findings

"Blocker" means an operator following the guide gets stuck or ends up with an
unsafe or broken install.

| # | Finding | Impact | Suggested change | Class |
| --- | --- | --- | --- | --- |
| 1 | The guide assumes PostgreSQL runs on the same host. It says nothing about hosted databases, connection poolers, TLS or where the password goes. | Supabase offers a transaction pooler (port 6543) that cannot hold the worker's session lock or deliver `LISTEN` notifications. | State that a session-level connection is required, and show `sslmode` and `PGPASSWORD`. | Blocker |
| 2 | The state volume must be independent of the system disk, but a cloud VM usually has one disk and the guide does not say to attach another. | `doctor` only warns, so it is easy to run without the independence the restore procedure relies on. | Make a second disk an explicit prerequisite, with format and mount steps. | Blocker |
| 3 | The key command uses `python`, which Ubuntu 24.04 does not provide. | "command not found". | Use `/opt/orcheo/.venv/bin/python`. | Nice to have |
| 4 | uv is listed as a prerequisite with no install step. | The operator has to choose a method. | Give a pinned, checksummed install. | Nice to have |
| 5 | `uv sync` run as root may pick a Python under `/root`, which the service account cannot read. Not reproduced here: the interpreter was given explicitly. | The services would not start. | Put `--python /usr/bin/python3` in the guide's command. | To confirm |
| 6 | "Place a clean copy of this project in `/opt/orcheo`" gives no method and no record of the revision. | The deployed build cannot be identified later: `orcheo --version` says only `0.1.0`. | Give a `git archive` command that records the commit. | Nice to have |
| 7 | Secrets and settings are edited by hand in the environment file: two Fernet keys, a token, the port, the public URL and proxy trust. | Slow and easy to get wrong. | A command that writes a first environment file. | Nice to have |
| 8 | The session pooler drops the options Orcheo connects with. `statement_timeout` was 2 minutes and `lock_timeout` 0, not 15 seconds. `synchronous_commit` was on only by default. | A stuck query is bounded loosely, and a database default could weaken commits without Orcheo noticing. | Set them with a statement after connecting. | **Fixed** and deployed; a live connection now has 15 s, 15 s and on |
| 9 | Supabase grants `anon` and `authenticated` full access to new tables in `public`, which its web API serves. | Anyone with the project's public key could have read Orcheo's tables or added an operator grant. | Create tables in a schema of Orcheo's own, or revoke those grants itself, and have `doctor` check. | Blocker |
| 10 | Every command by hand needs `sudo -u orcheo sh -c 'set -a; . /etc/orcheo/default.env; ...'`. | Long and easy to mistype. | Ship a wrapper script. | Nice to have |
| 11 | There is no health endpoint, and the logs show only systemd's "Started" lines. | An operator cannot tell from logs that the API is listening, or monitor it simply. | Log the listening address and add a health route. | Nice to have |
| 12 | With email sign-in on, the console still offered API tokens, and any address on a grant could sign in. | A long-lived token with every permission was an ordinary way into a public console. | Offer only email, and allow a list of domains. | **Fixed** and deployed; the API still accepts tokens for the CLI and agents |
| 13 | Orcheo accepts any non-empty `ORCHEO_TOKEN`, and grants never expire. The guide only advises a strong token. | A weak token on a public address can be guessed, and a leaked one works until replaced. | Refuse short tokens and let grants expire. | To decide |
| 14 | Orcheo serves console files with `Cache-Control: no-cache`, but Cloudflare sends scripts on with a 4-hour browser cache. The HTML page keeps `no-cache`. | After an upgrade a browser can run old scripts, or old and new together, for up to 4 hours. Seen after the sign-in change. | Tell operators to bypass the CDN's cache for Orcheo, or mark the files so a CDN leaves them alone. | Blocker; **worked around here** with a Cloudflare cache rule that bypasses the cache for `app.orcheo.cloud`, after which scripts keep `no-cache`. A browser that loaded them earlier keeps them for up to 4 hours. |
| 15 | GitHub's MCP server offers no client registration, so Orcheo could not sign in to it with OAuth. | GitHub needed a long-lived access token. | Accept a GitHub App registered by the operator. | **Fixed** and deployed |
| 16 | A connection keeps its way of signing in and its package name, and cannot be removed. | Switching GitHub to OAuth meant a second connection (`github`), leaving the unused token one (`source`), since disabled but still listed. | Let an unused connection be removed, or switch how it signs in. Removal added on 25 December 2026, with a warning first when revisions use it; how it signs in still can't be switched. | Nice to have |

## Database lock-down applied here (finding 9)

Before `orcheo init`, the schema was created in one transaction that also
enabled row level security on all 24 tables and revoked every privilege on
them and their sequences from `PUBLIC`, `anon`, `authenticated` and
`service_role`. The transaction verified that none of those roles kept a
privilege. **An upgrade that adds tables must repeat this**: Supabase's
`ensure_rls` hook on this project turns row level security on, but the default
grants still apply.

## Not a product finding

At first the public address did not work: the host's Cloudflare tunnel had no
route for it (502), then the DNS record did not point at the tunnel (530, error
1016). Both were fixed in Cloudflare. The guide describes only Caddy; through
the tunnel, `ORCHEO_TRUST_PROXY=1` still counts each client's own address.

## Upgrade

The fix for finding 8 was installed by following
[Runtime and server updates](../../../deploy/README.md#runtime-and-server-updates):
pause, stop the worker, update and sync, migrate, restart the API, runtime
check, `doctor`, resume. Every step worked as written. No recipe was published,
so the runtime check had no stored revision to check.

The email sign-in change was installed the same way. Mail goes through the
organization's server on port 587 with STARTTLS; the mail password was checked
against it when it was saved. `ORCHEO_EMAIL_DOMAINS` lists the organization's
domain, and the `operator` grant has an email address. The owner then signed in
with an emailed code.
