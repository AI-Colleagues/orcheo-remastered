import { api } from "./api.js";
import { describe } from "./messages.js";
import {
  badge,
  button,
  callout,
  card,
  confirmDialog,
  copyButton,
  diagnosticLine,
  durationBetween,
  effectBadge,
  emptyState,
  errorCallout,
  formatDateTime,
  formatDuration,
  h,
  icon,
  idValue,
  jsonView,
  kv,
  loading,
  pageHeader,
  replace,
  shortId,
  spinner,
  statePill,
  table,
  toast,
} from "./ui.js";
import { ACTIVE_STATES, argumentList, href, notSent, recipeRef, runDuration } from "./views.js";

const STEP_ICONS = { succeeded: "check", failed: "x", unknown: "alert", skipped: "minus", pending: "clock" };

export function mount(root, ctx) {
  const id = ctx.params.id;
  ctx.setTitle(`Run ${shortId(id)}`);
  replace(root, loading());
  let run = null;
  let plan = null;
  let planLoaded = false;
  // The trigger of a queued run, which waits while that trigger is paused.
  let trigger = null;
  let cancelling = false;
  // Expanded argument lists stay open across automatic refreshes.
  const expanded = new Set();

  async function load({ quiet = false } = {}) {
    try {
      const result = await api.run(id, { signal: ctx.signal });
      if (!ctx.alive()) return;
      run = result;
      if (!planLoaded) {
        planLoaded = true;
        try {
          plan = (await api.revision(run.recipe, run.revision, { signal: ctx.signal })).lock.plan;
        } catch {
          // Step details are optional; the run record is still complete.
          plan = null;
        }
        if (!ctx.alive()) return;
      }
      if (run.state === "queued" && run.trigger) {
        try {
          const { triggers } = await api.triggers({ signal: ctx.signal });
          trigger = triggers.find((item) => item.id === run.trigger) ?? null;
        } catch {
          trigger = null;
        }
        if (!ctx.alive()) return;
      }
      render();
    } catch (error) {
      if (!ctx.alive() || quiet) return;
      replace(root, pageHeader({ title: `Run ${shortId(id, 12)}`, back: { href: "#/runs", label: "Runs" } }), errorCallout(error, { retry: () => load() }));
    }
  }

  function render() {
    const active = ACTIVE_STATES.has(run.state);
    const actions = [button("Refresh", { size: "sm", iconName: "refresh", onClick: () => load() })];
    if (ctx.can("execute") && active) {
      actions.push(
        button(run.cancelRequested ? "Cancellation requested" : "Cancel run", {
          size: "sm",
          kind: "danger",
          iconName: "stop",
          disabled: run.cancelRequested || cancelling,
          onClick: cancelRun,
        }),
      );
    }
    if (ctx.can("execute") && !active) {
      actions.push(button("Run again", { size: "sm", iconName: "play", href: href.launch(run.recipe, run.revision, run.id) }));
    }
    replace(
      root,
      pageHeader({
        eyebrow: "Run",
        title: h("span", { class: "mono" }, shortId(run.id, 12)),
        back: { href: "#/runs", label: "Runs" },
        subtitle: h(
          "span",
          { class: "inline-meta" },
          statePill(run.state),
          active ? spinner("Updating") : null,
          recipeRef(run.recipe, run.revision),
          h("span", { class: "muted" }, "submitted ", formatDateTime(run.created)),
          copyButton(run.id, "Copy run ID"),
        ),
        actions,
      }),
      stateCallouts(run, ctx.status, plan, trigger),
      h(
        "div",
        { class: "grid-main" },
        h("div", { class: "stack" }, card({ title: "Steps", subtitle: stepsSubtitle(run), body: steps(run, plan, expanded) }), outputs(run), diagnostics(run)),
        h("div", { class: "stack" }, summary(run), environment(run)),
      ),
    );
  }

  async function cancelRun() {
    const confirmed = await confirmDialog({
      title: "Cancel this run?",
      body: [
        h("p", null, "Once the service acknowledges the cancellation, no new call is sent for this run."),
        h("p", null, "A call that was already sent still settles and records its outcome, so a write in progress may still complete."),
      ],
      confirmLabel: "Cancel run",
      cancelLabel: "Keep running",
      tone: "danger",
    });
    if (!confirmed || !ctx.alive()) return;
    cancelling = true;
    render();
    try {
      // The run may have finished while the dialog was open.
      const { state } = await api.cancel(id, { signal: ctx.signal });
      if (state === "cancelled") toast("Run cancelled", "success");
      else if (ACTIVE_STATES.has(state)) toast("Cancellation requested", "success");
      else toast("The run had already finished", "info");
      // The reply to a cancellation carries no outputs, so read the run again.
      await load({ quiet: true });
    } catch (error) {
      if (ctx.alive()) toast(`${describe(error.code).title} (${error.code})`, "danger", 6000);
    } finally {
      cancelling = false;
      if (ctx.alive()) render();
    }
  }

  load();
  ctx.poll(() => (run && ACTIVE_STATES.has(run.state) ? load({ quiet: true }) : undefined), 1500);
}

// True when no write was sent, so the run changed nothing outside Orcheo.
// A step without a recorded effect was never reserved, so it wasn't sent.
function changedNothing(run, plan) {
  return (run.steps ?? []).every((step) => {
    const effect = step.effect ?? plan?.steps?.[step.step]?.effect;
    return effect !== "write" || step.state === "skipped" || notSent(step);
  });
}

function stateCallouts(run, status, plan, trigger) {
  const items = [];
  if (run.recoveryStatus === "unverified_snapshot") {
    items.push(callout("warning", "Restored snapshot", h("p", null, "History is unverified, so this record may be older than the real outcome. Outputs are hidden until the history is verified.")));
  }
  if (run.state === "unknown") {
    items.push(
      callout(
        "danger",
        "A write outcome is unknown",
        h("p", null, "At least one write may or may not have taken effect. Inspect each destination listed under Steps and reconcile it manually."),
        h("p", null, "Orcheo never replays an unknown write. After reconciling, submit a new run with a new request key only if the write is still needed."),
      ),
    );
  } else if (run.state === "failed") {
    const [first] = run.diagnostics ?? [];
    const { title, hint } = describe(first?.code);
    items.push(
      callout(
        "danger",
        `Run failed: ${title.charAt(0).toLowerCase()}${title.slice(1)}`,
        hint ? h("p", null, hint) : null,
        first ? diagnosticLine(first) : null,
        changedNothing(run, plan) ? h("p", null, "No write was sent, so nothing outside Orcheo changed.") : null,
      ),
    );
  } else if (run.state === "cancelled") {
    items.push(
      callout(
        "info",
        "Run cancelled",
        h("p", null, "Steps that never ran are marked skipped."),
        changedNothing(run, plan) ? h("p", null, "No write was sent, so nothing outside Orcheo changed.") : null,
      ),
    );
  } else if (run.state === "queued" && trigger?.state === "paused") {
    items.push(
      callout(
        "warning",
        "Waiting for its trigger",
        h("p", null, "Its trigger is paused, so the worker passes over this run. Resuming the trigger lets it start, so cancel it first if it shouldn't."),
        h("p", null, h("a", { href: "#/triggers" }, "Open triggers")),
      ),
    );
  } else if (run.state === "queued") {
    items.push(
      callout(
        status?.paused ? "warning" : "info",
        "Waiting for the worker",
        h("p", null, status?.paused ? "Execution is paused, so the worker won't start this run until an administrator resumes execution." : "The worker claims queued runs in order, and this page updates automatically. If the run stays queued, check that the worker service is running."),
      ),
    );
  } else if (run.state === "running") {
    items.push(
      run.cancelRequested
        ? callout("warning", "Cancellation requested", h("p", null, "No new call will be sent. A call already in flight settles and records its outcome."))
        : callout("info", "Running", h("p", null, "This page updates automatically while the run is active.")),
    );
  }
  if (run.payloadExpired) {
    items.push(callout("info", "Payload expired", h("p", null, "Inputs and outputs were removed after the retention period. The run's record and outcome remain.")));
  }
  return items;
}

function stepsSubtitle(run) {
  const writesFirst =
    run.state !== "succeeded" &&
    (run.steps ?? []).some((step) => step.effect === "write" && ["succeeded", "unknown", "dispatching"].includes(step.state));
  return writesFirst ? "Completed and unresolved writes are listed first." : "In execution order.";
}

function steps(run, plan, expanded) {
  const recorded = run.steps ?? [];
  const seen = new Set(recorded.map((step) => step.step));
  const pending = ACTIVE_STATES.has(run.state) && plan ? plan.route.filter((name) => !seen.has(name)).map((name) => ({ step: name, state: "pending" })) : [];
  const all = [...recorded, ...pending];
  if (!all.length) return emptyState({ icon: "clock", title: "No steps have started yet" });
  return h(
    "ol",
    { class: "run-steps" },
    all.map((step) => {
      const path = step.path ?? [step.step];
      let current = plan;
      let definition;
      for (const part of path) {
        if (typeof part !== "string") continue;
        definition = current?.steps?.[part];
        current = definition?.each?.plan;
      }
      const effect = step.effect ?? definition?.effect;
      const tool = step.tool ?? definition?.tool;
      const duration = step.started ? durationBetween(step.started, step.finished) : null;
      const showArgs = definition && (effect === "write" || step.state === "unknown" || step.state === "failed");
      const unsent = step.state === "failed" && notSent(step);
      return h(
        "li",
        { class: ["run-step", `run-step-${step.state}`] },
        h("span", { class: "run-step-icon", "aria-hidden": "true" }, step.state === "dispatching" ? spinner("Dispatching") : icon(STEP_ICONS[step.state] ?? "info", { size: 16 })),
        h(
          "div",
          { class: "run-step-body" },
          h(
            "div",
            { class: "run-step-header" },
            h("span", { class: "mono strong" }, path.join("/")),
            effect ? effectBadge(effect) : null,
            tool ? h("code", { class: "muted-code" }, tool) : null,
            step.state === "pending" ? badge("not started", "neutral") : statePill(step.state),
            unsent ? badge("not sent", "neutral", "Orcheo never sent this call to the tool") : null,
          ),
          step.started || step.finished
            ? h(
                "p",
                { class: "run-step-time muted" },
                step.started ? ["started ", formatDateTime(step.started)] : null,
                step.finished ? [step.started ? " · " : "", "finished ", formatDateTime(step.finished)] : null,
                duration !== null ? ` · ${formatDuration(duration)}` : null,
              )
            : null,
          step.diagnostic ? h("div", { class: "run-step-diagnostic" }, diagnosticLine(step.diagnostic), describe(step.diagnostic.code).hint ? h("p", { class: "hint" }, describe(step.diagnostic.code).hint) : null) : null,
          unsent ? h("p", { class: "hint" }, effect === "write" ? "The call was never sent, so this write changed nothing." : "The call was never sent.") : null,
          showArgs ? argumentDetails(step, definition, expanded) : null,
        ),
      );
    }),
  );
}

function argumentDetails(step, definition, expanded) {
  const details = h(
    "details",
    { class: "details", open: expanded.has(step.step) || (step.state === "unknown" && !expanded.has(`closed:${step.step}`)) },
    h("summary", null, "Planned arguments"),
    argumentList(definition.args),
  );
  details.addEventListener("toggle", () => {
    expanded.delete(step.step);
    expanded.delete(`closed:${step.step}`);
    expanded.add(details.open ? step.step : `closed:${step.step}`);
  });
  return details;
}

function outputs(run) {
  let body;
  if (run.outputs !== undefined) body = jsonView(run.outputs, { label: "Run outputs" });
  else if (run.payloadExpired) body = emptyState({ icon: "clock", title: "Outputs expired", body: "They were removed after the retention period." });
  else if (run.recoveryStatus) body = emptyState({ icon: "shield", title: "Hidden while history is unverified" });
  else if (run.state === "succeeded") body = emptyState({ title: "No outputs returned" });
  else body = emptyState({ icon: "info", title: "No outputs", body: "Named outputs are returned only after a run succeeds." });
  return card({ title: "Outputs", subtitle: "Only the workflow's named outputs. Raw tool payloads are never shown.", body });
}

function diagnostics(run) {
  if (!run.diagnostics?.length) return null;
  return card({
    title: "Diagnostics",
    body: h(
      "ul",
      { class: "plain-list" },
      run.diagnostics.map((diagnostic) => h("li", null, diagnosticLine(diagnostic), describe(diagnostic.code).hint ? h("p", { class: "hint" }, describe(diagnostic.code).hint) : null)),
    ),
  });
}

function summary(run) {
  const duration = runDuration(run);
  return card({
    title: "Summary",
    body: kv([
      ["Run ID", idValue(run.id, { full: true })],
      ["Workflow", recipeRef(run.recipe, run.revision)],
      ["State", h("span", { class: "inline-meta" }, statePill(run.state), run.cancelRequested ? badge("cancel requested", "warning") : null)],
      ["Submitted", formatDateTime(run.created)],
      ["Started", run.started ? formatDateTime(run.started) : null],
      ["Finished", run.finished ? formatDateTime(run.finished) : null],
      ["Duration", duration === null ? null : `${formatDuration(duration)}${ACTIVE_STATES.has(run.state) ? " so far" : ""}`],
    ]),
  });
}

function environment(run) {
  const builds = Object.entries(run.builds ?? {}).map(([connection, build]) => ({ connection, ...build }));
  return card({
    title: "Execution environment",
    subtitle: "The runtime and server builds the run was checked against.",
    body: [
      kv([["Runtime", idValue(run.runtime, { length: 16 })]]),
      builds.length
        ? table({
            caption: "Server builds",
            columns: [
              { label: "Connection", render: (item) => idValue(item.connection) },
              { label: "Profile", render: (item) => h("code", null, item.profile ?? "—") },
              { label: "Build", render: (item) => idValue(item.build, { length: 12 }) },
            ],
            rows: builds,
          })
        : h("p", { class: "muted" }, "Recorded when the worker claims the run."),
    ],
  });
}
