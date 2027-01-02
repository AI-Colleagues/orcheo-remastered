# Orcheo

Orcheo compiles a single Python workflow into a reviewed, versioned plan and
executes its selected MCP tools using LangGraph. The first workflow exports
GitHub release notes to a confined filesystem directory.

The [product requirements](project/requirements.md),
[technical design](project/design.md), and [delivery plan](project/plan.md)
define the private MVP. The compiler supports acyclic graphs with forks,
list-source joins, restricted conditional edges and indexed iteration. Custom
nodes run in an isolated MicroPython sandbox.

## Offline authoring

Install Python 3.12 and [uv](https://docs.astral.sh/uv/), then run these commands
from the repository.

```sh
uv sync --locked
export ORCHEO_CATALOG="$PWD/project/examples/github-catalog.json"
uv run orcheo nodes search release --json
uv run orcheo nodes show github_oauth.get_latest_release --json
uv run orcheo nodes show filesystem.write_file --json
uv run orcheo schema project/examples/release.py --json
uv run orcheo validate project/examples/release.py --json
uv run orcheo preview project/examples/release.py --json
uv run orcheo test project/examples/release.py --fixture project/examples/fixtures --json
```

The included catalog is synthetic and supports offline examples. For a real
workspace, connect GitHub as described in the [operator guide](deploy/README.md#remote-mcp-servers)
and export its catalog with `orcheo packages snapshot --out catalog.json`. Set
`ORCHEO_CATALOG` to that file for offline checks. Unset it to use the bundled
catalog again.

All commands return one versioned JSON object. The workflow is parsed as an AST
and cannot issue host Python calls. A fixture supplies all tool responses and
the exact expected tool targets and arguments. Fixture execution uses the same
native LangGraph adapter as live execution.

Use `orcheo <command> --help` for options. Exit codes are 0 for success, 1
for an operational failure, 2 for invalid input or a failed fixture assertion
and 3 for an access or version conflict.

## Local development

Run `uv run --locked scripts/dev.py` to configure a development workspace
interactively on first use, watch the package, restart services and refresh
open console tabs. See the
[development launcher guide](deploy/README.md#local-development-launcher)
for setup and process options. The launcher reads a private `.env` in the
repository root when present and enables shared workspaces by default.

## Who uses what

People publish workflows, run them and manage triggers and users in the web
console; AI agents do their work through the MCP tools. The `orcheo` command
sets up and administers a service, serves MCP over stdio, and checks workflows
offline as above. It has no commands to publish, run or manage triggers.

## Private deployment

For a single workspace on Ubuntu 24.04, the
[quick deployment commands](deploy/README.md#quick-deployment) install and
upgrade Orcheo with local PostgreSQL or Supabase. The installer defaults to
`/var/lib/orcheo-state/workspace` on the system disk.
Clone the repository as the deployment user and run the checkout's installer
with sudo as described in the operator guide. The installer executes the
checkout's Python code with root privileges, so review it before running it.
After installation, use `sudo orcheo-deploy status`, `doctor` or `upgrade`.
Existing hosts retain their configured state directory and keys. Protect state
and database backups against a shared disk or host failure.

See the [operator guide](deploy/README.md) for installing the API and worker
on Linux, curating MCP server artifacts and connections, publishing a workflow,
approving a write, and recovering interrupted execution. The API listens on
loopback and accepts a bearer token tied to a grant. Offline authoring needs
neither the API nor a database. On the service host, `orcheo doctor --json`
checks the prerequisites before starting or after upgrading the services.

Every workspace includes a `browser` server for reading public web pages. Run
`uv run orcheo browser install` once to download the Chromium it drives.
Both browser tools require revision-specific write approval because requests
can carry run data to public hosts.

Every workspace also includes `filesystem` and `inference` under **Local servers**.
Filesystem writes approved text files to a private workspace export
directory. Inference provides classification and structured extraction through
OpenAI. An administrator must [bind a workspace secret](deploy/inference.md)
before inference calls can run. Both servers require revision-specific write
approval.

## Web console

The API serves an operations console at <http://127.0.0.1:5230/ui/>. Sign in
with a 6-digit code emailed to the address on your grant, or with an access
token. An administrator manages users, service accounts and API keys on the Workspace page.
The first administrator's address is added on the host:

```sh
uv run orcheo grants apply ada --permission read --permission publish --permission execute --permission administer --email ada@example.com
```

Email sign-in needs a mail server (see the
[operator guide](deploy/README.md#sign-in-by-email)). The console shows workflows and their revisions
(plan, source, changes, fixtures and pins), runs and their step outcomes, the
tool catalog, connections and workspace status. Depending on your grant it
also publishes and deletes workflows, reviews and submits runs, authorizes their write
steps, cancels runs, manages schedules and webhooks, pauses and resumes
execution and runs the compatibility check. The Workspace page lists and
disconnects agents connected with OAuth, and lets administrators add and
change users and read the audit log. The [operator guide](deploy/README.md#web-console)
covers remote access and token handling.

## MCP server

The MCP server gives AI agents Orcheo's authoring and operating steps as MCP
tools, so an agent can work without the CLI. Agents connect in one of two
ways.

**Over HTTP with OAuth.** The API serves MCP at `/mcp`, for example
<http://127.0.0.1:5230/mcp>. Add that URL to an MCP client that supports
OAuth, such as Claude Code:

```sh
claude mcp add --transport http orcheo http://127.0.0.1:5230/mcp
```

The client registers itself and opens the console in a browser. There you
sign in by email code or token, choose which of your permissions the agent
gets, and allow it. The agent then acts as you, with at most those
permissions, until you disconnect it on the Workspace page or your grant's
email or token changes. Its tokens work only at `/mcp`.

**Over stdio with a token.** `orcheo mcp` runs the server as a local process
that the client starts. Register it, for example in a project's `.mcp.json`:

```json
{
  "mcpServers": {
    "orcheo": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/orcheo", "orcheo", "mcp"],
      "env": {
        "ORCHEO_URL": "http://127.0.0.1:5230",
        "ORCHEO_TOKEN": "${ORCHEO_AGENT_TOKEN}"
      }
    }
  }
}
```

Clients such as Claude Code expand `${ORCHEO_AGENT_TOKEN}` from the
environment, which keeps the token out of the file. Without a token the
stdio server offers only the offline tools, which need no API.

Either way, the server lists only the tools the caller may use, and the API
checks every call:

| Permission | Tools |
| --- | --- |
| None | `search_nodes`, `show_node`, `validate_workflow`, `preview_workflow`, `test_workflow` |
| Any grant | `workspace_status` |
| read | `list_workflows`, `list_revisions`, `get_revision`, `preview_revision`, `list_runs`, `get_run`, `list_connections`, `list_connection_tools`, `list_reminders`, `get_reminder`, `list_due_reminders`, `list_mail_arrivals`, `list_scheduled_emails` |
| publish | `resolve_workflow`, `publish_workflow`, `delete_workflow` |
| execute | `new_request_key`, `submit_run`, `cancel_run`, `activate_trigger`, `promote_trigger`, `create_schedule`, `update_trigger`, `delete_trigger` |
| read and execute | `create_reminder`, `update_reminder`, `cancel_reminder` |
| read | Enabled Stalwart mailbox reads |
| read and execute | Enabled Stalwart mailbox writes, `cancel_scheduled_email` |
| administer | `pause_execution`, `resume_execution`, `check_runtime`, `probe_remote_server`, `add_remote_connection`, `update_remote_connection`, `refresh_remote_connection`, `disconnect_remote_connection`, `remove_remote_connection` |

Use `list_connections` to find connection IDs and `list_connection_tools` with
`connection_id` to inspect a remote server's recorded tools. Use `show_node`
for a tool's schemas. `search_nodes` searches the combined catalog and returns
up to 20 matches. For a legacy contract sharing a built-in name, pass the
match's `manifestDigest` as `manifest_digest` to `show_node`, or use
`nodes show --manifest-digest` in the CLI. Administrators can add and manage remote connections through
MCP. Review dry-run impacts before accepting changes. OAuth sign-in and token
entry still take place in the console. Never pass credentials to MCP tools.

Direct mailbox calls name an enrolled Stalwart connection. Preview writes with a
fresh request key, review the arguments and recipients with the user, and pass
the returned approval on submission. A send can use a reviewed one-off workflow
to schedule delivery. See [Direct Stalwart mail](deploy/stalwart.md) for the
request format and recovery guidance.

Read the `orcheo://dialect` MCP resource for the workflow language, graph rules
and runnable examples. It is available without workspace permissions.
The resource also describes named `schedule()` and `webhook()` declarations.
Use `activate_trigger` or `promote_trigger` with the reviewed revision's
approval to activate or move a live trigger.

Tools take workflow source and fixtures as arguments and never read or write
files. A lock comes back as a handle such as `lock_3f2a9c0d1e4b5a67`, which
later calls accept while the server keeps it in memory. Publishing new pins needs
the reviewed plan digest. A run that writes needs its write steps and the
approval from `preview_revision`. `submit_run` is annotated as destructive so
that a client can confirm it with the user. Agents can't change grants, approve
server builds, acknowledge a loss or install the service.
Agents with read access can subscribe to `orcheo://mail/arrivals` for direct
Stalwart INBOX arrivals and use `list_mail_arrivals` to resume from a cursor.
See the [mail operator guide](deploy/stalwart.md#inbox-arrival-notifications).

Agents can also subscribe to `orcheo://reminders/due` with MCP 2026-07-28
or inspect their private reminder history with list_due_reminders.
The server implements MCP
2026-07-28 and accepts `initialize` from clients of earlier revisions back to
2024-11-05.

### Compatibility

Workflow is the product term for a versioned Python source file and its
published revisions. Existing API clients may continue using `/recipes`,
the `recipe` request and response fields, and the original MCP tool names
such as `validate_recipe` and `publish_recipe`. The console also accepts
existing `#/recipes` bookmarks. New API clients can use the equivalent
`/workflows` routes. MCP discovery advertises the workflow tool names alongside deprecated legacy names.
Signed locks, approvals, stored records and JSON output retain their existing
field names. A Python source file can have any filename.

## Acceptance checks

**The M6 release gate was accepted on 2026-12-26.** The [acceptance report](project/acceptance.md) records the historical waiver and verification limits. Deployments may use the system disk for state. See the [delivery plan](project/plan.md) for follow-up work.

```sh
uv run --locked python project/checks/langgraph_semantics.py
uv run --locked pytest
# Use a dedicated test database, never a deployment database.
ORCHEO_TEST_DSN=postgresql://orcheo@localhost/orcheo_test uv run --locked pytest
# Set ORCHEO_TEST_REDIS_URL to a disposable Redis database for broker tests.
ORCHEO_TEST_DSN=postgresql://orcheo@localhost/orcheo_test \
  ORCHEO_TEST_REDIS_URL=redis://localhost:6379/9 uv run --locked pytest
```

The acceptance suite covers the original example fixtures, compiler diagnostics,
state and route isolation, revision and lock behavior, concurrency, access,
history fencing and controlled stdio MCP server failure modes. The PostgreSQL
tests create distinct synthetic workspaces, with disposable export directories.
They require a test database and are skipped if `ORCHEO_TEST_DSN` is absent.
The Redis transport tests also require `ORCHEO_TEST_REDIS_URL` and use
isolated test key prefixes. Acceptance CI provides both services.

The historical Linux acceptance installation verified the former local GitHub
integration and the Filesystem server. GitHub now uses the hosted MCP
connection. See the [operator guide](deploy/README.md#migrate-local-github-pins)
for existing revisions and triggers.
