# Working on Orcheo

Notes for coding agents and contributors. Read [README.md](README.md) first
for what Orcheo is and how its commands behave.

## Where things are decided

The project documents are the source of truth, and code follows them.

- [project/requirements.md](project/requirements.md): what the MVP must do (R01–R21).
- [project/design.md](project/design.md): how it works, including diagnostic codes, API routes and data records.
- [project/plan.md](project/plan.md): milestones, with checkboxes for finished work and each milestone's exit check.
- [project/acceptance.md](project/acceptance.md): verification results and how to reproduce them, with evidence under [project/evidence](project/evidence/).
- [deploy/README.md](deploy/README.md): the operator guide.

When a change alters behavior, update the design, and the operator guide
if operators see it, in the same change. Mark plan items done only when
their checks pass. Write deferrals into the plan with a date.

## Setup and checks

Use Python 3.12 and [uv](https://docs.astral.sh/uv/) with the lock file.

```sh
uv sync --locked
uv run --locked python project/checks/langgraph_semantics.py
uv run --locked pytest -q
```

Tests that start Chromium are skipped until
`uv run --locked orcheo browser install` has run.

Without a database, the database tests are skipped. To run them, point
`ORCHEO_TEST_DSN` at a disposable PostgreSQL 17 database. Each test
creates its own workspace there and leaves it behind.

```sh
ORCHEO_TEST_DSN=postgresql://orcheo@localhost/orcheo_test uv run --locked pytest -q
```

The physical restore drills in `tests/test_physical_restore.py` start their
own clusters and run only with `ORCHEO_PHYSICAL_RESTORE=1` and PostgreSQL
17's binaries on PATH or in `ORCHEO_PG_BINDIR`.
[CI](.github/workflows/acceptance.yml) runs the semantics check, the full
suite with a database, and the drills.

CI has no linter. A quick check for undefined names and syntax errors is
`ruff check --select F,E9 src tests`.

## Code map

| Area | Files |
| --- | --- |
| Recipe dialect and compiler | `src/orcheo/compiler.py`, `catalog.py`, `manifests/` |
| CLI | `src/orcheo/cli.py` (`orcheo` entry point) |
| Service, storage and history | `src/orcheo/service.py`, `storage.py`, `core.py` |
| Worker and tool calls | `src/orcheo/worker.py`, `runtime.py`, `mcp.py` (stdio), `remote.py` (Streamable HTTP) |
| Bundled browser server | `src/orcheo/browser.py` (the server), `bundled.py` (connection, launch, install), `manifests/browser.json` |
| Remote connections and sign-in | `src/orcheo/remotes.py` |
| Triggers and events | `src/orcheo/triggers.py`, `events.py` |
| HTTP API and production server | `src/orcheo/api.py` (routes), `web.py` (Starlette/Uvicorn, console, public routes), `auth.py` |
| MCP server for agents | `src/orcheo/mcp_server.py` (tools, stdio), `mcp_http.py` (`/mcp`) |
| Host checks | `src/orcheo/doctor.py` |
| Web console | `src/orcheo/console/` (plain ES modules, no build step) |
| Test doubles | `tests/fake_mcp.py` (stdio server), `tests/remote_server.py` (remote server and OAuth provider) |

## Rules that are easy to break

- Never do network I/O inside `storage.transaction(...)`. Every
  transaction takes the workspace lock. List remote tools, refresh tokens
  and call servers outside it.
- API replies use the envelope `{ok, version, data, diagnostics}`. Report
  failures as `Diagnostic` codes. A new code needs:
  - an entry in the design;
  - a message in `src/orcheo/console/messages.js` if the console can show it;
  - a hint in `HINTS` in `mcp_server.py` if an agent can act on it.
- Never let tokens, sign-ins, webhook secrets or payloads reach responses,
  logs, events, audit records or run records. Tests scan for them; extend
  those scans when you add a secret.
- Publication, upgrades and compatibility checks never contact a remote
  server; stored fixtures stand in for its writes. Any error after a write
  is sent leaves the outcome `unknown`.
- The API serves console files it reads at startup, so restart it after
  editing the console. Browser tabs share credentials and coordinate renewal
  with Web Locks. Run inputs remain tab-local.

## Local runs

`orcheo serve` and `orcheo worker` read the workspace environment
described in [deploy/workspace.env.example](deploy/workspace.env.example).
On macOS the worker and the API's runtime check need `--synthetic`, which
skips cgroups and local-server confinement and leaves remote calls
unchanged. Start the worker after `orcheo runtime check`, which needs the
worker's slot. [project/checks/m5_exit](project/checks/m5_exit/) brings up
a complete local workspace behind a TLS proxy and is a working example.
