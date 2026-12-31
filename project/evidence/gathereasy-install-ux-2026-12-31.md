# GatherEasy source installation UX

On the local macOS development workspace, I ran

```sh
orcheo servers add gathereasy \
  --development --network --trust-definition --install \
  -- /absolute/path/to/orcheo-gathereasy-mcp
```

The trust flags approved the definition and installation without interactive
prompts. Orcheo ran `uv sync --locked --python 3.12` in the source directory,
created `.venv`, and discovered `upsert_listing` as a write. It displayed the
command, network access, read-only mounts and the dispatch pause before asking
for registration confirmation.

After confirmation, the first compatibility check failed and the CLI reported
`SERVER_REGISTRATION_INCOMPLETE` at the verify stage. The profile, package and
connection had already been saved. Dispatch was paused with no active runs.
The running development services had started before the profile path was
configured and did not see the generated registry.

The development service profile resolver was updated to find the existing
checkout registry when the environment lacks a path. The launcher reloaded the
services. A retry of the compatibility check passed with zero blocked
revisions, and dispatch was resumed.

## Remaining setup

Bind a workspace secret to `EVENT_STORE_DSN` on the Connections page.
The schema-only check did not call `upsert_listing` or test PostgreSQL.
Run the workspace compatibility check after binding before executing workflows.

## Friction observed

- An older running launcher did not supply the new profile path. Registration
  reached the verification stage before detecting the mismatch.
- The initial error reported only a generic verification failure. Inspecting
  the live connection view and checking the local schema separately was needed
  to identify the missing profile.
- The mount list included the entire virtual environment and source paths.
  The operator must review those paths and network access before approval.
