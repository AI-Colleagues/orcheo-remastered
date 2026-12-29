# ORCH-139 deployment recovery and trust boundary

The review identified an unsafe unit source, an unrecoverable first install,
systemd instance overrides and volatile state mounts. The helper now uses a
root controlled unit policy and a separate, isolated root owned helper snapshot.
It checks the effective unit fragment and drop-ins before changing services.
The installer checks the database before publishing configuration and records
an install journal before creating state. An uncertain initialization is
inspected without modifying either history store.

On macOS, with Python 3.12 and the locked dependencies:

- `uv sync --locked --python 3.12` succeeded.
- `uv run --locked python project/checks/langgraph_semantics.py`: 9 passed.
- `uv run --script project/checks/micropython_nodes.py`: 5 passed.
- `uv run --locked pytest -q tests/test_deploy.py tests/test_doctor.py`:
  50 passed, 3 skipped after the final helper guard regression was added.
- `uv run --locked pytest -q`: 993 passed, 348 skipped. Database, Redis,
  Chromium and physical restore cases require their respective prerequisites.
- The full suite with fresh, disposable PostgreSQL 17 and Redis instances
  passed 1,266 tests, with 75 skipped. This run preceded the final helper
  guard regression; the focused suite above covers that change. Chromium
  and opt-in physical restore tests were not enabled in the full run.
- `ORCHEO_PHYSICAL_RESTORE=1 uv run --locked pytest -q
  tests/test_physical_restore.py --maxfail=1`: 12 passed using disposable
  PostgreSQL 17 clusters.
- `ruff check --select F,E9 src tests` and `git diff --check` passed.

The focused tests simulate a failed database preflight, interrupted init,
unknown outcome and matching history on retry. They also cover a fetched unit
containing unapproved commands, effective instance overrides, drop-ins and
reloads, an unchanged helper snapshot, and volatile mount types.

Ubuntu systemd installation, actual mount isolation and a hosted Supabase
connection were not exercised. Verify them on a disposable Ubuntu 24.04 host
before deployment. The physical restore drill uses its own clusters; it does
not verify the deployment helper on systemd.

## Follow-up validation

The helper now defers destination links until the copy walk completes and
uses the system systemctl with a restricted environment. Regression tests
cover a changing build tree and the status environment. The diagnostic
inventory also recognizes `SSH_AUTH_SOCK` as an environment variable.

The full synthetic suite passed 996 tests, with 348 skipped. The LangGraph
check passed 9 tests, Ruff passed, and `git diff --check` passed. The previous
CI acceptance run failed on the inventory entry; the next run must confirm
the correction. Database and restore coverage remains as recorded above.
