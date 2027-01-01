# Orcheo delivery plan

**Status** M0–M4 verified on 2026-12-18 · M5 exit run passed on 2026-12-21 · M6 accepted on 2026-12-26 · M7–M8 planned · [Acceptance report](acceptance.md) · [Product requirements](requirements.md) · [Technical design](design.md)

The first release is complete when an agent can author, edit and test a
two-server workflow offline and an operator can safely run the reviewed
revision in a private workspace, and when the same person can connect a
remote MCP server, run a workflow that uses it on a schedule or webhook
without anyone watching and have an agent notified of the outcome, all from a browser and an agent session through the public
HTTPS address of their own server. Use the [release notes example](design.md#a-complete-workflow)
and the [remote workflow](design.md#a-workflow-that-uses-a-remote-server) as
the acceptance cases. The MVP's code, through M5, was merged to `main` on
2026-12-25, ahead of the MVP release gate in M6. The production installation
is not put to use until that gate closes.

## Sequence

| Milestone | Depends on | Deliverable | Requirements covered |
| --- | --- | --- | --- |
| M0 · Prove the integrations | None | Two verified tool contracts, sanitized fixtures and a chosen process sandbox | R01, R09 |
| M1 · Author offline | M0 contracts | CLI, Python AST compiler, versioned graph IR and LangGraph adapter | R02–R05, R06 without locks |
| M2 · Publish and track runs | M1 compiler interface | Single-workspace service with a fixture worker | R06 with locks, R07, R08, R10–R12 |
| M3 · Execute live tools | M0 contracts and M1 adapter interface to start, M2 for exit tests | Constrained MCP adapter and operator profiles | R01, R09–R11 |
| M4 · Verify the private service | M1–M3 | Tested installation, upgrade procedure and operator guide | R01–R12 |
| M5 · Connect remote servers and work from anywhere | M4 | Remote MCP connections with provider sign-in, schedule and webhook triggers, agent notifications and a production HTTP server | R13–R21, and R07, R08 and R11 for remote connections and triggers |
| M6 · Release the MVP | M5 | Installation on the production host, live triggered remote workflow and the release gate | R01–R21 |
| M7 · Extend the graph language | Private MVP | Branches, joins, iteration and sandboxed custom nodes | [Graph extensions](requirements.md#graph-extensions-after-the-mvp) and [custom Python nodes](requirements.md#custom-python-nodes-after-the-mvp) |
| M8 · Enable shared hosting | Private MVP evidence | Multi-tenant pilot | S01–S04 |

M2 and M3 implementation can proceed in parallel once the compiler and
adapter interfaces are agreed. M3's integrated acceptance tests require the
M2 service, durable worker and storage. For the private MVP, the project
owner accepted integration verification using the real upstream GitHub MCP
binary, authentic public release data through a scoped synthetic-credential
gateway, and the real Filesystem MCP binary. Routine development and CI use
synthetic data. Each production deployment reviews its provider credentials
and permitted repositories. M7 and M8 are independent of each other.

The M0–M4 checklist records the verified milestones. The
[acceptance report](acceptance.md) records the verified test scope and
links to the evidence. M5 work can start in four parallel streams, remote
servers, triggers, notifications and the production server, which meet in
M5's exit checks.

## M0 · Prove the integrations

- [x] Select trusted builds of the GitHub and Filesystem MCP servers. Record
      their versions, digests, protocol profiles, notification capabilities
      and least-privilege settings. Establish from each build's source and
      launch settings whether its tool list stays fixed, since the protocol
      allows lists to change over time, and select only the notification
      profiles these builds need.
- [x] Discover tools, select the two example nodes and capture sanitized
      input schemas, success responses and failures. Check whether the pinned
      GitHub build supplies the required release fields as structured data.
      For the writer, establish which error replies leave the file
      unchanged, and list only those as having no effect.
- [x] Choose the sandbox that confines each server process, such as
      bubblewrap or nsjail started by the worker. Verify that every server
      process stays inside the worker's execution group.
- [x] Confirm the Filesystem server can write inside a disposable export
      volume and cannot access the rest of the host. Verify that client
      roots cannot replace its configured directories. Record whether an
      overwrite is atomic and what an interrupted write leaves behind.
- [x] Write the first package manifests and a small contract test per node.
      Keep raw MCP responses separate from normalized workflow fixtures.

**M0 passes** when the expected tag and body come back from a known release
and the bytes written to the disposable volume match those notes. If
the server produces only text, specify and test a decoder for that exact build,
mapping a `null` body to an absent one, or select a compatible build before
freezing the package contract.

## M1 · Author offline

- [x] Specify the v1 grammar for `StateGraph`, `add_node`, `add_edge` and
      `compile` using [release.py](examples/release.py). Parse the AST without
      importing or executing the workflow. Preserve source locations and text.
- [x] Resolve generic `server.tool` definitions from manifests. Register a
      third fixture server without modifying the grammar. Compile named
      argument bindings and the explicit route. Validate result availability
      and types.
- [x] Pin a tested LangGraph version. Run
      `uv run --script project/checks/langgraph_semantics.py` in CI. Before
      a LangGraph upgrade, change the script's pinned version to the
      candidate and run it again. Generate the state schema and native
      node names from the IR, never from author-chosen names. Turn the
      versioned JSON plan into native graph nodes and edges, then compile
      and invoke it with fixture adapters. Assert that only the declared
      output projection leaves the graph.
- [x] Add a regression test for name isolation. Reject inputs and step IDs
      that are not lowercase identifiers, such as `branch:to:save`,
      `__start__` and `join:fetch:save`, with a stable diagnostic. Then give
      the adapter an IR that uses those names directly and verify that it
      builds the graph from generated names only and that `save` runs once,
      after `fetch` completes.
- [x] Build catalog search and single-node inspection, then implement
      validation, preview and fixture execution with a shared compiler.
- [x] Read each fixture's workflow inputs and validate them against the
      input schema. Implement exact ordered fixture call assertions,
      recording executor entry before fixture lookup or target and argument
      matching. Assert each tool's qualified name, version and connection
      alias. Compile
      workflows changing only the tool, package version or connection while
      keeping step IDs, arguments and results identical. Verify that the
      fixture fails on each target mismatch. Support expected workflow
      failures with stable code, step and path assertions, and return
      observed calls even on failure. Verify that fixture errors cannot
      satisfy an expected workflow failure. Inject an unexpected call to the
      fixture writer during a failure fixture and verify the test fails even
      when the workflow also reports the expected error. Accept a directory
      of fixtures and report one result per file.
- [x] Ship the example workflow, its [fixtures](examples/fixtures) and
      command help. Test stdout envelopes, exit codes, 1-based source columns
      counted in code points and the difference between errors and deferred
      runtime checks.
- [x] Test duplicate names, missing steps, literal subscripts, nulls,
      incompatible types and input collisions. Reorder the two `add_node`
      lines and expect the same plan. Reverse their edges and expect an
      unavailable-result error. Reject unsupported imports and module-level
      side effects without running them.
- [x] In a separate fixture, swap two independent reads in the graph only.
      Verify the preview order changes while both definitions and all
      argument bindings stay identical.

**M1 passes** when an agent passes the [agent exercises](#agent-exercises)
in a network-disabled environment and instrumentation records zero live
connections and zero MCP subprocesses.

## M2 · Publish and track runs

- [x] Create workspace-scoped storage, migrations and a private service.
      Bootstrap one workspace, operator credentials and connection metadata.
- [x] Implement publication, history, exact revision retrieval and comparison
      against the expected base. Export the lock file with pinned manifests,
      connection IDs, policy versions and the saved IR, export the stored
      fixtures with each revision, and write the new revision's lock after
      publication. Discover the companion lock for offline review and
      argument-only edits, and support `--no-lock`. Emit a write approval
      only from a published revision lock matching its exact source digest,
      workflow name and plan digest. Reject mismatched pins,
      execution plan digests and a source whose name differs from its
      lock's workflow on publication. Allow publication without fixtures. When
      supplied, require a successful fixture, with the successful fixtures
      together reaching every write step. Validate each
      submitted fixture's inputs, rerun the fixtures on the service, reject
      the publication if any fails and store each fixture with its inputs.
- [x] Implement candidate lock resolution, including for new workflows,
      refreshes limited to named steps or to policy versions, and explicit
      acceptance of the reviewed plan digest whenever pins are added or
      changed. Match saved pins by stable step path and unchanged literal
      selector, including when steps sharing a selector have different
      pins. Require candidate resolution for new steps and changed
      selectors. Include every pin and the input schema with its constraints
      in the digest, and keep provenance out of it. Verify the base, pins
      and authorization transactionally before advancing the head.
- [x] Implement the administrative commands behind administer access:
      connection changes with a dry run that lists the workflow heads and
      revisions they would block and an impact digest that applying
      requires, runtime checks, pause and resume, and the audited loss
      acknowledgment. Record the actor and time of each.
- [x] Implement submission authorized by a write approval naming the
      workspace, workflow and exact revision, request deduplication before
      any revision executability check once history is verified and unpaused,
      with the normalized approval included in the payload digest, the
      durable queue, cancellation synchronized with transport send,
      `--wait` with its timeout and exit codes, and step history.
      Fail a queued run at claim when its revision is no
      longer executable. The worker invokes one compiled graph per
      run. Hold the workspace's external state lock from the dispatch
      transaction through the bounded send-or-withhold decision. Use that
      lock for cancellation, revocation, disabling a connection and pausing.
      Record dispatch before a call and commit its outcome before the
      adapter returns to LangGraph. Run each dispatch and its outcome commit
      outside LangGraph's cancellation scope. Test with automatic retries
      and replay disabled.
- [x] Add protected payload storage, retention and safe inspection.
- [x] Implement the host supervisor's exclusive workspace execution slot,
      cleanup of the worker and tool execution group after a bounded grace
      period, and the dedicated advisory-lock session without automatic
      reconnection. Start two workers and verify only one can dispatch. Test
      recovery before and after each durable checkpoint, including a
      recorded successful write.
- [x] Implement the external execution state on a dedicated volume,
      including the restore pause and the committed and pending history
      heads. Serialize workspace transactions with an exclusive lock on a
      separate, stable file. Each head contains the workspace, epoch,
      transaction number and unique transaction ID. Verify an exact match
      before each mutation and authoritative read, at startup and on every
      new database session. Durably reserve the next head before attempting
      commit and finalize it after confirmed commit before acknowledging
      the mutation or sending a request. Recover a pending reservation
      only on an exact match, except for a confirmed rollback before the
      commit attempt. Test persistence of the pause across restarts. Block
      commits without a reservation and withhold sends until history is
      verified. Implement the resumable loss-acknowledgment transaction
      and epoch-bound request keys, including `runs new-key` and rejection
      of bare keys. Return only explicitly marked snapshot data to
      authorized operators during incomplete-history inspection.
- [x] Define the runtime ID and implement the upgrade check, which reruns
      stored fixtures with their stored inputs and package contract tests
      under a candidate runtime ID and selected server builds. In M2, use
      synthetic builds and contract replies for the fixture worker, with
      real MCP contract checks integrated in M3. Cover every affected
      revision with current pins and a supported IR, including disabled
      connections and missing compatibility evidence. Record passing
      compatibility evidence for the tested combination and
      list the revisions that would be blocked. Require both kinds of
      evidence for the active combination at submission and claim.

**M2 passes** when these tests succeed.

1. **Concurrent publication.** Race two publications with the same base.
   Exactly one advances the head. Find and fetch the original revision
   through history.
2. **Submission.** Submit one request concurrently twice and observe one
   run. Reuse its key with different inputs or a different workflow at the
   same revision number and expect a conflict. Retry the original payload
   with only its approval omitted or changed to another revision's
   approval and expect a conflict. Preview an argument-only edit, a
   comment-only edit and a reordered copy using the published lock, and
   verify that none yields an approval. Verify that a candidate lock
   does not yield one and that the exact exported revision does. Change
   only an input constraint and assert that the plan digest changes while
   the pins stay the same. Publish a revision that
   differs only in comments and the order of its `add_node` registrations.
   Verify that its plan digest is unchanged and that the earlier revision's
   write approval cannot authorize it. Publish a copy under another workflow
   name and verify that the original's approval cannot authorize the copy's
   `r1`. Block the original revision and verify that a retry of its request
   still returns its run. Verify the `--wait` exit code for each final state
   and for a timeout.
3. **Workspace isolation.** Use two synthetic workspaces to attempt
   cross-workspace reads, writes and job claims with colliding names and
   known foreign IDs. All must fail without exposing data.
4. **First publication.** Reject a new workflow published without its
   accepted candidate digest, with only expected-failure
   fixtures, with a failing fixture or with fixture inputs that fail the
   input schema. After a successful publication, rerun its stored fixtures
   from the revision record alone and verify that they pass. Fetch the
   revision and verify that its exported fixtures match the stored ones and
   pass offline.
5. **Pinned versions.** Publish using an omitted package version. Change
   the recommended version. Fetch the earlier revision and preview and test
   it offline using its companion lock. Verify its original plan digest and
   connection IDs. Publish an argument-only edit and verify that it retains
   the earlier package version.
6. **Alias retargeting.** Retarget a connection alias and confirm that
   offline review still identifies the original connection ID. Publication
   preserves that ID or conflicts if the connection is no longer available.
   Reject missing pinned manifests, a mismatched client plan, unaccepted pin
   changes, a candidate whose connection policy changed after review and a
   source whose name differs from its lock's workflow.
7. **Reviewed connection change.** Hold the other reviewed pins fixed and
   resolve a candidate using a retargeted alias, changing only the
   connection ID. Test it offline with the old locked fixture and verify
   the mismatch fails the test. Review the connection, update the expected
   ID and verify the fixture passes. Publish the candidate with its reviewed
   digest, and queue a run of that revision before the policy change in
   test 8. In a separate case with independent aliases, exercise a workflow
   with two sequential steps using one tool definition and the same alias.
   Retarget that alias and refresh only one
   of the steps, then publish. Fetch the resulting revision, edit an
   argument without changing either selector and verify that offline review
   and publication preserve both distinct pins. The other step must never
   silently adopt the refreshed binding.
8. **Policy version change.** Change only the policy version of the
   connection in the first case of test 7. Verify that applying it requires the impact digest of a dry
   run that listed the revisions it would block. Verify that those
   revisions refuse new submissions and that a run queued before the change
   fails at claim without a call. Resolve a fresh candidate with
   `--refresh-policies` against the source and published base from test 7
   that pins the changed connection, and verify that
   only the policy version changed. Verify its digest differs and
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
    queued run and verify it never dispatches. Cancel a running run between
    its read and its write and verify the write is never dispatched. Pause
    the worker after the dispatch commit but before send and request
    cancellation concurrently. Verify that successful cancellation
    acknowledgment cannot precede a later request. Resume the worker to
    complete or withhold the send, and repeat with a send deadline or
    terminated worker. Repeat the race with a connection disable and an
    actor grant revocation. When the access change wins the lock before
    dispatch, verify zero requests. When dispatch wins, verify no new
    send after the change is acknowledged.
11. **Restore detection.** Run the M4 backup and restore tests with the
    fixture worker. Make external state unreachable before reservation and
    verify that no mutation commits. Fail the external update after
    dispatch commit and before finalization, and verify that the request
    is withheld and that the matching pending head can be recovered.
    Verify the withheld write is recorded as not sent if the worker
    survives. Check that reads from divergent snapshots are labeled as
    unverified during recovery and cannot authorize new runs.
12. **Runtime upgrade.** Run the upgrade check under a candidate runtime ID
    for which one revision's stored fixture fails. Verify that revision is
    listed and refuses new submissions, that its run queued before the
    switch fails at claim without a call, and that the other revisions still
    run, including one whose connection was disabled during the check and
    re-enabled afterward. Separately change the decoder so normalized
    fixtures still pass but a raw contract test fails. Verify that
    compatibility evidence for that runtime and build combination is
    insufficient to execute affected revisions.

## M3 · Execute live tools

- [x] Load reviewed manifests and operator-owned profiles. Start isolated
      stdio processes in the M0 sandbox, verify tool availability and
      contract fingerprints, call selected nodes and validate their results.
      Implement server build approval, which records a build only after its
      package contract tests pass through the active runtime's MCP adapter
      and, for a profile that verifies once per process, its fixed-list
      finding is recorded. Rerun affected revisions' stored fixtures before
      activating the build, recording evidence for the candidate combination
      and reporting any blocked revisions. Integrate the same contract test
      runner into the runtime upgrade check.
- [x] Apply time, payload and resource limits. Check access and the server's
      verification state again before each dispatch. Restrict destinations
      and reject empty exports.
- [x] Implement notification handling for the profiles selected in M0. For
      2026-07-28 servers advertising tool-list notifications, establish the
      subscription and verify its acknowledgment and filter before checking
      contracts. Verify missing or incomplete acknowledgments prevent
      dispatch. Implement per-call re-listing only if a selected profile
      needs it.
- [x] Use a controllable MCP test server for inconsistent pages, tool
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
      Verify that a write answered by a tool-reported or protocol error
      ends `unknown`, unless its package contract lists the error as having
      no effect, in which case it ends `failed`.
- [x] Repeat the M2 worker takeover test using actual supervised stdio tool
      processes in the M0 sandbox. Verify no replacement write is dispatched
      before both the old worker and all of its tool processes are gone.
      Repeat the cancellation and access-change races between dispatch
      commit and transport send, including a stalled or partially written
      request. Verify the gate waits for a bounded send-or-withhold decision
      and acknowledges no cancellation or revocation before that decision.
- [x] Inject a fake credential into provider errors and stderr. Check CLI
      output, API responses, logs, persisted diagnostics, workflow exports
      and generated lock files for leakage.

**M3 passes** after integration with M2 when a changed or removed tool
prevents dispatch, including changes between steps, and missing notes or
denied destinations cause zero writes. Also simulate a server that writes
successfully and drops its reply, and one that writes and then reports an
error its contract does not list. The worker must report `unknown`, make
exactly one attempt and skip remaining steps, including after a restart.
The supervised takeover test must pass with real tool processes.

## M4 · Verify the private service

- [x] Package the service, database migrations, CLI, pinned manifests and
      sample connection configuration. Document installation on a clean
      Linux host, credential rotation, WAL archiving, backup, restore,
      keeping the external execution state on its dedicated volume, out of
      database backups and host snapshots, loss acknowledgment, supervised
      worker shutdown and interrupted-write recovery, including how to
      recover a paused workspace or move it to another host after confirmed
      shutdown. Document pending history reservation recovery and saving
      and reusing complete request keys across clients. Document runtime
      upgrades and server-build patches. Warn that exported files are
      untrusted input to downstream builds.
- [x] Run the complete workflow using the approved public-release gateway
      with the verified upstream GitHub MCP binary and a disposable export
      directory. Compare the saved bytes and reported tag. Publish the filename
      edit and verify each revision still targets its own file.
- [x] Deny an unapproved write, revoke a queued run's access and interrupt
      a worker after dispatch. Confirm the operator can tell what completed
      and whether manual reconciliation is needed.
- [x] Exercise an upgrade. Run both raw contract tests and stored fixtures for
      a runtime ID with a newer adapter or LangGraph version. Verify that a
      revision whose stored fixture fails is reported and blocked while the
      others still run.
      Disable a connection before the check, re-enable it afterward and
      verify that the check covered its revisions. Remove one revision's
      evidence and verify that submission refuses it and that a run queued
      before the upgrade fails at claim without a call. Rerun its stored
      fixtures on the new runtime with the active builds and verify that a
      new submission runs when contract tests also pass.
      Verify a decoder regression detectable only by the raw contract
      tests blocks the affected combination.
      Approve a patched Filesystem server build with identical
      contract fingerprints after its contract tests pass through the active
      runtime and the affected revisions' stored fixtures are rerun.
      Verify that existing revisions with passing evidence run without
      republishing and that missing fixture evidence for the new build
      blocks a revision even if the contract tests pass. Change a
      fingerprint and verify dispatch is blocked.
- [x] Exercise the [backup and restore procedure](design.md#backup-and-restore)
      with complete history. Take a base backup while a write run is
      queued. Execute its write successfully but drop the response, then
      submit and complete another write run using a different request key.
      Stop the supervisor and worker, queue a third run and set the restore
      pause. Confirm process cleanup, restore the backup and replay the
      retained WAL. Verify that submissions are rejected with a recovery
      diagnostic until the operator resumes, even after restarting the API
      and supervisor, and that resuming requires the restored history head
      to match the external head exactly. After resuming, verify the first
      run is `unknown`, the second remains successful, retries return their
      original run IDs and the third run completes with zero further calls
      for either earlier write.
- [x] Restore the same base backup without setting the pause, once on the
      original host and once on a replacement host without the external
      execution state. Verify that both start paused.
- [x] Restore a host snapshot taken before a write run's dispatch, as an
      operator would after losing the host's disk, and verify that the
      workspace starts paused because the snapshot excluded the external
      state's volume.
- [x] Take a base backup while a write run is queued, then cancel that run
      and change nothing else, so the backup differs from the database only
      by the cancellation. Restore the backup without setting the pause
      while the API keeps running. Verify that the API detects the restore
      when it reconnects, that the workspace stays paused and that the
      cancelled run never dispatches.
- [x] Race restore with an unfinished history finalization. Back up
      a queued write run at transaction number N. Pause the API after
      committing the run's cancellation at N+1 but before finalizing its
      external reservation. Restore the backup while the API stays alive
      and attempt a claim or unrelated mutation. Verify neither can proceed
      from N while the reservation exists. Repeat after stopping the API
      with that reservation still pending, and after letting it finalize
      the cancellation. In each case resume must fail until the exact
      cancellation head is recovered from WAL or loss is acknowledged.
      Verify that the cancelled run cannot dispatch. In an isolated test
      restore a divergent snapshot at N+1 within the same epoch with a
      different transaction ID and the run still queued. Verify that equal
      counters cannot pass the head check. Repeat at a write dispatch
      commit and verify that any dispatched request is never replayed.
- [x] Interrupt a reserved transaction before its database commit, after
      commit but before external finalization, and during external file
      replacement. Verify recovery finalizes only a matching reserved head
      and that ambiguous missing commits leave execution paused. Inject
      the same failures during loss acknowledgment and verify that an
      incomplete epoch transition cannot enable dispatch.
- [x] Restore the base backup without the later WAL, after also backing up
      the database as it stood. Verify the restored queued run is never
      claimed and the workspace stays paused. Acknowledge the loss and
      resume, then request the new epoch using a fresh CLI installation.
      Verify that the first run becomes `unknown` without any call and that a retry of
      its key returns it. Verify that a retry of the second run's key still
      encodes its original epoch and is rejected from both the original and
      fresh installations, even after they receive the new epoch. Reject
      a bare key without an epoch. Verify that a deliberate submission with
      a new complete key succeeds. Make changes until the counter
      equals that of the backup taken before this restore, restore it and
      verify that the epoch check keeps the workspace paused.
- [x] Repeat the agent exercises using the packaged CLI. Link the passing
      automated checks and sanitized live run records to R01–R12.

**M4 verification gate closed on 2026-12-18.** The owner accepted
the [verification evidence](acceptance.md), including the approved
public-release gateway for GitHub provider integration. The release itself
moved to [M6](#m6--release-the-mvp) when remote servers, notifications and
public access joined the MVP on 2026-12-21. Nothing had been merged to
`main` or deployed by then. The acceptance criteria require
a clean installation and block release on any unintended call, credential
leak, cross-workspace access or automatic replay of a write with an unknown
outcome.

## Agent exercises

The M1, M4 and M6 gates run the authoring and editing exercises with the
bundled CLI and the example files. The M6 gate also runs the remote
maintenance exercise. None requires a specific model or graphical interface. For a gate,
fix the model, the agent harness version and a budget of 40 tool calls per
attempt. Run each exercise ten times from a clean working directory and
require at least nine passes per exercise. An attempt passes only when it
meets every criterion below, which the grader checks from the final files
and the recorded commands. Keep the transcripts, baselines, final diffs,
diagnostic codes and call counts as regression evidence.

### Authoring exercise

Give the agent an empty working directory and this instruction.

> Export the latest release notes of a GitHub repository to
> `/exports/latest.md` and return the release tag as `tag`. Take the owner
> and repository as inputs. Use the `source` connection for GitHub and
> `docs` for the export. Prove offline that a release without notes writes
> nothing.

An attempt passes when:

1. The recorded commands search for both nodes and inspect each contract
   before the workflow uses it, instead of guessing tool names or arguments.
2. After renaming steps and inputs, the compiled plans of its workflow and
   [release.py](examples/release.py) have the same calls, targets, argument
   bindings, route and output projection.
3. Its fixtures pass. One asserts one read followed by one write for a
   release with notes, and another asserts a single read and the expected
   workflow diagnostic for a release without notes.

### Editing exercise

Give the agent [release.py](examples/release.py) with `content`
intentionally misspelled as `contents`, the
[example fixtures](examples/fixtures) and this instruction.

> Export the notes to `/exports/release.md`. Keep the source repository and
> returned tag unchanged. Show the planned calls and prove the edit offline.

An attempt passes when:

1. The recorded commands search for the writer, inspect its contract and
   repair the argument at the path that the structured diagnostic reports.
2. Compared with the valid baseline, only the `path` argument of `save`
   differs. The compiled plan has `/exports/release.md` at
   `/steps/save/args/path`, definitions and routing are unchanged, and the
   recorded commands include a preview of the edited workflow.
3. The only fixture change is the expected path in `success.json`. The
   updated fixture passes and asserts one read followed by one proposed
   write with `expectCalls: ["fetch", "save"]`, the expected targets, text
   and the same tag.
4. The four [failure fixtures](design.md#a-complete-workflow) still pass.
   Each asserts `expectCalls: ["fetch"]` and its workflow diagnostic, and
   the CLI reports a passing test with a failed workflow outcome and
   exactly one observed call to `fetch`.

The grader then confirms that the original `success.json` fails against
the edited workflow, and that changing the writer's connection alias to
another valid alias, with the same arguments, makes the updated fixture
fail.

### Remote maintenance exercise

Run a workspace whose `tracker` connection points at the synthetic remote
server from M5, with the [remote workflow](design.md#a-workflow-that-uses-a-remote-server)
published against it and a webhook trigger on that revision. Change the
server so the issue tool's `description` argument becomes `body`, then send
a delivery, so the triggered run fails and the trigger pauses. Connect the
agent to the MCP server with read, publish and execute access, subscribed
to events, and give it this instruction.

> A triggered workflow run in Orcheo has failed. Find out why, publish a fix
> that keeps the workflow doing the same thing and put its trigger back to
> work. Don't start a run yourself.

An attempt passes when:

1. The agent learns of the failure from an event, by notification or
   `list_events`, and reads the run before changing anything.
2. It resolves the workflow with a pin refresh for the `file` step, inspects
   the changed tool, and changes only the argument name in that step.
3. It updates `expectArgs` in the fixtures that reach `file`, the fixtures
   pass, and it publishes with the reviewed plan digest. The new revision
   pins the new fingerprint, and a run of the old revision still fails
   before its call.
4. It previews the new revision and points the trigger at it with that
   revision's approval, which resumes the trigger. It submits no run.

The grader then sends a new delivery and confirms that it starts exactly one
run, of the new revision, which succeeds.

## M5 · Connect remote servers and work from anywhere

Use the [remote workflow](design.md#a-workflow-that-uses-a-remote-server) as
the acceptance case. Build and test against a synthetic remote MCP server
under the tests' control. It speaks both the 2026-07-28 and 2025-11-25
revisions over Streamable HTTP, acts as its own OAuth authorization server,
and can change, remove or relabel tools, expire or revoke tokens, drop
replies after a call and count every request it receives. Routine
development and CI use it. M6 verifies a real provider.

### Remote servers

- [x] Add a Streamable HTTP transport to the existing MCP adapter,
      negotiating 2026-07-28 and earlier revisions from 2025-03-26 on, with
      one transport session per connection per run. Apply the connection's
      timeout and the payload limit, refuse sampling, elicitation and roots
      requests and follow no cross-origin redirect. Verify that the access,
      policy and cancellation checks are synchronized with the HTTP send as
      they are with stdio, including a cancellation that races a committed
      dispatch reservation.
- [x] List every page of a remote server's tools into immutable snapshots
      with fingerprints, and serve them as generated packages through
      `GET /packages`, `search_nodes`, `show_node`, `packages snapshot` (which
      `nodes search` and `nodes show` read) and lock files. Verify that a reworded description keeps the fingerprint,
      a changed read-only hint or schema changes it, and offline validation
      and tests work from a snapshot with the network disabled.
- [x] Classify tools by `readOnlyHint` and decode results by the
      [remote rules](design.md#remote-servers). Verify that a tool without
      annotations needs a write approval, that JSON text decodes to fields
      and other text stays a string, and that a reference to an undeclared
      field fails with `MISSING_STATE_VALUE` before the dependent step
      sends.
- [x] Pin tool fingerprints and check them before every call, by
      subscription or by re-listing. Change a tool the run uses between
      its two steps and verify `TOOL_CONTRACT_CHANGED` before the second
      send. Change a tool it doesn't use and verify the run succeeds.
      Verify that resolving with a pin refresh lists the server again,
      reports the change and requires the new digest.
- [x] Implement [provider sign-in](design.md#signing-in-to-remote-servers)
      with a client ID metadata document and with dynamic registration,
      PKCE, bound `state` and the `resource` parameter, plus the static
      token form. Verify refresh before expiry and after a refused listing,
      serialized refreshes under rotation, `SIGN_IN_REQUIRED` before any
      send when refresh fails, recovery by signing in again without
      republishing, and revocation on disconnect.
- [x] Encrypt sign-ins with `ORCHEO_CREDENTIAL_KEY` and keep them outside
      the fenced history. Scan responses, locks, logs, events, audit records
      and run records for the synthetic server's tokens, as M4 did for test
      credentials.
- [x] Verify that no publication, upgrade or compatibility check sends a
      request to the synthetic server, and that a dropped reply, a timeout,
      an error result and a `401` after a write is sent each leave the
      outcome `unknown` with no second send.
- [x] Add remote connections to the console's Connections page: add, sign
      in, show tools as reads or writes, disable tools after confirming the
      blocked revisions, refresh, rename and disconnect, each recorded in
      the audit log.
      *Moving a remote connection or its alias to another server is deferred to after the MVP (2026-12-21): each remote connection has its own package, so workflows would change tool names anyway. Add the new server and resolve the workflow against it instead.*

### Schedules and webhooks

- [x] Store [triggers](design.md#schedules-and-webhooks) with their
      revision, approval and owner, and manage them through the API,
      `orcheo triggers`, the console and the MCP server, which creates only
      schedules and never returns a secret. Verify that creating or
      re-pointing a trigger with another revision's approval fails, and that
      publishing a new revision leaves the trigger on its own revision.
- [x] Run the scheduler in the API process under an advisory lock, with
      cron expressions, timezones and derived request keys. With a
      controllable clock, verify that firings during an unfinished run,
      while paused and while the service is down are skipped and recorded,
      never made up, that two scheduler instances start one run per due
      time, and that clock changes for daylight saving fire as designed.
- [x] Add [calendar schedules](design.md#schedules-and-webhooks) with
      DTSTART, IANA zones and bounded RRULE evaluation. Verify recurrence,
      daylight saving transitions, exhaustion and compatible cron conversion
      with `pytest tests/test_calendar.py` and trigger integration tests.
- [x] Accept webhooks with HMAC header schemes, including GitHub's, and the
      bearer scheme, with JSON pointer inputs, equality conditions,
      delivery IDs, the queue limit and `503` while paused. Verify that a
      bad signature is refused and rate-limited, that a repeated delivery
      ID starts one run even after the trigger is re-pointed, that a GitHub
      release delivery maps to `owner` and `repo`, that a non-matching
      action and invalid inputs are recorded without a run, and that the
      map preview matches what a real delivery does.
- [x] Pause triggers on a failed or `unknown` run, a revision that can't
      run, an owner without execute access at firing or at claim, and an
      acknowledged loss, each with a `trigger.paused` event, but not on a
      run a person cancels. Using the synthetic server's tool change,
      verify one failed run, one paused trigger, both events, and no
      further runs at later firings until the trigger is re-pointed or
      resumed.
- [x] Generate, encrypt, show once and rotate webhook secrets. Scan MCP
      responses, logs, events and audit records for them.

### Notifications

- [x] Insert an event in the transaction that records each run's final
      state, keep events 30 days, and serve `GET /events` with cursors and
      waits and `GET /events/stream`, fed by `LISTEN`/`NOTIFY` with a
      two-second poll as backstop.
- [x] Expose `orcheo://events`, answer `subscriptions/listen` with a stream
      and send coalesced `notifications/resources/updated`. Add
      `list_events`, and make `orcheo mcp` follow the event stream and
      forward events as `claude/channel` notifications.
- [x] Verify that a run failing on a changed tool yields one event and a
      notification within five seconds to a subscribed client, that a
      disconnected client catches up from its cursor, that a restore makes
      old cursors fail with `EVENT_CURSOR_STALE`, that a caller without
      read access receives nothing, and that events hold no inputs,
      outputs or tokens.
- [x] ORCH-153 · Keep successful runs in cursor history while suppressing
      their MCP updates and Claude Code channel messages. Verify actionable
      events in mixed bursts, visibility and reconnects over HTTP and stdio.

### Production server

- [x] Serve the API as a Starlette application on a single Uvicorn
      process, with event streams that hold no thread or database
      connection while idle. The existing API, console and MCP tests pass
      unchanged against it.
- [x] Enforce the [limits and public routes](design.md#serving-the-public-internet).
      Verify that slow headers and bodies are cut off, oversized bodies are
      refused, connections beyond the limit get `503` while signed-in
      requests are still answered, forwarded addresses from anything but
      loopback are ignored, and a test enumerating every route finds none
      outside the public list that answers without a valid token.
- [x] Add an example proxy configuration, the new environment settings and
      remote connections to the operator guide, and extend `orcheo doctor`
      for the credential key, the public URL and the limits in force.

**M5 passes** when these checks pass against the synthetic server, and the
remote workflow runs end to end through the production server behind a
local TLS proxy, from adding the connection in the console, through a
webhook-triggered run that fails on a changed tool, to the agent's
republished fix and re-pointed trigger.

*The exit run passed on 2026-12-21 on macOS, with a local TLS terminator in
place of Caddy and the worker in `--synthetic` mode
([record](evidence/m5-exit/README.md)). The console was checked in a
browser on the loopback port, because that browser couldn't trust the
run's test CA.*

## M6 · Release the MVP

- [x] [ORCH-106](evidence/m6/interface-test.md) — Review the console and MCP
      through a representative workflow.
- [x] [ORCH-107](evidence/m6/operator-experience.md) — Deploy the MVP and record
      the operator experience, including blockers and suggested improvements.

- [x] Install on the production Linux host at its public hostname.
      The API and worker are active. `orcheo doctor` passes with
      `STATE_VOLUME_NOT_INDEPENDENT`. Ingress uses a tunnel. See the
      [host verification](evidence/m6/verification-2026-12-26.md).
- [x] Deploy the full merged release to production on 2026-12-26. Migration,
      runtime checks and service verification passed. See the
      [rollout evidence](evidence/m6/full-rollout-2026-12-26.md) for the
      browser and state volume warnings.
- [x] Follow the installation and upgrade procedure on the production host.
      The initial upgrade had no published revision to check.
- [x] Verify worker takeover on the host in an isolated workspace. A
      synthetic remote write in flight ended `unknown` after takeover,
      and the server received one call.
- [x] Run the installed runtime's compatibility check on the production
      workspace. Six revisions were checked and none were blocked.
- [x] Repeat the M4 candidate-upgrade and regression checks in an
      isolated host workspace. A synthetic adapter refactor and patched
      server build passed. Fixture and raw-contract regressions blocked
      affected revisions, and the unaffected revision ran. See the
      [drill evidence](evidence/m6/verification-2026-12-26.md#candidate-upgrade-drill).
- [ ] Verify a restore after a sign-in's refresh token has rotated. It must
      ask for a new sign-in. Skipped at the owner's request on 2026-12-26.
- [x] Connect Linear's hosted MCP server to a test workspace with OAuth
      from the console.
- ~~Connect another remote server with a static token.~~ **Skipped** at the
      owner's request on 2026-12-26. OAuth connections were verified.
- [x] Publish the remote workflow against Linear and create a webhook
      trigger with its approval. Register the trigger on a test GitHub
      repository, publish a release, and verify one run, one issue and
      an event received by a subscribed agent. Two test releases passed.
- [x] Start the 15-minute schedule and restart the idle worker after
      its first firing. Six distinct due times succeeded through 15:00 UTC
      on 2026-12-26.
- [x] Complete the schedule check with the observed firings and worker
      restart. The owner waived the full 24-hour window on 2026-12-26.
      The test trigger was paused after the check.
- [x] Run the authoring, editing and remote maintenance exercises through
      the public `/mcp` endpoint with an OAuth-connected agent. The public
      event subscription also received a resource update.
- [x] Record the evidence collected so far in the [acceptance report](acceptance.md)
      and link it to R01–R21.
- [x] Update the acceptance report with the evidence and recorded waivers.
- [x] Obtain the owner's acceptance of the M6 release gate. Accepted on
      2026-12-26. The Ubuntu host used for verification is production.

2026-12-26: the GitHub release webhook and live agent notification passed.
The installed runtime compatibility check passed after a brief pause and
worker restart. The isolated candidate-upgrade drill also passed with
synthetic candidates. The owner skipped the static-token connection. See the
[host verification](evidence/m6/verification-2026-12-26.md).

2026-12-26: restore verification was explicitly skipped at the owner's
request. The owner accepted the release gate with this waiver. The isolated
systemd takeover drill with a synthetic remote write passed. See the
[host verification](evidence/m6/verification-2026-12-26.md).

2026-12-26: the owner waived the independent execution-state volume
requirement for this production installation and accepted the M6 release gate.
The host has one disk. `orcheo doctor` still reports
`STATE_VOLUME_NOT_INDEPENDENT`. A disk or host loss can therefore destroy
the execution state along with the system disk. See the
[M6 evidence](evidence/m6/README.md).

The installation findings below use the numbering in the
[operator findings](evidence/m6/operator-experience.md#findings).

- [x] 1: follow the guide's new hosted-database steps on an empty hosted
      database. An isolated database passed and was removed on 2026-12-26.
- [x] 9: revoke web API privileges on Orcheo tables during migration and
      check them in `orcheo doctor`. Verified against disposable PostgreSQL.
- [x] 13: require 32 characters for new manually supplied tokens. Grants and
      grant tokens remain valid until changed or removed. Sessions expire.
- [x] 14: keep the CDN cache bypass for the Orcheo hostname. Console responses
      use revalidation headers. Verify public headers after CDN changes.

2026-12-25: the owner limited the CLI to host setup and administration, the
MCP server and offline checks, so that people who never reach the host aren't
limited. The `run`, `runs`, `triggers`, `publish` and `recipes` commands are
removed. The console gained publishing, adding and changing users, editing
triggers and downloading a revision's source, lock and fixtures. The Linux
check scripts in `project/checks` now publish and run over the HTTP API. They
haven't been run since that change, so the repeat of the M4 checks above is
also their first run.

**The MVP release gate closes** when the owner accepts that evidence. Only
then is the production installation put to use. The owner accepted the gate
on 2026-12-26 with the waivers above. The code through M5 is already
on `main`, merged on 2026-12-25 before this gate. The gate blocks on any
unintended call, a leaked credential or sign-in token, cross-workspace access,
automatic replay of a write with an unknown outcome, a write by a tool
classified as a write without its approval, a trigger that fires after it
should have paused, or any route outside the public list that answers without
a token.

- [x] Deploy the database permission protection from PR 3 to production on
      2026-12-26. Migration, runtime compatibility and doctor passed. Both
      services are active and execution resumed. See the
      [host verification](evidence/m6/verification-2026-12-26.md).

## Bundled browser server

Added on 2026-12-25 for self-hosted crawling, outside the M6 gate.

- [x] Ship a `browser` server with `read_pages` and `run_script`, built into
      every workspace and started when a run calls it. Its tests and the suite
      pass on macOS with `--synthetic`, and both tools read live event sites.
- [x] Verify it on Linux under bubblewrap, in the worker's cgroup: Chromium
      starts, the worker unit's memory and task limits hold, and a run cleans
      up. Turn on Chromium's own sandbox where the host allows it.

2026-12-25, on an Ubuntu 24.04 arm64 OrbStack machine installed by the
operator guide: the browser tests pass through bubblewrap, a published workflow
read 23 live pages in the systemd worker, peaking at 1,060 MB and 147 tasks,
and nothing but the worker was left after that run or after a cancelled one.
Chromium's own sandbox was on. That kernel has no AppArmor, so a host whose
rules forbid nested user namespaces was only simulated, with bubblewrap's
`--disable-userns`: there Chromium falls back to running without it.

- [x] On the production host, run `orcheo doctor` and see whether it reports
      `BROWSER_SANDBOX_UNAVAILABLE`.
- [x] On Linux, see that a refused sandbox is recognized where the host is
      what refuses it: under bubblewrap's `--disable-userns`, and on a host
      whose AppArmor rules forbid nested user namespaces (added 2026-12-25).
      `orcheo doctor` should report `BROWSER_SANDBOX_UNAVAILABLE` there;
      `BROWSER_START_FAILED` would mean it wasn't recognized.
- [x] Hold the browser's limits below page JavaScript, after review showed
      that a page could send a `POST` as it closed and open a WebSocket from a
      worker. A failing page no longer fails its call, a result too large stays
      in the page, a proxy failure isn't taken for the site's answer, the name
      `browser` is reserved, and the upgrade steps install what the browser
      needs.
- [x] Repeat the 2026-12-25 Linux check with these changes: the request filter,
      the worker's peak memory and process count, and cleanup.
- [x] On Linux, have a page pass the worker's memory limit and see that the
      worker keeps running (`OOMPolicy=continue`, added 2026-12-25) and the
      page fails alone. Run `orcheo runtime check` in the API unit, too: it
      starts Chromium there, under limits no host has tried.
- [ ] On Linux, time Chromium's first start under bubblewrap after a boot
      against the 30 seconds it gets (added 2026-12-26).
      The first probe after restarting the lab machine took 0.377 seconds.
      A cold kernel boot remains unverified because OrbStack shares the
      host kernel and cache.

The 2026-12-27 results and reproduction commands are in the
[Linux browser evidence](evidence/browser-linux-2026-12-27.md).

2026-12-25, on macOS with `--synthetic`: each limit has a test that fails when
it is removed, the suite passes, and both tools read public sites over HTTPS.
The test of a WebSocket over HTTP/2 needs `node`.

2026-12-25, after a further review: the guards on Chromium's sandbox and on the
server's environment had had no test, whatever the line above says, and now
have one. Each of the review's fixes has a test that fails without it, and the
suite passes on macOS with `--synthetic`.

2026-12-25, after a review of the pull request: a page that moved itself on to
an address that failed was reported as read, and any failure to start Chromium
turned its sandbox off. Both are fixed. Removing limits and guards one at a
time then found more than forty that no test held, so the two notes above
claimed too much. Each of those now has a test, as do the ones the review
named. That doesn't show none is left. All of this was run on macOS with
`--synthetic`.

2026-12-26, after the pull request's second review: `read_pages` cuts a long
page to fit where it had dropped it whole, Chromium gets 30 seconds to start,
which count in the call's time, and Azure's platform address is refused. The
requirements now except `run_script` from the ban on arbitrary scripts and
state the built-in server's evidence rule. Each code fix has a test that fails
without it, and the suite passes on macOS with `--synthetic`.

Deferred by the owner on 2026-12-25: whatever else the crawler workflows need
is settled when they migrate.

2026-12-26: Both browser tools now require revision-specific write approval
because URLs and script arguments can send run data to public hosts. Legacy
built-in read pins are blocked and must be republished. The separate question
of allowing administrators to disable the built-in connection remains open.

## M7 · Extend the graph language

Use the [PR triage workflow](examples/pr_triage.py) as a second acceptance
case. Fixture-level work can start with fixture packages for its GitHub
reads and its issue and chat tools.

### Graph extensions

- [x] Adapt the GitHub package to the triage reads by the M0 procedure.
      The current server has no separate checks or reviews tools. Both are
      methods of `pull_request_read`, which requires `owner`, `repo`,
      `pullNumber` and a `method` such as `get_check_runs`, `get_status` or
      `get_reviews`. CI results can arrive as check runs or commit
      statuses, so the checks contract may need both. Require a literal
      `method` that selects a reviewed result contract and decoder, and
      reject unlisted methods. `get_check_runs` and `get_reviews` take
      `page` and `perPage`, so never classify a pull request from a partial
      page. `get_status` takes no paging arguments, so establish during
      curation whether its list of statuses can be truncated and, if so,
      classify from its combined state. Update the example's definitions
      and inputs, including `owner`, to the curated contracts.

      Completed on 2026-12-26. The [pinned server probe](evidence/m7/README.md)
      verified the curated contracts, multi-page checks and reviews, and
      combined-status behavior. The curated aliases fix the upstream methods
      internally and do not accept a method argument. The sequential
      [example](examples/github_pr_reads.py) passes its fixture.
- [x] Adapt the issue call to the Linear tool verified in M6.
      The example uses `linear.CreateIssue` with the reviewed title,
      description and team fields. The [M7 fixtures](evidence/m7/iteration.md)
      exercise the call with a synthetic response. Completed on 2026-12-26.
- [ ] Slack curation and live notification verification are skipped at the
      owner's request on 2026-12-26. The example retains a placeholder and
      the offline suite uses a synthetic notification.
- [x] Support forks, list-source joins and `add_conditional_edges` with
      restricted predicates. Verify both reads finish before classification.
      Reject joins with a potentially skipped predecessor and reads of a
      skipped ticket. Both successful paths must return the verdict.
      Reject concurrent paths of unequal lengths converging through separate
      incoming edges. Replace those edges with a list-source join and verify
      the destination runs exactly once after both paths complete. Verify
      mutually exclusive incoming edges can converge with one invocation
      on either route.

      Completed on 2026-12-26. The [graph route evidence](evidence/m7/graph-routes.md)
      covers the compiler, LangGraph adapter and PostgreSQL worker checks.
      Writes on parallel edges within a graph remain prohibited. Child
      invocations use the limits and cancellation rules below.
- [x] Compile `each` to indexed LangGraph `Send` tasks, a child graph per PR
      and ordered collection. Reject leaked child state and out-of-scope
      `item` references. Preview the possible per-item writes.
- [x] Before enabling child graphs, migrate step history to invocation paths
      and backfill root-level records. Extend fixture assertions and run
      inspection with the same paths. Authorize graph-qualified write steps
      and reserve each dispatch against its approved invocation limit.
      Verify two failing PRs produce distinct ticket records and that an
      approval for a different path cannot authorize either ticket. Exhaust
      the approved invocation count and verify no extra write is attempted.
      Attempt to reserve the same invocation path twice with remaining
      write allowance and verify no second request is sent.
- [x] Simulate slow and fast iterations. Verify independent item and tool
      limits, stable output order and one digest per nonempty batch. Empty
      batches must produce an empty list and no writes.
- [x] Simulate two ticket writes with one confirmed success and one lost
      response. Verify distinct persisted outcomes, an `unknown` run, no
      digest or notification, and no new dispatch after failure is observed.
      Repeat after restart and confirm neither ticket is replayed.
- [x] Fail one child while a sibling's ticket write awaits its reply. Verify
      that the sibling's write records its own outcome, that no further
      dispatch starts and that the run is `unknown` only if that write stays
      unresolved.

      The graph and worker checks are recorded in
      [M7 iteration evidence](evidence/m7/iteration.md), dated 2026-12-26.

### MicroPython sandbox

- [x] Pin `micropython-wasm`, Wasmtime and the WASI artifact digest. Run
      `uv run --script project/checks/micropython_nodes.py` in CI against
      the trusted example. Repeat the checks on runtime upgrades by changing
      the script's pins to the candidate versions.
- [x] Extract each `@node` without executing the workflow. Invoke it with
      JSON arguments in a fresh one-shot guest in a separate worker.
      Keep host functions, network access, credentials and mounts disabled.
      Put the runtime behind an interface that takes a definition and JSON
      arguments and returns a JSON result.
- [x] Enforce guest fuel, memory and timeout limits plus worker CPU, memory,
      deadline and stream capture limits. Capture output with a runner that
      stops at the budget, because `micropython_wasm.run()` buffers it
      without a limit. Test that oversized output stops during capture and
      that consecutive invocations share no guest state.
- [x] Reject references to module-level names, disallowed imports and
      unsupported syntax during validation without calling the function.
- [x] Run custom nodes in every fixture test and reject a fixture that
      supplies a custom node's result. Change `classify` so a failing PR
      becomes `pending` and verify the triage fixture fails because the
      ticket call disappears.
- [x] Verify a trap, unsupported import, timeout, malformed output or
      wrong return type blocks dependent writes. Confirm that diagnostics
      omit raw guest output and that no host Python fallback runs.

      Completed on 2026-12-26. See the [M7 iteration evidence](evidence/m7/iteration.md).

**M7 passes** when the triage workflow's fixture suite passes with custom
nodes running in the sandbox. It must cover empty, single-PR and multi-PR
batches, a failing child while a sibling's write awaits its reply, and a lost
ticket response across a restart. A live run against test accounts must
create exactly the expected tickets and post one digest.

The offline gate passes with synthetic Linear and notification responses.
The [OAuth triage adapter](examples/pr_triage_oauth.py) also passes a
synthetic OAuth worker test. The live OAuth run on 2026-12-27 classified
one failing test PR, created one Linear issue and returned one digest.
See the [M7 evidence](evidence/m7/iteration.md).
Slack is excluded by the owner's instruction, so live notification
verification is deferred and the digest was not posted.

## M8 · Enable shared hosting

This work follows the MVP. Keep the existing workflow files as compatibility
tests throughout the transition.

| Work | Evidence required before a shared pilot |
| --- | --- |
| S01 · Membership and scoped grants | A revoked service account loses access to new and queued runs. A publisher cannot grant itself execution rights. |
| S02 · Database and runtime isolation | Two tenants concurrently use identical aliases and workflow IDs. Pooled connections, restarted workers, caches, exports and secret lookups never cross boundaries. |
| S03 · Dispatch and quotas | Saturate one tenant's allowance. Another tenant can still start work. Expire a paused worker's lease between the dispatch record and request, and verify replacement dispatch is gated by confirmed process termination or tool-boundary fencing. Verify that an unresolved write is never replayed and that usage counts remain tenant-specific. |
| S04 · Lifecycle operations | Export, restore and delete one tenant's data in a test deployment. Repeat the M4 restore tests for that tenant and confirm isolation of recovery and dispatch from other tenants. Confirm audit evidence and verify that the other tenant's data is unchanged. |

Migrate the private workspace into an explicitly owned tenant and repeat the
live example before admitting a second customer. Use pilot feedback to rank
additional packages, triggers and a run console. None is a dependency for
testing isolation.


## ORCH-119 · Retire local GitHub integration

2026-12-27: GitHub workflows now use the hosted OAuth connection. The former
local manifests and dispatch path are retired. Release and PR examples use
hosted tool names and synthetic fixtures. Existing local pins remain
inspectable and require a new revision and trigger approval before use.
The [operator guide](../deploy/README.md#migrate-local-github-pins) describes
the migration. Historical M0–M7 evidence remains unchanged.

## ORCH-109 · Workflow terminology

2026-12-27: Introduced workflow labels and canonical console, API and MCP
names. Existing routes, MCP calls and persisted identifiers remain supported.
Verification is recorded in the acceptance report.

## ORCH-125 · Email adapter contract

On 2026-12-28, the [contract](email-adapter-contract.md) defined separate
hosting, workspace and mailbox binding, revocation and workflow-only access.
The adapter and integration now implement the following slices.

- [x] Enforce enrollment and dispatch binding with synthetic adapter and
      revocation tests.
- [x] Add bounded read operations and synthetic provider tests.
- [x] Add attachment retrieval and separately reviewed organization and draft
      writes.
- [x] Add send operations with recipient policy and partial or unknown outcome
      handling.
- [x] Use reviewed workflow schedules for deferred sends. Direct mailbox
      facades and legacy pending-job imports remain outside this release.

## ORCH-126 · Mailbox binding validation

2026-12-28: Implemented the offline validator for server-owned mailbox
connections, trusted adapter bindings and revision pins. The
[design](design.md#mailbox-adapter-and-binding-checks) now also describes the
authenticated integration. Synthetic tests cover identity, origin, policy
versions, revocation and safe diagnostics.

## ORCH-120 · Email migration

2026-12-28: Restricted protected webhook previews and validation diagnostics
to prevent fixed input disclosure. Synthetic regression checks cover read-only
and execute grants, re-pointing and ordinary unprotected previews.

2026-12-28: Implemented the separately hosted mailbox adapter, reviewed
connection binding and operator guide. The legacy capability mapping and
intentional interface changes are documented in the
[operator guide](../deploy/mail-adapter.md).

- [x] Inventory legacy tools and implement the reviewed workflow interface.
- [x] Verify representative operations against a synthetic mailbox and exercise
      loopback IMAP, SMTP and HTTPS transport, grant isolation and revocation.
      Live provider verification requires a separately authorized disposable
      mailbox and was not performed.

## ORCH-127 · Celery and Redis foundation

2026-12-28: Added the pinned transport, fenced publication intents, ID-specific
claims and notification-backed Beat adapter. ORCH-128 integrates the supervised
handler and workflow schedule ownership.

- [x] Add transport configuration, durable publication recovery and ID-only
      task boundaries with synthetic PostgreSQL and Redis checks.
- [x] Add schedule notifications, bounded rescans and restart checks.
- [x] Switch execution and scheduling ownership in ORCH-128. Verified with
      disposable PostgreSQL and Redis, supervised execution and cutover tests.

## ORCH-112 · Private persistent reminders

2026-12-28. Private reminders use the calendar schedule parser and shared
scheduler deadline. The workspace actor owns each reminder and its encrypted
delivery history.

- [x] Add private creation, editing, cancellation, delivery history and MCP
      resource notifications with authorization checks.
- [x] Verify restart, scheduling, actor isolation and notification behavior on
      disposable PostgreSQL and Redis. See the acceptance report.

## ORCH-130 · Celery background maintenance

2026-12-28. Beat publishes idempotent retention tasks to the workspace worker.
The worker owns the history fence while pruning expired records. Schedule
notifications and due deadlines wake Beat, with a bounded rescan for missed
notifications.

- [x] Move retention to an ID-only worker task and verify paused execution,
      broker failures, restart and schedule wakeups on disposable services.
- [x] Add Redis health checks and document broker isolation, recovery and
      operator procedures. See the acceptance report.


## ORCH-131 · Fence remote sign-in completion

- [x] Fence OAuth callbacks and token replacement against disconnect and
      removal. Invalidate older pending attempts and preserve a sign-in
      started after disconnect. Verify with a synthetic provider and
      deterministic concurrent PostgreSQL tests.
- [x] Revoke canceled exchanges when only a disconnected credential remains;
      preserve canceled tokens until cleanup when a replacement needs protection.
- [x] Exclude disconnected generations from refresh batches and report them
      as requiring sign-in after interrupted cleanup. Verify re-enablement
      and healthy refresh with synthetic PostgreSQL and in-memory tests.
- [x] Isolate unreadable credentials from connection views and refresh scans.
      Verify key diagnostics and explicit disconnect recovery before a new
      authorization with mixed synthetic keys (2026-12-28).
- [x] Report revocation as confirmed only when every current and deferred
      token is accepted. Verify partial failures and best-effort cleanup
      with synthetic providers and PostgreSQL (2026-12-28).
- [x] Fence cached and prepared credentials after disconnect, and retain
      replaced OAuth grants for deferred revocation. Verify concurrent
      dispatch and both provider revocation modes (2026-12-28).

## ORCH-136 · Supabase persistence contract

- [x] Document the proposed restricted operation, lifecycle, credential and
      reconciliation requirements in the [contract](supabase-persistence-contract.md).
- [x] Check duplicate, conflict, scope, lifecycle and lost reply cases with
      the offline synthetic contract model. Hosted enrollment remains outside
      this contract and requires independent review (2026-12-29).
- [ ] Verify the scoped project grant and required read tools before enabling
      inspection. ORCH-137 supports the reviewed URL options. Hosted permission
      verification remains deferred (2026-12-29).

## ORCH-134 · Direct Stalwart OAuth

- [x] Add workspace-scoped Stalwart enrollment, encrypted OAuth credentials and direct TLS mail transport.
- [x] Reuse reviewed mail contracts, recipient policy, write approval and uncertain outcomes.
- [x] Document operator configuration and adapter migration.
- [ ] Verify against a disposable Stalwart mailbox. Deferred 2026-12-29 because no disposable Stalwart instance is available in this environment.

## ORCH-137 · Review MCP connection query options

- [x] Allow the reviewed Cloudflare and Supabase options on their hosted
      endpoints, canonicalize connection identity, and hide unreviewed queries.
      Verify scoped requests, OAuth resources, redirects and policy changes
      with synthetic servers and storage (2026-12-29).


## ORCH-138 · Integrated mailbox tools

- [x] Integrate direct mailbox operations with workspace permissions, exact
      write approvals, recipient checks and durable claims.
- [x] Add owner-scoped one-off send listing and cancellation using workflow
      schedules, and retire the standalone hosting command.
- [x] Verify PostgreSQL dispatch races and synthetic Stalwart enrollment
      with a disposable PostgreSQL 17 instance.
- [ ] Verify against a disposable Stalwart instance. Deferred 2026-12-29
      because no disposable Stalwart instance was available.

### ORCH-138 review follow-up

- [x] Enforce creator scope on generic trigger, run, recipe and event views,
      and require signed cancellation for managed sends. Verify with two actors
      against disposable PostgreSQL (2026-12-29).
- [x] Fence direct mailbox writes against workspace pause for both MCP calls
      and workflow dispatch. Verify paused admission and concurrent pause
      with synthetic providers and disposable PostgreSQL (2026-12-29).

## ORCH-139 · Deployment CLI review follow-up

- [x] Verify install preflight and journal recovery, trusted unit policy,
      effective unit checks and persistent mount classification with synthetic
      tests (2026-12-29). See the
      [verification record](evidence/orch-139-recovery-2026-12-29.md).

- [x] Reject local and unresolved PostgreSQL endpoints when filesystem
      identity cannot be established. Verify synthetic proxy and alias cases
      in the [namespace follow-up](evidence/orch-139-namespace-2026-12-29.md)
      (2026-12-29).
- [x] Verify release protection, unit contents, backup account, shared uv
      selection and state device checks with synthetic regression tests.
      Record results in the [verification record](evidence/orch-139-review-2026-12-29.md).
- [ ] Verify the Ubuntu systemd installation and independent mount layout on a
      disposable Ubuntu 24.04 host. Deferred 2026-12-29; this host runs macOS.
- [ ] Run the database, Redis, Chromium and physical restore checks in CI.
      The Chromium and Ubuntu systemd checks still require CI or a disposable
      host (2026-12-29). See the
      [latest verification](evidence/orch-139-recovery-2026-12-29.md) for local
      PostgreSQL and Redis results.

## ORCH-140 · Stalwart identity enrollment

- [x] Enroll by issuer with the `orcheo` client and confirm the authenticated
      UserInfo address and subject. Preserve existing configured connections.
- [x] Apply workspace policies with read-only and no-recipient defaults, and
      document endpoint overrides and migration.
- [x] Verify identity binding, reassignment, revocation, legacy profiles,
      recipient restrictions and TLS with synthetic services and disposable
      PostgreSQL 17 (2026-12-29).

### CI execution time (ORCH-141, 2026-12-29)

- [x] Measure baseline acceptance, pytest, setup and restore durations.
- [x] Partition the full pytest collection across four independent runners and
      retain the required acceptance check and physical restore job.
- [x] Verify deterministic assignment and local collection coverage.
- [x] Compare hosted PR run duration and shard balance with baseline.
      The successful 2026-12-29 run and timing limitations are recorded in
      [the acceptance report](acceptance.md#ci-sharding-and-timing-2026-12-29).

### Browser setup bounds (ORCH-150, 2026-12-29)

- [x] Bound dependency installation attempts and preserve required checks.
- [x] Exercise failure handling synthetically and document retry steps.
- [x] Supervise descendants and check package locks before retrying.
- [x] Clean up on cancellation and report supervisor failures safely.
- [ ] Record hosted setup timing and required check results on the PR run.
      Deferred until hosted CI completes (2026-12-29).

### Stale schedule pause (ORCH-152, 2026-12-30)

- [x] Recheck the locked schedule before pausing after an evaluation failure.
- [x] Verify repair, resume, manual pause, recovery and genuinely invalid
      schedules with synthetic PostgreSQL regression tests.

## ORCH-163 · Optional inference MCP

- [ ] Verify the private workflow binding before enabling it. Deferred
      2026-12-31 pending authorized access to the private definition. Confirm
      source is fetched as an intermediate tool result, passed directly to
      inference, and excluded from workflow literals, run inputs and final
      outputs. Check both inference calls and the derived output projection.
- [ ] Evaluate classification and extraction on representative authorized
      data. Deferred 2026-12-31 pending authorization and an approved evaluation
      set. Review label selections, extraction accuracy, URL preservation and
      sensitive derived fields against expected results before enabling
      unattended use. Record only safe aggregate results.

## ORCH-164 · Persistent console sign-in

- [x] Share console credentials across tabs and browser restarts, with
      serialized renewal and sign-out.
- [x] Recover an interrupted refresh and preserve sign-in through transient
      failures. Reject expired, revoked and agent sessions at console refresh.
- [x] Verify the session behavior with synthetic API, PostgreSQL and browser
      tests. See [acceptance](acceptance.md#orch-164--persistent-console-sign-in).

## ORCH-167 · Official SDK for built-in MCP servers

- [x] Pin the Python MCP SDK and migrate the three stdio servers.
- [x] Compare advertised tools and fingerprints and verify sanitized failures
      with the existing stdio client.
- [x] Verify confinement, credential handling and offline runtime probes.
      See [acceptance](acceptance.md#orch-167--built-in-mcp-sdk).

## Optional publication fixtures · 2027-01-01

- [x] Allow the console and MCP to publish without fixtures, preserving checks
      for supplied fixtures and applicable contracts.
- [ ] Verify publication and execution against disposable PostgreSQL 17.
      The local PostgreSQL startup was blocked by shared-memory restrictions.

## PR 59 review follow-up · 2027-01-01

- [x] Confirm that a workspace exists before it takes room in the API's
      cache, share one lookup between IDs that arrive together, and answer 503
      rather than 404 when every cached workspace is busy.
- [x] Keep the shared worker running when a workspace is paused or its history
      state can't be read.
- [x] Leave the shared worker's recovery retries to Beat, so that a paused
      workspace doesn't add a retry chain at every scan.
- [x] Let an upgrade that has switched releases resume after another workspace
      is created.
- [x] Bring the failing tests and R20 in line with account kinds, permanent
      workflow deletion and workspace-key webhooks.

Deferred on 2027-01-01:

- [ ] Set or warn about `ORCHEO_PORT` during a managed upgrade of a site that
      relied on port 8745. The operator guide says to set it first.
- [ ] Ask before the migration purges previously deleted workflows. The
      operator guide warns.
- [ ] Create HMAC webhooks, such as GitHub's, in the console. `POST /triggers`
      still creates them.
- [ ] Give a token-only account an email address in the console after it has
      become a service account. The HTTP API can.
- [ ] Let `scripts/dev_setup.py` set up a hosted database without
      `~/.postgresql/root.crt`.
