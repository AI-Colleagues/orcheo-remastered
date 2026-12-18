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
| M3 · Execute live tools | M0 contracts and M1 adapter interface to start, M2 for exit tests | Constrained MCP adapter and operator profiles | R01, R09–R11 |
| M4 · Release the private MVP | M1–M3 | Tested installation and operator guide | R01–R12 |
| M5 · Enable shared hosting | Private MVP evidence | Multi-tenant pilot | S01–S04 |

M2 and M3 implementation can proceed in parallel once the compiler and
adapter interfaces are agreed. M3's integrated acceptance tests require the
M2 service, durable worker and storage. A live provider account is needed for
integration verification. Routine development and CI use synthetic data.

## M0 · Prove the integrations

- [ ] Select trusted builds of the GitHub and Filesystem MCP servers. Record
      their versions, digests, protocol profiles, notification capabilities
      and least-privilege settings.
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
- [ ] Implement exact ordered fixture call assertions, recording executor
      entry before fixture lookup or target and argument matching. Assert
      each tool's qualified name, version and connection alias. Compile
      recipes changing only the tool, package version or connection while
      keeping step IDs, arguments and results identical. Verify that the
      fixture fails on each target mismatch. Support expected workflow
      failures with stable code, step and path assertions, and return
      observed calls even on failure. Verify that fixture errors cannot
      satisfy an expected workflow failure.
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
      against the expected base. Export the lock file with pinned manifests,
      resolved binding IDs, policy versions and the saved IR. Discover the
      companion lock for offline review and argument-only edits. Reject
      mismatched pins and execution plan digests on publication.
- [ ] Implement candidate lock resolution and explicit acceptance of the
      reviewed plan digest for pin changes. Include every reviewed pin in the
      digest, including policy versions. Verify the base, pins and
      authorization transactionally before advancing the head.
- [ ] Implement authorized submission, request deduplication, the durable
      queue and step history. The worker invokes one compiled graph per run.
      Record dispatch before a call and commit its outcome before the adapter
      returns to LangGraph. Test with automatic retries and replay disabled.
- [ ] Add protected payload storage, retention and safe inspection.
- [ ] Implement the host supervisor's exclusive workspace execution slot,
      worker and tool process group cleanup, and the dedicated advisory-lock
      session without automatic reconnection. Start two workers and verify
      only one can dispatch. Test recovery before and after each durable
      checkpoint, including a recorded successful write.
- [ ] Implement the restore pause for submissions and worker claims using
      deployment state outside the restored database. Verify that API and
      supervisor restarts preserve the pause, and support reconciliation of
      execution history and request keys before resuming.

**M2 passes** when these tests succeed.

1. Race two publications with the same base. Exactly one advances the head.
   Find and fetch the original revision through history.
2. Submit one request concurrently twice and observe one run. Reuse its key
   with different inputs or a different recipe at the same revision number
   and expect a conflict.
3. Use two synthetic workspaces to attempt cross-workspace reads, writes and
   job claims with colliding names and known foreign IDs. All must fail
   without exposing data.
4. Publish using an omitted package version. Change the recommended version.
   Fetch the earlier revision and preview and test it offline using its
   companion lock. Verify its original plan digest and bindings. Publish an
   argument-only edit and verify that it retains the earlier package version.
   Then retarget a connection alias and confirm that offline review still
   identifies the original connection ID. Publication preserves that ID or
   conflicts if the binding is no longer available. Reject missing pinned
   manifests, a mismatched client plan, unaccepted pin changes and a candidate
   whose connection policy changed after review. In a separate case, hold
   the other reviewed pins fixed and resolve a candidate using a retargeted
   alias, changing only the binding ID. Test it offline with the old locked
   fixture and verify the binding mismatch fails the test. Review the
   binding, update the expected ID and verify the fixture passes. Record the
   reviewed candidate's digest.
   Change only the policy version of that binding and resolve a fresh
   candidate against the same source and base. Verify its digest differs
   and publication with the previous digest fails. Review the new candidate,
   publish with its digest and verify the old revisions retain their pins.
5. Pause a worker after its write dispatch record commits and before it sends
   the request. Terminate its database session and start a replacement.
   Withhold cleanup and verify that the replacement cannot claim or dispatch
   while the old process group is alive, even if the advisory lock is free.
   Terminate and reap the group, recover the interrupted run as `unknown`
   and verify a queued run can now complete. Repeat with unconfirmed cleanup
   and after supervisor restart, including a tool process that outlives its worker.
   Execution must stay paused until cleanup is confirmed.

## M3 · Execute live tools

- [ ] Load reviewed manifests and operator-owned profiles. Start isolated
      stdio processes, check tool availability and contract fingerprints,
      call selected nodes and validate their results.
- [ ] Apply time, payload and resource limits. Check access again before
      dispatch. Fetch the current tool list and recheck the affected contract
      immediately before each call. Restrict destinations and reject empty
      exports.
- [ ] Implement profile-specific notification handling. For 2026-07-28
      servers advertising tool-list notifications, establish the subscription
      and verify its acknowledgment and filter before checking contracts.
      Verify missing or incomplete acknowledgments prevent dispatch.
      Test legacy notification handling and a profile without notification
      support. The latter still checks fresh lists before every call.
- [ ] Use a controllable MCP test server for pagination, tool removal, schema
      changes, tool-list notifications, invalid results, tool-reported errors
      and lost responses. Change or remove the writer after initial
      verification while the read step runs. Assert zero writer requests,
      including when a changed list is returned even without a notification.
      Deliver a change notification during pagination and after the final
      list check but before dispatch. End the subscription between the check
      and dispatch and verify the request is withheld in each case.
      Verify a new session requires a fresh subscription and checks before
      its first call.
- [ ] Repeat the M2 paused-worker recovery test using actual supervised
      stdio tool processes. Verify no replacement write is dispatched before
      both the old worker and all of its tool processes are gone.
- [ ] Inject a fake credential into provider errors and stderr. Check CLI
      output, API responses, logs, persisted diagnostics, recipe exports
      and generated lock files for leakage.

**M3 passes** after integration with M2 when a changed or removed tool
prevents dispatch, including changes between steps, and missing notes or
denied destinations cause zero writes. Also simulate a server that writes
successfully and drops its reply. The worker must report `unknown`, make
exactly one attempt and skip remaining steps, including after a restart.
The supervised takeover test must pass with real tool processes.

## M4 · Release the private MVP

- [ ] Package the service, database migrations, CLI, pinned manifests and
      sample connection configuration. Document installation on a clean host,
      credential rotation, backup, restore, supervised worker shutdown and
      interrupted-write recovery, including how to recover a paused workspace
      or move it to another host after confirmed shutdown.
- [ ] Run the complete workflow against a test repository and disposable
      export directory. Compare the saved bytes and reported tag. Publish the
      filename edit and verify each revision still targets its own file.
- [ ] Deny an unapproved write, revoke a queued run's access and interrupt
      a worker after dispatch. Confirm the operator can tell what completed
      and whether manual reconciliation is needed.
- [ ] Exercise the [backup and restore procedure](design.md#backup-and-restore).
      Take a backup while a write run is queued. Execute its write
      successfully but drop the response, then submit and complete another
      write run using a different request key. Stop the supervisor and
      worker and queue a third run. Set the durable restore pause, confirm
      process cleanup and restore the backup.
      Verify the restored queued run is never claimed and submission retries
      are rejected with a recovery diagnostic, even after restarting the
      API and supervisor. Attempt recovery without the post-backup history
      and confirm the workspace stays paused.
      Reconcile using retained recovery records, verify the first run is
      `unknown`, the second run remains successful and retries return their
      original run IDs after recovery and resumption. Verify the previously
      unclaimed third run can complete with zero further calls for either
      earlier write.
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
   proposed write using `expectCalls: ["fetch", "save"]`, the expected
   targets, text and the same tag. Temporarily change the writer's
   connection alias to another valid alias while keeping its arguments the
   same. The fixture must fail. Restore the original alias.
4. Test missing, null, empty and whitespace-only release bodies using
   the [failure fixtures](design.md#a-complete-recipe). Each case must assert
   `expectCalls: ["fetch"]` and the corresponding workflow diagnostic.
   Verify the CLI returns a passing test result with a failed workflow
   outcome and reports exactly one observed call to `fetch`. Inject an
   unexpected call to the fixture writer and verify the test fails even
   when the workflow also reports the expected error.

Keep the baseline, final diff, diagnostic codes and call counts as regression
evidence. The exercise requires no specific model or graphical interface.

## Graph extensions after the MVP

Use the [PR triage recipe](examples/pr_triage.py) as a second acceptance
case. This work can proceed independently of shared hosting.

- [ ] Support forks, list-source joins and `add_conditional_edges` with
      restricted predicates. Verify both reads finish before classification.
      Reject joins with a potentially skipped predecessor and reads of a
      skipped ticket. Both successful paths must return the verdict.
      Reject concurrent paths of unequal lengths converging through separate
      incoming edges. Replace those edges with a list-source join and verify
      the destination runs exactly once after both paths complete. Verify
      mutually exclusive incoming edges can converge with one invocation
      on either route.
- [ ] Compile `each` to indexed LangGraph `Send` tasks, a child graph per PR
      and ordered collection. Reject leaked child state and out-of-scope
      `item` references. Preview the possible per-item writes.
- [ ] Before enabling child graphs, migrate step history to invocation paths
      and backfill root-level records. Extend fixture assertions and run
      inspection with the same paths. Authorize graph-qualified write steps
      and reserve each dispatch against its approved invocation limit.
      Verify two failing PRs produce distinct ticket records and that an
      approval for a different path cannot authorize either ticket. Exhaust
      the approved invocation count and verify no extra write is attempted.
      Attempt to reserve the same invocation path twice with remaining
      write allowance and verify no second request is sent.
- [ ] Simulate slow and fast iterations. Verify independent item and tool
      limits, stable output order and one digest per nonempty batch. Empty
      batches must produce an empty list and no writes.
- [ ] Simulate two ticket writes with one confirmed success and one lost
      response. Verify distinct persisted outcomes, an `unknown` run, no
      digest or notification, and no new dispatch after failure is observed.
      Repeat after restart and confirm neither ticket is replayed.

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
| S03 · Dispatch and quotas | Saturate one tenant's allowance. Another tenant can still start work. Expire a paused worker's lease between the dispatch record and request, and verify replacement dispatch is gated by confirmed process termination or tool-boundary fencing. Verify that an unresolved write is never replayed and that usage counts remain tenant-specific. |
| S04 · Lifecycle operations | Export, restore and delete one tenant's data in a test deployment. Repeat the M4 restore test for that tenant and confirm isolation of recovery and dispatch from other tenants. Confirm audit evidence and verify that the other tenant's data is unchanged. |

Migrate the private workspace into an explicitly owned tenant and repeat the
live example before admitting a second customer. Use pilot feedback to rank
additional packages, triggers and a run console. None is a dependency for
testing isolation.
