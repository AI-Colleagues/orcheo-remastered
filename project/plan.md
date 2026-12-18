# Orcheo delivery plan

**Status** Proposed · [Product requirements](requirements.md) · [Technical design](design.md)

The first release is complete when an agent can author, edit and test a
two-server workflow offline and an operator can safely run the reviewed
revision in a private workspace. Use the [release notes example](design.md#a-complete-recipe)
as the acceptance case throughout development.

## Sequence

| Milestone | Depends on | Deliverable | Requirements covered |
| --- | --- | --- | --- |
| M0 · Prove the integrations | None | Two verified tool contracts, sanitized fixtures and a chosen process sandbox | R01, R09 |
| M1 · Author offline | M0 contracts | CLI, Python AST compiler, versioned graph IR and LangGraph adapter | R02–R06 |
| M2 · Publish and track runs | M1 compiler interface | Single-workspace service with a fixture worker | R07, R08, R10–R12 |
| M3 · Execute live tools | M0 contracts and M1 adapter interface to start, M2 for exit tests | Constrained MCP adapter and operator profiles | R01, R09–R11 |
| M4 · Release the private MVP | M1–M3 | Tested installation, upgrade procedure and operator guide | R01–R12 |
| M5 · Extend the graph language | Private MVP | Branches, joins, iteration and sandboxed custom nodes | [Graph extensions](requirements.md#graph-extensions-after-the-mvp) and [custom Python nodes](requirements.md#custom-python-nodes-after-the-mvp) |
| M6 · Enable shared hosting | Private MVP evidence | Multi-tenant pilot | S01–S04 |

M2 and M3 implementation can proceed in parallel once the compiler and
adapter interfaces are agreed. M3's integrated acceptance tests require the
M2 service, durable worker and storage. A live provider account is needed for
integration verification. Routine development and CI use synthetic data.
M5 and M6 are independent of each other.

## M0 · Prove the integrations

- [ ] Select trusted builds of the GitHub and Filesystem MCP servers. Record
      their versions, digests, protocol profiles, notification capabilities
      and least-privilege settings. Establish from each build's source and
      launch settings whether its tool list stays fixed, since the protocol
      allows lists to change over time, and select only the notification
      profiles these builds need.
- [ ] Discover tools, select the two example nodes and capture sanitized
      input schemas, success responses and failures. Check whether the pinned
      GitHub build supplies the required release fields as structured data.
- [ ] Choose the sandbox that confines each server process, such as
      bubblewrap or nsjail started by the worker. Verify that every server
      process stays inside the worker's execution group.
- [ ] Confirm the Filesystem server can write inside a disposable export
      volume and cannot access the rest of the host. Verify that client
      roots cannot replace its configured directories. Record whether an
      overwrite is atomic and what an interrupted write leaves behind.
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
      argument bindings and the explicit route. Validate result availability
      and types.
- [ ] Pin a tested LangGraph version. Run
      `uv run --script project/checks/langgraph_semantics.py` in CI and
      before each LangGraph upgrade. Generate the state schema and native
      node names from the IR, never from author-chosen names. Turn the
      versioned JSON plan into native graph nodes and edges, then compile
      and invoke it with fixture adapters. Assert that only the declared
      output projection leaves the graph.
- [ ] Add a regression test for name isolation. Reject inputs and step IDs
      that are not lowercase identifiers, such as `branch:to:save`,
      `__start__` and `join:fetch:save`, with a stable diagnostic. Then give
      the adapter an IR that uses those names directly and verify that it
      builds the graph from generated names only and that `save` runs once,
      after `fetch` completes.
- [ ] Build catalog search and single-node inspection, then implement
      validation, preview and fixture execution with a shared compiler.
- [ ] Read each fixture's workflow inputs and validate them against the
      input schema. Implement exact ordered fixture call assertions,
      recording executor entry before fixture lookup or target and argument
      matching. Assert each tool's qualified name, version and connection
      alias. Compile
      recipes changing only the tool, package version or connection while
      keeping step IDs, arguments and results identical. Verify that the
      fixture fails on each target mismatch. Support expected workflow
      failures with stable code, step and path assertions, and return
      observed calls even on failure. Verify that fixture errors cannot
      satisfy an expected workflow failure.
- [ ] Ship the example files and command help. Test stdout envelopes, exit
      codes, 1-based source columns counted in code points and the
      difference between errors and deferred runtime checks.
- [ ] Test duplicate names, missing steps, literal subscripts, nulls,
      incompatible types and input collisions. Reorder the two `add_node`
      lines and expect the same plan. Reverse their edges and expect an
      unavailable-result error. Reject unsupported imports and module-level
      side effects without running them.
- [ ] In a separate fixture, swap two independent reads in the graph only.
      Verify the preview order changes while both definitions and all
      argument bindings stay identical.

**M1 passes** when an agent passes the [agent exercises](#agent-exercises)
in a network-disabled environment and instrumentation records zero live
connections and zero MCP subprocesses.

## M2 · Publish and track runs

- [ ] Create workspace-scoped storage, migrations and a private service.
      Bootstrap one workspace, operator credentials and connection metadata.
- [ ] Implement publication, history, exact revision retrieval and comparison
      against the expected base. Export the lock file with pinned manifests,
      connection IDs, policy versions and the saved IR, and write the new
      revision's lock after publication. Discover the companion lock for
      offline review and argument-only edits. Reject mismatched pins and
      execution plan digests on publication. Validate each submitted
      fixture's inputs, rerun the fixtures on the service, reject the
      publication if any fails and store each fixture with its inputs.
- [ ] Implement candidate lock resolution, including for new recipes, and
      explicit acceptance of the reviewed plan digest whenever pins are
      added or changed. Include every reviewed pin in the digest, including
      policy versions, and keep provenance out of it. Verify the base, pins
      and authorization transactionally before advancing the head. Before
      applying a connection policy change, list the revisions it would block.
- [ ] Implement submission authorized by a write approval for the exact
      revision, request deduplication, the durable queue, cancellation,
      `--wait` and step history. The worker invokes one compiled graph per
      run. Record dispatch before a call and commit its outcome before the
      adapter returns to LangGraph. Run each dispatch and its outcome commit
      outside LangGraph's cancellation scope. Test with automatic retries
      and replay disabled.
- [ ] Add protected payload storage, retention and safe inspection.
- [ ] Implement the host supervisor's exclusive workspace execution slot,
      cleanup of the worker and tool execution group after a bounded grace
      period, and the dedicated advisory-lock session without automatic
      reconnection. Start two workers and verify only one can dispatch. Test
      recovery before and after each durable checkpoint, including a
      recorded successful write.
- [ ] Implement the external execution state: the restore pause, the
      restore epoch and the high-water mark. Count every committed state
      change, including claims, step outcomes and cancellations, and raise
      the mark before any response, request or graph update depends on it.
      Roll back a counted transaction whose number does not exceed the
      mark. Compare the epoch and counter at startup and on every new
      database session. Start paused when the database is behind the mark,
      has another epoch or the state is missing. Verify that API and
      supervisor restarts preserve the pause. Implement the audited loss
      acknowledgment, restore epochs and the CLI's durable record of the
      epoch in which it first sent each request key.
- [ ] Implement the upgrade check, which reruns stored fixtures with their
      stored inputs against a candidate adapter, LangGraph version or
      custom-node runtime. Cover every revision that is executable or
      blocked only by a disabled connection, record passing compatibility
      evidence per runtime and list the revisions that would be blocked.
      Require evidence for the current runtime at submission and claim.

**M2 passes** when these tests succeed.

1. **Concurrent publication.** Race two publications with the same base.
   Exactly one advances the head. Find and fetch the original revision
   through history.
2. **Submission.** Submit one request concurrently twice and observe one
   run. Reuse its key with different inputs or a different recipe at the
   same revision number and expect a conflict. Publish a revision that
   differs only in comments and the order of its `add_node` registrations.
   Verify that its plan digest is unchanged and that the earlier revision's
   write approval cannot authorize it.
3. **Workspace isolation.** Use two synthetic workspaces to attempt
   cross-workspace reads, writes and job claims with colliding names and
   known foreign IDs. All must fail without exposing data.
4. **First publication.** Reject a new recipe published without its
   accepted candidate digest, without a fixture, with a failing fixture or
   with fixture inputs that fail the input schema. After a successful
   publication, rerun its stored fixtures from the revision record alone
   and verify that they pass.
5. **Pinned versions.** Publish using an omitted package version. Change
   the recommended version. Fetch the earlier revision and preview and test
   it offline using its companion lock. Verify its original plan digest and
   connection IDs. Publish an argument-only edit and verify that it retains
   the earlier package version.
6. **Alias retargeting.** Retarget a connection alias and confirm that
   offline review still identifies the original connection ID. Publication
   preserves that ID or conflicts if the connection is no longer available.
   Reject missing pinned manifests, a mismatched client plan, unaccepted pin
   changes and a candidate whose connection policy changed after review.
7. **Reviewed connection change.** Hold the other reviewed pins fixed and
   resolve a candidate using a retargeted alias, changing only the
   connection ID. Test it offline with the old locked fixture and verify
   the mismatch fails the test. Review the connection, update the expected
   ID and verify the fixture passes. Record the reviewed candidate's digest.
8. **Policy version change.** Change only the policy version of that
   connection. Verify that the service first listed the revisions the change
   would block and that they no longer run. Resolve a fresh candidate
   against the same source and base. Verify its digest differs and
   publication with the previous digest fails. Review the new candidate,
   publish with its digest and verify the old revisions retain their pins.
9. **Worker takeover.** Pause a worker after its write dispatch record
   commits and before it sends the request. Terminate its database session
   and start a replacement. Withhold cleanup and verify that the replacement
   cannot claim or dispatch while the old execution group is alive, even if
   the advisory lock is free. Terminate and reap the group, recover the
   interrupted run as `unknown` and verify a queued run can now complete.
   Repeat with unconfirmed cleanup and after supervisor restart, including
   a tool process that outlives its worker. Execution must stay paused until
   cleanup is confirmed.
10. **Cancellation during dispatch.** While a write awaits its reply, cancel
    its node task as a run deadline would, and separately cancel the run.
    Verify the reply still commits its outcome, or the write becomes
    `unknown` at its call deadline, with exactly one request. Cancel a
    queued run and verify it never dispatches.

## M3 · Execute live tools

- [ ] Load reviewed manifests and operator-owned profiles. Start isolated
      stdio processes in the M0 sandbox, verify tool availability and
      contract fingerprints, call selected nodes and validate their results.
- [ ] Apply time, payload and resource limits. Check access and the server's
      verification state again before each dispatch. Restrict destinations
      and reject empty exports.
- [ ] Implement notification handling for the profiles selected in M0. For
      2026-07-28 servers advertising tool-list notifications, establish the
      subscription and verify its acknowledgment and filter before checking
      contracts. Verify missing or incomplete acknowledgments prevent
      dispatch. Implement per-call re-listing only if a selected profile
      needs it.
- [ ] Use a controllable MCP test server for inconsistent pages, tool
      removal, schema changes, tool-list notifications, invalid results,
      tool-reported errors and lost responses. Change or remove the writer
      after initial verification while the read step runs, with a
      notification, and assert zero writer requests. Deliver a change
      notification during verification and after the final pre-call check
      but before dispatch. End the subscription between the check and
      dispatch. Verify the request is withheld in each case, and that a new
      process requires a fresh subscription and verification before its
      first call. If a selected profile re-lists before each call, also
      change the list without a notification and assert zero writer requests.
- [ ] Repeat the M2 worker takeover test using actual supervised stdio tool
      processes in the M0 sandbox. Verify no replacement write is dispatched
      before both the old worker and all of its tool processes are gone.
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
      sample connection configuration. Document installation on a clean
      Linux host, credential rotation, WAL archiving, backup, restore,
      keeping the external execution state out of database backups and host
      snapshots, loss acknowledgment, supervised worker shutdown and
      interrupted-write recovery, including how to recover a paused
      workspace or move it to another host after confirmed shutdown. Document runtime upgrades and
      server-build patches. Warn that exported files are untrusted input to
      downstream builds.
- [ ] Run the complete workflow against a test repository and disposable
      export directory. Compare the saved bytes and reported tag. Publish the
      filename edit and verify each revision still targets its own file.
- [ ] Deny an unapproved write, revoke a queued run's access and interrupt
      a worker after dispatch. Confirm the operator can tell what completed
      and whether manual reconciliation is needed.
- [ ] Exercise an upgrade. Run the upgrade check for a newer adapter or
      LangGraph version. Verify that a revision whose stored fixture fails
      is reported and blocked while the others still run. Disable a
      connection before the check, re-enable it afterward and verify that
      the check covered its revisions. Remove one revision's evidence and
      verify that submission and claiming both refuse it until its stored
      fixtures pass on the new runtime, including for a run queued before
      the upgrade. Approve a patched Filesystem server build with identical
      contract fingerprints after its contract tests pass, and verify
      existing revisions run without republishing. Change a fingerprint and
      verify dispatch is blocked.
- [ ] Exercise the [backup and restore procedure](design.md#backup-and-restore)
      with complete history. Take a base backup while a write run is
      queued. Execute its write successfully but drop the response, then
      submit and complete another write run using a different request key.
      Stop the supervisor and worker, queue a third run and set the restore
      pause. Confirm process cleanup, restore the backup and replay the
      retained WAL. Verify that submissions are rejected with a recovery
      diagnostic until the operator resumes, even after restarting the API
      and supervisor, and that resuming requires the restored history to
      reach the high-water mark. After resuming, verify the first run is
      `unknown`, the second remains successful, retries return their
      original run IDs and the third run completes with zero further calls
      for either earlier write.
- [ ] Restore the same base backup without setting the pause, once on the
      original host and once on a replacement host without the external
      execution state. Verify that both start paused.
- [ ] Take a base backup while a write run is queued, then cancel that run
      and change nothing else, so the backup differs from the database only
      by the cancellation. Restore the backup without setting the pause
      while the API keeps running. Verify that the API detects the restore
      when it reconnects, that the workspace stays paused and that the
      cancelled run never dispatches.
- [ ] Restore the base backup without the later WAL, after also backing up
      the database as it stood. Verify the restored queued run is never
      claimed and the workspace stays paused. Acknowledge the loss, then
      fetch a run's status so the CLI receives the new epoch. Verify that
      the first run becomes `unknown` without any call and that a retry of
      its key returns it. Verify that a retry of the second run's key still
      sends its original epoch and is rejected, and that a deliberate
      submission with a new key completes. Make changes until the counter
      equals that of the backup taken before this restore, restore it and
      verify that the epoch check keeps the workspace paused.
- [ ] Repeat the agent exercises using the packaged CLI. Link the passing
      automated checks and sanitized live run records to R01–R12.

**Release the MVP** when all acceptance criteria pass from a clean installation.
Block release on any unintended call, credential leak, cross-workspace access
or automatic replay of a write with an unknown outcome.

## Agent exercises

The M1 and M4 gates run two exercises with the bundled CLI and the example
files. Neither requires a specific model or graphical interface. For a gate,
fix the model, the agent harness version and a budget of 40 tool calls per
attempt. Run each exercise ten times from a clean working directory and
require at least nine passes per exercise. Keep the transcripts, baselines,
final diffs, diagnostic codes and call counts as regression evidence.

### Authoring exercise

Give the agent an empty working directory and this instruction.

> Export the latest release notes of a GitHub repository to
> `/exports/latest.md` and return the release tag as `tag`. Take the owner
> and repository as inputs. Use the `source` connection for GitHub and
> `docs` for the export. Prove offline that a release without notes writes
> nothing.

1. The agent should find both nodes by search and inspect their contracts
   instead of guessing tool names or arguments.
2. Compile its recipe and [release.py](examples/release.py). After renaming
   steps and inputs, the two plans must have the same calls, targets,
   argument bindings, route and output projection.
3. Its fixtures must pass and assert one read followed by one write for a
   release with notes, and a single read with the expected workflow
   diagnostic for a release without notes.

### Editing exercise

Give the agent the example files and this instruction.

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

## M5 · Extend the graph language

Use the [PR triage recipe](examples/pr_triage.py) as a second acceptance
case. Fixture-level work can start with fixture packages for its GitHub
reads and its issue and chat tools.

### Graph extensions

- [ ] Adapt the GitHub package to the triage reads by the M0 procedure.
      The current server has no separate checks or reviews tools. Both are
      methods of `pull_request_read`, which requires `owner`, `repo`,
      `pullNumber` and a `method` such as `get_check_runs`, `get_status` or
      `get_reviews`. CI results can arrive as check runs or commit
      statuses, so the checks contract may need both. Require a literal
      `method` that selects a reviewed result contract and decoder, and
      reject unlisted methods. These reads take `page` and `perPage`, so
      never classify a pull request from a partial page of checks or
      reviews. Update the example's definitions and inputs, including
      `owner`, to the curated contracts.
- [ ] Curate packages for the triage example's issue and chat tools by the
      same procedure, or adapt the example to curated servers.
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
- [ ] Fail one child while a sibling's ticket write awaits its reply. Verify
      that the sibling's write records its own outcome, that no further
      dispatch starts and that the run is `unknown` only if that write stays
      unresolved.

### MicroPython sandbox

- [ ] Pin `micropython-wasm`, Wasmtime and the WASI artifact digest. Run
      `uv run --script project/checks/micropython_nodes.py` in CI against
      the trusted example. Repeat the checks on runtime upgrades.
- [ ] Extract each `@node` without executing the recipe. Invoke it with
      JSON arguments in a fresh one-shot guest in a separate worker.
      Keep host functions, network access, credentials and mounts disabled.
      Put the runtime behind an interface that takes a definition and JSON
      arguments and returns a JSON result.
- [ ] Enforce guest fuel, memory and timeout limits plus worker CPU, memory,
      deadline and stream capture limits. Capture output with a runner that
      stops at the budget, because `micropython_wasm.run()` buffers it
      without a limit. Test that oversized output stops during capture and
      that consecutive invocations share no guest state.
- [ ] Reject references to module-level names, disallowed imports and
      unsupported syntax during validation without calling the function.
- [ ] Run custom nodes in every fixture test and reject a fixture that
      supplies a custom node's result. Change `classify` so a failing PR
      becomes `pending` and verify the triage fixture fails because the
      ticket call disappears.
- [ ] Verify a trap, unsupported import, timeout, malformed output or
      wrong return type blocks dependent writes. Confirm that diagnostics
      omit raw guest output and that no host Python fallback runs.

**M5 passes** when the triage recipe's fixture suite passes with custom
nodes running in the sandbox. It must cover empty, single-PR and multi-PR
batches, a failing child while a sibling's write awaits its reply, and a lost
ticket response across a restart. A live run against test accounts must
create exactly the expected tickets and post one digest.

## M6 · Enable shared hosting

This work follows the MVP. Keep the existing recipe files as compatibility
tests throughout the transition.

| Work | Evidence required before a shared pilot |
| --- | --- |
| S01 · Membership and scoped grants | A revoked service account loses access to new and queued runs. A publisher cannot grant itself execution rights. |
| S02 · Database and runtime isolation | Two tenants concurrently use identical aliases and recipe IDs. Pooled connections, restarted workers, caches, exports and secret lookups never cross boundaries. |
| S03 · Dispatch and quotas | Saturate one tenant's allowance. Another tenant can still start work. Expire a paused worker's lease between the dispatch record and request, and verify replacement dispatch is gated by confirmed process termination or tool-boundary fencing. Verify that an unresolved write is never replayed and that usage counts remain tenant-specific. |
| S04 · Lifecycle operations | Export, restore and delete one tenant's data in a test deployment. Repeat the M4 restore tests for that tenant and confirm isolation of recovery and dispatch from other tenants. Confirm audit evidence and verify that the other tenant's data is unchanged. |

Migrate the private workspace into an explicitly owned tenant and repeat the
live example before admitting a second customer. Use pilot feedback to rank
additional packages, triggers and a run console. None is a dependency for
testing isolation.
