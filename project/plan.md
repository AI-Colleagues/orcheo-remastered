# Orcheo delivery plan

**Status** Proposed · [Product requirements](requirements.md) · [Technical design](design.md)

The first release is complete when an agent can edit and test a two-server
workflow offline and an operator can safely run the reviewed revision in a
private workspace. Use the [release notes example](design.md#a-complete-recipe)
as the acceptance case throughout development.

## Sequence

| Milestone | Depends on | Deliverable | Requirements covered |
| --- | --- | --- | --- |
| M0 · Prove the integrations | None | Two verified tool contracts and sanitized fixtures | R01, R09 |
| M1 · Author offline | M0 contracts | CLI, Python AST compiler, versioned graph IR and LangGraph adapter | R02–R06 |
| M2 · Publish and track runs | M1 compiler interface | Single-workspace service with a fixture worker | R07, R08, R10–R12 |
| M3 · Execute live tools | M0 contracts and M1 adapter interface | Constrained MCP adapter and operator profiles | R01, R09–R11 |
| M4 · Release the private MVP | M1–M3 | Tested installation and operator guide | R01–R12 |
| M5 · Enable shared hosting | Private MVP evidence | Multi-tenant pilot | S01–S04 |

M2 and M3 can proceed in parallel once the compiler and adapter interfaces
are agreed. A live provider account is needed for integration verification.
Routine development and CI use synthetic data.

## M0 · Prove the integrations

- [ ] Select trusted builds of the GitHub and Filesystem MCP servers. Record
      their versions, digests, protocol profiles and least-privilege settings.
- [ ] Discover tools, select the two example nodes and capture sanitized
      input schemas, success responses and failures. Check whether the pinned
      GitHub build supplies the required release fields as structured data.
- [ ] Confirm the Filesystem server can write inside a disposable export
      volume and cannot access the rest of the host. Record overwrite behavior.
- [ ] Write the first package manifests and a small contract test per node.
      Keep raw MCP responses separate from normalized recipe fixtures.

**M0 passes** when the expected tag and body come back from a known release
and the bytes written to the disposable volume match those notes. If
the server produces only text, specify and test a decoder for that exact build
or select a compatible build before freezing the package contract.

## M1 · Author offline

- [ ] Specify the v1 grammar for `StateGraph`, `add_node`, `add_edge` and
      `compile` using [release.py](examples/release.py). Parse the AST without
      importing or executing the recipe. Preserve source locations and text.
- [ ] Resolve generic `server.tool` definitions from manifests. Register a
      third fixture server without modifying the grammar. Compile named
      bindings and the explicit route. Validate result availability and types.
- [ ] Pin a tested LangGraph version. Generate a state schema from inputs
      and node IDs. Turn the versioned JSON plan into native graph nodes
      and edges, then compile and invoke it with fixture adapters. Assert
      that only the declared output projection leaves the graph.
- [ ] Build catalog search and single-node inspection, then implement
      validation, preview and fixture execution with a shared compiler.
- [ ] Ship the example files and command help. Test stdout envelopes, exit
      codes and the difference between errors and deferred runtime checks.
- [ ] Test duplicate names, missing steps, literal subscripts, nulls,
      incompatible types and input collisions. Reorder the two `add_node`
      lines and expect the same plan. Reverse their edges and expect an
      unavailable-result error. Reject unsupported imports and module-level
      side effects without running them.
- [ ] In a separate fixture, swap two independent reads in the graph only.
      Verify the preview order changes while both definitions and all
      argument bindings stay identical.

**M1 passes** when an agent completes the [editing exercise](#agent-editing-exercise)
in a network-disabled environment and instrumentation records zero live
connections and zero MCP subprocesses.

## M2 · Publish and track runs

- [ ] Create workspace-scoped storage, migrations and a private service.
      Bootstrap one workspace, operator credentials and connection metadata.
- [ ] Implement publication, history, exact revision retrieval and comparison
      against the expected base. Reject mismatched package digests on publication.
- [ ] Implement authorized submission, request deduplication, the durable
      queue and step history. The worker invokes one compiled graph per run.
      Record dispatch before a call and commit its outcome before the adapter
      returns to LangGraph. Test with automatic retries and replay disabled.
- [ ] Add protected payload storage, retention and safe inspection. Start
      two workers and verify only one can dispatch. Test recovery before and
      after each durable checkpoint, including a recorded successful write.

**M2 passes** when these three tests succeed.

1. Race two publications with the same base. Exactly one advances the head.
   Find and fetch the original revision through history.
2. Submit one request concurrently twice and observe one run. Reuse its key
   with different inputs or a different recipe at the same revision number
   and expect a conflict.
3. Use two synthetic workspaces to attempt cross-workspace reads, writes and
   job claims with colliding names and known foreign IDs. All must fail
   without exposing data.

## M3 · Execute live tools

- [ ] Load reviewed manifests and operator-owned profiles. Start isolated
      stdio processes, check tool availability and contract fingerprints,
      call selected nodes and validate their results.
- [ ] Apply time, payload and resource limits. Check access again before
      dispatch. Restrict destinations and reject empty exports.
- [ ] Use a controllable MCP test server for pagination, tool removal, schema
      changes, invalid results, tool-reported errors and lost responses.
- [ ] Inject a fake credential into provider errors and stderr. Check CLI
      output, API responses, logs, persisted diagnostics and recipe exports
      for leakage.

**M3 passes** when a changed schema prevents dispatch and missing notes or
denied destinations cause zero writes. Also simulate a server that writes
successfully and drops its reply. The worker must report `unknown`, make
exactly one attempt and skip remaining steps, including after a restart.

## M4 · Release the private MVP

- [ ] Package the service, database migrations, CLI, pinned manifests and
      sample connection configuration. Document installation on a clean host,
      credential rotation, backup, restore and interrupted-write recovery.
- [ ] Run the complete workflow against a test repository and disposable
      export directory. Compare the saved bytes and reported tag. Publish the
      filename edit and verify each revision still targets its own file.
- [ ] Deny an unapproved write, revoke a queued run's access and interrupt
      a worker after dispatch. Confirm the operator can tell what completed
      and whether manual reconciliation is needed.
- [ ] Repeat the offline exercise using the packaged CLI. Link the passing
      automated checks and sanitized live run records to R01–R12.

**Release the MVP** when all acceptance criteria pass from a clean installation.
Block release on any unintended call, credential leak, cross-workspace access
or automatic replay of a write with an unknown outcome.

## Agent editing exercise

Give an agent the bundled CLI, the example files and this instruction.

> Export the notes to `/exports/release.md`. Keep the source repository and
> returned tag unchanged. Show the planned calls and prove the edit offline.

1. Start with `content` intentionally misspelled as `contents` in the
   recipe. The agent should locate the node by search, inspect its contract
   and repair the reported path using the structured diagnostic.
2. Compare the repaired recipe with the valid baseline. Only
   the `path` argument of `save` in `release.py` should differ. Check the
   compiled plan at `/steps/save/args/path`. Definitions and routing must
   stay unchanged. The unchanged fixture should detect the destination change.
3. Update just the fixture's expected path. Verify one read followed by one
   proposed write, the expected text and the same tag. Test missing, null,
   empty and whitespace-only release bodies. In each case verify that the
   fixture writer is never invoked.

Keep the baseline, final diff, diagnostic codes and call counts as regression
evidence. The exercise requires no specific model or graphical interface.

## Graph extensions after the MVP

Use the [PR triage recipe](examples/pr_triage.py) as a second acceptance
case. This work can proceed independently of shared hosting.

- [ ] Support forks, list-source joins and `add_conditional_edges` with
      restricted predicates. Verify both reads finish before classification.
      Reject joins between mutually exclusive paths and reads of a skipped
      ticket. Both successful paths must return the verdict.
- [ ] Compile `each` to indexed LangGraph `Send` tasks, a child graph per PR
      and ordered collection. Reject leaked child state and out-of-scope
      `item` references. Preview the possible per-item writes.
- [ ] Simulate slow and fast iterations. Verify independent item and tool
      limits, stable output order and one digest per nonempty batch. Empty
      batches must produce an empty list and no writes.

### MicroPython sandbox

- [ ] Pin `micropython-wasm`, Wasmtime and the WASI artifact digest. Run
      `uv run --script project/checks/micropython_nodes.py` in CI against
      the trusted example. Repeat the checks on runtime upgrades.
- [ ] Extract each `@node` without executing the recipe. Invoke it with
      JSON arguments in a fresh one-shot guest in a separate worker.
      Keep host functions, network access, credentials and mounts disabled.
- [ ] Enforce guest fuel, memory and timeout limits plus worker CPU, memory,
      deadline and stream capture limits. Test that oversized output stops
      during capture and that consecutive invocations share no guest state.
- [ ] Verify a trap, unsupported import, timeout, malformed output or
      wrong return type blocks dependent writes. Confirm that diagnostics
      omit raw guest output and that no host Python fallback runs.

## M5 · Enable shared hosting

This work follows the MVP. Keep the existing recipe files as compatibility
tests throughout the transition.

| Work | Evidence required before a shared pilot |
| --- | --- |
| S01 · Membership and scoped grants | A revoked service account loses access to new and queued runs. A publisher cannot grant itself execution rights. |
| S02 · Database and runtime isolation | Two tenants concurrently use identical aliases and recipe IDs. Pooled connections, restarted workers, caches, exports and secret lookups never cross boundaries. |
| S03 · Dispatch and quotas | Saturate one tenant's allowance. Another tenant can still start work. Reclaim a lost lease without repeating an unresolved write. Verify per-tenant usage counts. |
| S04 · Lifecycle operations | Export, restore and delete one tenant's data in a test deployment. Confirm audit evidence and verify that the other tenant's data is unchanged. |

Migrate the private workspace into an explicitly owned tenant and repeat the
live example before admitting a second customer. Use pilot feedback to rank
additional packages, triggers and a run console. None is a dependency for
testing isolation.
