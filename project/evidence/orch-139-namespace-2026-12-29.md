# ORCH-139 PostgreSQL namespace review

The installer and doctor now reject local and unresolved PostgreSQL endpoints.
A local TCP connection or Unix socket may lead to a proxy or container whose
`data_directory` belongs to another filesystem namespace. The host path is
never used as evidence of the server's device. Remote endpoints, including
Supabase, retain the separate-host path. Operators must verify the state and
database failure domains independently.

Verification on macOS with Python 3.12 and synthetic resources

- `uv sync --locked --python 3.12` passed.
- `uv run --locked python project/checks/langgraph_semantics.py` passed 9 tests.
- `uv run --script project/checks/micropython_nodes.py` passed 5 tests.
- `uv run --locked pytest -q tests/test_deploy.py tests/test_doctor.py` passed
  37 tests with 3 skipped. Regression cases cover a misleading host path,
  local interfaces, aliases, Unix sockets, mapped loopback and remote endpoints.
- `ruff check --select F,E9 src tests` and `git diff --check` passed.
- `uv run --locked pytest -q` passed 981 tests with 348 skipped in the final
  synthetic run.
- The opt-in PostgreSQL 17 physical restore drill could not initialize its
  disposable cluster because macOS rejected shared-memory allocation
  (`No space left on device`). No live database or deployment was accessed.

The full synthetic suite ran without database or Redis endpoints and with
physical restore disabled. Chromium, database, Redis and restore coverage
remain dependent on the acceptance and restore CI jobs. Ubuntu systemd
installation and a real independent mount layout still require a disposable
Ubuntu 24.04 host.
