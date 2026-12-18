# Orcheo

Orcheo compiles a single Python recipe into a reviewed, versioned plan and
executes its selected MCP tools using LangGraph. The first recipe exports
GitHub release notes to a confined filesystem directory.

The [product requirements](project/requirements.md),
[technical design](project/design.md), and [delivery plan](project/plan.md)
define the private MVP. The compiler supports the v1 sequential graph dialect.

## Offline authoring

Install Python 3.12 and [uv](https://docs.astral.sh/uv/), then run these commands
from the repository.

```sh
uv sync --locked
uv run orcheo nodes search release --json
uv run orcheo nodes show github.get_latest_release --json
uv run orcheo nodes show filesystem.write_file --json
uv run orcheo schema project/examples/release.py --json
uv run orcheo validate project/examples/release.py --json
uv run orcheo preview project/examples/release.py --json
uv run orcheo test project/examples/release.py --fixture project/examples/fixtures --json
```

All commands return one versioned JSON object. The recipe is parsed as an AST
and cannot issue host Python calls. A fixture supplies all tool responses and
the exact expected tool targets and arguments. Fixture execution uses the same
native LangGraph adapter as live execution.

Use `orcheo <command> --help` for options. Exit codes are 0 for success, 1
for an operational failure, 2 for invalid input or a failed fixture assertion,
3 for an access or version conflict, 4 for a failed or cancelled waited run,
5 for an unknown waited run outcome and 6 for a wait timeout.

## Private deployment

See the [operator guide](deploy/README.md) for installing the API and worker
on Linux, curating MCP server artifacts and connections, publishing a recipe,
approving a write, and recovering interrupted execution. The API listens on
loopback and accepts an operator-issued bearer token. Offline authoring needs
neither the API nor a database.

## Acceptance checks

**Private MVP release acceptance is complete.** See the [acceptance report](project/acceptance.md) for the verified results and release decision.

```sh
uv run --locked python project/checks/langgraph_semantics.py
uv run --locked pytest
# Use a dedicated test database, never a deployment database.
ORCHEO_TEST_DSN=postgresql://orcheo@localhost/orcheo_test uv run --locked pytest
```

The acceptance suite covers the original example fixtures, compiler diagnostics,
state and route isolation, revision and lock behavior, concurrency, access,
history fencing and controlled stdio MCP server failure modes. The PostgreSQL
tests create distinct synthetic workspaces, with disposable export directories.
They require a test database and are skipped if `ORCHEO_TEST_DSN` is absent.

The final Linux acceptance installation verified both upstream MCP binaries,
a public-release workflow through a scoped synthetic gateway, actual
systemd/cgroup recovery, physical PostgreSQL restoration, and both independent
agent exercises. The project owner accepted the public-release gateway as
sufficient GitHub integration evidence for the MVP on 2026-12-18. Follow the
[operator guide](deploy/README.md) to review credentials and repository
permissions for each production installation.
