// Schedules and webhooks: list, create, edit, pause, resume, re-point, rotate
// and delete, and preview what a delivery would do.
//
// A webhook's secret is shown once, here, when it is created or rotated. The
// API stores only its encryption and never returns it again.

import { api, Exact, hookUrl } from "./api.js";
import {
  badge,
  button,
  callout,
  card,
  confirmDialog,
  copyButton,
  diagnosticLine,
  emptyState,
  errorCallout,
  formatDateTime,
  h,
  idValue,
  jsonView,
  kv,
  loading,
  pageHeader,
  parseExact,
  replace,
  shortId,
  spinner,
  table,
  timeAgo,
  toast,
  uid,
} from "./ui.js";
import { href, recipeRef, writeSetChips } from "./views.js";

const GITHUB = {
  signatureHeader: "X-Hub-Signature-256",
  signaturePrefix: "sha256=",
  deliveryHeader: "X-GitHub-Delivery",
};

const NEW_WEBHOOK = { scheme: "workspace", inputs: {}, conditions: {} };

export function mount(root, ctx) {
  ctx.setTitle("Triggers");
  const canChange = ctx.can("execute");
  const body = h("div", null, loading());
  const creator = h("div");
  const secretArea = h("div", { "aria-live": "polite" });
  root.append(
    pageHeader({
      title: "Triggers",
      subtitle: "Schedules and webhooks that run one reviewed revision without anyone submitting it. Each acts as its owner, carries that revision's write approval, and pauses itself when a run fails or ends with an unknown outcome.",
      actions: [
        button("Refresh", { size: "sm", iconName: "refresh", onClick: () => load() }),
        canChange ? button("New trigger", { size: "sm", kind: "primary", iconName: "clock", onClick: () => openCreator() }) : null,
      ],
    }),
    secretArea,
    creator,
    body,
  );

  function showSecret(trigger, secret) {
    const url = hookUrl(trigger.id);
    replace(
      secretArea,
      callout(
        "warning",
        "Copy this webhook secret now",
        h("p", null, "Orcheo shows it only once. Configure the sender with the URL and secret below; rotating the secret replaces it."),
        kv([
          ["Payload URL", h("span", { class: "id-value" }, h("code", null, url), copyButton(url, "Copy URL"))],
          ["Secret", h("span", { class: "id-value" }, h("code", { class: "secret" }, secret), copyButton(secret, "Copy secret"))],
          ["Content type", h("code", null, "application/json")],
        ]),
        button("I've stored it", { size: "sm", onClick: () => replace(secretArea) }),
      ),
    );
    secretArea.scrollIntoView({ block: "nearest" });
  }

  async function load() {
    try {
      const { triggers } = await api.triggers({ signal: ctx.signal });
      if (!ctx.alive()) return;
      replace(body, triggers.length ? triggerTable(triggers) : card({ body: emptyState({ icon: "clock", title: "No triggers yet", body: "Create a schedule or a webhook for a published revision." }) }));
    } catch (error) {
      if (ctx.alive()) replace(body, errorCallout(error, { retry: load }));
    }
  }

  function triggerTable(triggers) {
    const details = panel();
    const open = (content) => {
      details.show(content);
      details.element.scrollIntoView({ block: "nearest" });
    };
    const close = () => details.show();
    const moved = () => {
      toast("Trigger re-pointed", "success");
      load();
    };
    const saved = () => {
      close();
      toast("Trigger changed", "success");
      load();
    };
    // A form that changes a trigger is filled from what it holds now, not from
    // when the list was read.
    const form = async (trigger, card, done) => {
      const settle = details.show(loading());
      details.element.scrollIntoView({ block: "nearest" });
      try {
        const current = await api.trigger(trigger.id, { signal: ctx.signal });
        if (ctx.alive()) settle(card(ctx, current, close, done, () => form(trigger, card, done)));
      } catch (error) {
        if (ctx.alive()) settle(errorCallout(error, { retry: () => form(trigger, card, done) }));
      }
    };
    const columns = [
      {
        label: "Trigger",
        render: (t) => h("div", null, h("div", null, badge(t.kind, t.kind === "webhook" ? "info" : "neutral"), " ", idValue(t.id)), h("div", { class: "hint" }, "Owner ", h("span", { class: "mono" }, t.owner))),
      },
      { label: "Revision", render: (t) => recipeRef(t.recipe, t.revision) },
      {
        label: "State",
        render: (t) =>
          h(
            "div",
            null,
            t.state === "active" ? badge("active", "success") : h("span", { title: formatDateTime(t.pausedAt) }, badge("paused", "warning"), " ", h("code", null, t.pausedReason ?? "")),
            t.lastRun ? h("div", { class: "hint" }, "Last run ", idValue(t.lastRun, { href: href.run(t.lastRun) })) : null,
          ),
      },
      {
        label: "When",
        render: (t) =>
          t.kind === "schedule"
            ? h("div", null, h("code", null, t.schedule.cron ?? t.schedule.dtstart), h("div", { class: "hint" }, t.schedule.rrule ?? (t.schedule.dtstart ? "Once" : "Cron")), h("div", { class: "hint" }, t.schedule.timezone, t.state === "active" ? (t.schedule.next ? [" · next ", timeAgo(t.schedule.next)] : " · exhausted") : null))
            : h(
                "div",
                null,
                h("span", { class: "id-value" }, h("span", { class: "mono", title: t.declaration ? hookUrl(t.recipe, t.declaration) : hookUrl(t.id) }, "Webhook URL"), copyButton(t.declaration ? hookUrl(t.recipe, t.declaration) : hookUrl(t.id), "Copy webhook URL")),
                h("div", { class: "hint" }, t.webhook.scheme === "workspace" ? "Workspace API key" : t.webhook.scheme === "hmac" ? `Signed in ${t.webhook.signatureHeader}` : "Bearer secret"),
              ),
      },
      {
        label: "Actions",
        render: (t) =>
          h(
            "div",
            { class: "row-actions" },
            button("Firings", { size: "sm", onClick: () => showFirings(t, details) }),
            t.kind === "webhook" ? button("Preview delivery", { size: "sm", iconName: "search", onClick: () => open(deliveryCard(ctx, t, close)) }) : null,
            canChange
              ? [
                  t.state === "active"
                    ? button("Pause", { size: "sm", iconName: "pause", onClick: () => change(t, { paused: true }, "Paused") })
                    : button("Resume", { size: "sm", iconName: "play", onClick: () => resume(t) }),
                  t.drainRun ? button("Hold queued run", { size: "sm", iconName: "pause", onClick: () => change(t, { paused: true }, "Queued run held") }) : null,
                  !t.declaration ? button("Edit", { size: "sm", onClick: () => form(t, editCard, saved) }) : null,
                  !t.declaration ? button("Re-point", { size: "sm", iconName: "commit", onClick: () => form(t, repointCard, moved) }) : null,
                  t.kind === "webhook" && t.webhook.scheme !== "workspace" ? button("Rotate secret", { size: "sm", iconName: "key", onClick: () => rotate(t) }) : null,
                  button("Delete", { size: "sm", kind: "danger", onClick: () => remove(t) }),
                ]
              : null,
          ),
      },
    ];
    return [card({ body: table({ columns, rows: triggers, caption: "Triggers", rowClass: (t) => (t.state === "paused" ? "row-attention" : null) }) }), details.element];
  }

  async function change(trigger, patch, message) {
    try {
      await api.updateTrigger(trigger.id, patch, { signal: ctx.signal });
      toast(message, "success");
      load();
    } catch (error) {
      if (ctx.alive()) toast(`${error.code}`, "danger");
    }
  }

  async function resume(trigger) {
    const ok = await confirmDialog({
      title: "Resume this trigger?",
      body: h("div", null, pausedNote(trigger)),
      confirmLabel: "Resume",
    });
    if (ok) change(trigger, { paused: false }, "Resumed");
  }

  async function rotate(trigger) {
    const ok = await confirmDialog({
      title: "Rotate the webhook secret?",
      body: h("p", null, "Deliveries signed with the current secret will be refused until the sender uses the new one. You become the trigger's owner, so its runs will act as you."),
      confirmLabel: "Rotate",
      tone: "danger",
    });
    if (!ok) return;
    try {
      const { secret } = await api.rotateTriggerSecret(trigger.id, { signal: ctx.signal });
      showSecret(trigger, secret);
    } catch (error) {
      if (ctx.alive()) toast(error.code, "danger");
    }
  }

  async function remove(trigger) {
    const ok = await confirmDialog({
      title: "Delete this trigger?",
      body: h("p", null, "Its firing records are deleted too, and its queued runs are cancelled. Its other runs are kept.", trigger.kind === "webhook" ? " Its URL stops accepting deliveries." : "", trigger.kind === "webhook" && trigger.declaration ? " The named URL becomes available for reuse if this declaration is activated again. Update or disable the sender before reusing it." : ""),
      confirmLabel: "Delete",
      tone: "danger",
    });
    if (!ok) return;
    try {
      await api.deleteTrigger(trigger.id, { signal: ctx.signal });
      toast("Trigger deleted", "success");
      load();
    } catch (error) {
      if (ctx.alive()) toast(error.code, "danger");
    }
  }

  async function showFirings(trigger, area) {
    const settle = area.show(loading());
    try {
      const { firings } = await api.firings(trigger.id, { limit: 50 }, { signal: ctx.signal });
      if (!ctx.alive()) return;
      const columns = [
        { label: "Received", render: (f) => timeAgo(f.received) },
        { label: trigger.kind === "schedule" ? "Due" : "Delivery", render: (f) => (f.due ? formatDateTime(f.due) : h("code", { title: f.delivery }, f.delivery?.slice(0, 16))) },
        { label: "Outcome", render: (f) => h("span", null, badge(f.outcome, f.outcome === "started" ? "success" : f.outcome === "not-matching" ? "neutral" : "warning"), f.code ? [" ", h("code", null, f.code)] : null) },
        { label: "Run", render: (f) => (f.run ? idValue(f.run, { href: href.run(f.run) }) : h("span", { class: "muted" }, "—")) },
      ];
      settle(
        card({
          title: h("span", null, "Firings of ", h("span", { class: "mono" }, trigger.id)),
          subtitle: "Newest first. Records are kept for 30 days.",
          actions: button("Close", { size: "sm", onClick: () => area.show() }),
          body: table({ columns, rows: firings, caption: "Firings", empty: emptyState({ icon: "clock", title: "No firings yet" }) }),
        }),
      );
    } catch (error) {
      if (ctx.alive()) settle(errorCallout(error));
    }
  }

  function openCreator() {
    replace(creator, creatorCard(ctx, () => replace(creator), (trigger, secret) => {
      replace(creator);
      if (secret) showSecret(trigger, secret);
      toast("Trigger created", "success");
      load();
    }));
    creator.scrollIntoView({ block: "nearest" });
  }

  load();
}

function field(label, control, hint) {
  const id = control.id || uid("field");
  control.id = id;
  return h("div", { class: "field" }, h("label", { class: "label", for: id }, label), control, hint ? h("p", { class: "hint" }, hint) : null);
}

// What was typed, checked here and sent as typed.
function parseObject(text, name) {
  if (!text.trim()) return {};
  const value = parseExact(text);
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(`${name} must be a JSON object`);
  return new Exact(text);
}

// `text` is the service's own, where it has been asked for, which keeps 1.0.
const jsonArea = (rows, value, text) => {
  const area = h("textarea", { class: "input mono", rows, spellcheck: "false" });
  area.value = text ?? JSON.stringify(value ?? {}, null, 2);
  return area;
};

// A set of form controls. `patch` returns what they hold only if any was
// changed, since a trigger's owner changes with its inputs or settings.
function fieldSet(nodes, controls, value) {
  const snapshot = () => JSON.stringify(controls.map((control) => control.value));
  const initial = snapshot();
  return { nodes, controls, value, patch: () => (snapshot() === initial ? {} : value()) };
}

function inputsFields(current, text) {
  const inputs = jsonArea(4, current, text);
  return fieldSet(
    field("Fixed inputs", inputs, "A JSON object. A schedule needs every input; a webhook takes the rest from each delivery."),
    [inputs],
    () => ({ inputs: parseObject(inputs.value, "Fixed inputs") }),
  );
}

function scheduleFields(current) {
  const mode = h("select", { class: "select" }, h("option", { value: "calendar" }, "Calendar"), h("option", { value: "cron" }, "Legacy cron"));
  if (current.cron) mode.append(h("option", { value: "convert" }, "Convert compatible cron"));
  mode.value = current.cron ? "cron" : "calendar";
  const cron = h("input", { class: "input mono", value: current.cron ?? "0 9 * * *", spellcheck: "false" });
  const start = h("input", { class: "input mono", type: "datetime-local", step: "1", value: current.dtstart ?? "" });
  const rule = h("input", { class: "input mono", value: current.rrule ?? "", spellcheck: "false" });
  const timezone = h("input", { class: "input mono", value: current.timezone, spellcheck: "false" });
  const calendarFields = h("div", null, field("Local start", start, "The first occurrence in the selected timezone."), field("RRULE", rule, "Optional, for example FREQ=MONTHLY;BYDAY=1MO. Leave blank for one firing."));
  const cronFields = h("div", null, field("Cron expression", cron, "Minute, hour, day of month, month, day of week."));
  function showMode() {
    calendarFields.hidden = mode.value !== "calendar";
    cronFields.hidden = mode.value !== "cron";
  }
  mode.addEventListener("change", showMode);
  showMode();
  return fieldSet(
    h("div", null, field("Schedule format", mode), calendarFields, cronFields, field("Timezone", timezone, "IANA name. Skipped local times are omitted and repeated ones fire once.")),
    [mode, cron, start, rule, timezone],
    () => ({ schedule: mode.value === "cron"
      ? { cron: cron.value.trim(), timezone: timezone.value.trim() }
      : mode.value === "convert" ? { migrateCron: true }
      : { dtstart: start.value, timezone: timezone.value.trim(), ...(rule.value.trim() ? { rrule: rule.value.trim() } : {}) } }),
  );
}

function webhookFields(current) {
  const scheme = h("select", { class: "select" }, h("option", { value: "workspace" }, "Workspace API key"),
    ...(current.scheme === "workspace" ? [] : [h("option", { value: "hmac" }, "HMAC-SHA256 signature"), h("option", { value: "bearer" }, "Bearer secret")]));
  scheme.disabled = true;
  scheme.value = current.scheme;
  const signatureHeader = h("input", { class: "input mono", value: current.signatureHeader ?? GITHUB.signatureHeader });
  const signaturePrefix = h("input", { class: "input mono", value: current.signaturePrefix ?? GITHUB.signaturePrefix });
  const deliveryHeader = h("input", { class: "input mono", value: current.deliveryHeader ?? "" });
  const queueLimit = h("input", { class: "input mono", type: "number", min: "1", value: current.queueLimit ?? "" });
  const rateRequests = h("input", { class: "input mono", type: "number", min: "1", max: "100000", value: current.rateLimit?.requests ?? "" });
  const rateWindow = h("input", { class: "input mono", type: "number", min: "1", max: "86400", value: current.rateLimit?.windowSeconds ?? "60" });
  const pointers = jsonArea(3, current.inputs);
  const conditions = jsonArea(3, current.conditions, current.conditionsText);
  const hmacFields = h("div", { hidden: scheme.value !== "hmac" }, field("Signature header", signatureHeader), field("Signature prefix", signaturePrefix));
  scheme.addEventListener("change", () => {
    hmacFields.hidden = scheme.value !== "hmac";
  });
  return fieldSet(
    h(
      "div",
      null,
      field("Verification", scheme),
      hmacFields,
      field("Delivery ID header", deliveryHeader, "Each delivery ID starts at most one run. Leave empty to identify deliveries by the digest of their body."),
      field("Inputs from the delivery", pointers, "Input name to JSON pointer. Map only fields that select what the workflow reads; take destinations from fixed inputs."),
      current.scheme === "workspace" ? null : field("Conditions", conditions, "JSON pointer to the value it must equal. Other deliveries are acknowledged and recorded as not matching."),
      field("Queue limit", queueLimit, "Runs that may wait behind the running one. Leave empty for the most allowed."),
      field("Rate limit", rateRequests, "Maximum new runs per window for this webhook. Leave empty for no rate limit."),
      field("Rate window (seconds)", rateWindow, "A rolling window shared by all API instances."),
    ),
    [scheme, signatureHeader, signaturePrefix, deliveryHeader, pointers, conditions, queueLimit, rateRequests, rateWindow],
    () => {
      const webhook = {
        scheme: scheme.value,
        deliveryHeader: deliveryHeader.value.trim() || null,
        inputs: parseObject(pointers.value, "Inputs from the delivery"),
        conditions: current.scheme === "workspace" ? {} : parseObject(conditions.value, "Conditions"),
      };
      if (scheme.value === "hmac") Object.assign(webhook, { signatureHeader: signatureHeader.value.trim(), signaturePrefix: signaturePrefix.value });
      if (queueLimit.value.trim()) webhook.queueLimit = Number(queueLimit.value);
      if (rateRequests.value.trim()) webhook.rateLimit = {
        requests: Number(rateRequests.value), windowSeconds: Number(rateWindow.value),
      };
      return { webhook };
    },
  );
}

// What a form that changes a trigger was filled from.
const SETTINGS = {
  revision: (trigger) => trigger.revision,
  inputs: (trigger) => trigger.inputsText,
  schedule: (trigger) => [trigger.schedule.cron, trigger.schedule.dtstart, trigger.schedule.rrule, trigger.schedule.timezone],
  webhook: (trigger) => trigger.webhook,
  state: (trigger) => [trigger.state, trigger.pausedReason],
};

// Whether any of these settings changed since the form was filled. A form sends
// a setting whole, so it would put back what that change replaced.
async function changedSince(ctx, trigger, names) {
  const latest = await api.trigger(trigger.id, { signal: ctx.signal });
  return names.some((name) => JSON.stringify(SETTINGS[name](latest)) !== JSON.stringify(SETTINGS[name](trigger)));
}

function changedElsewhere(reload) {
  return callout(
    "warning",
    "This trigger changed since you opened it",
    h("p", null, "Nothing was sent, so that change stays. Load the current settings and make yours again."),
    button("Load current settings", { size: "sm", onClick: reload }),
  );
}

// Changes a trigger's fixed inputs, schedule or webhook mapping.
function editCard(ctx, trigger, close, saved, reload) {
  const inputs = inputsFields(trigger.inputs, trigger.inputsText);
  const when = trigger.kind === "schedule" ? scheduleFields(trigger.schedule) : webhookFields(trigger.webhook);
  const feedback = h("div", { "aria-live": "polite" });
  const save = button("Save", { kind: "primary" });
  save.addEventListener("click", async () => {
    let patch;
    try {
      patch = { ...inputs.patch(), ...when.patch() };
    } catch (error) {
      replace(feedback, callout("danger", error.message));
      return;
    }
    if (!Object.keys(patch).length) {
      replace(feedback, callout("info", "Nothing changed"));
      return;
    }
    save.disabled = true;
    try {
      if (await changedSince(ctx, trigger, ["revision", ...Object.keys(patch)])) {
        save.disabled = false;
        if (ctx.alive()) replace(feedback, changedElsewhere(reload));
        return;
      }
      await api.updateTrigger(trigger.id, patch, { signal: ctx.signal });
      if (ctx.alive()) saved();
    } catch (error) {
      save.disabled = false;
      if (ctx.alive()) replace(feedback, errorCallout(error));
    }
  });
  return card({
    title: h("span", null, "Edit ", h("span", { class: "mono" }, trigger.id)),
    subtitle: h("span", null, "It runs ", recipeRef(trigger.recipe, trigger.revision), ". Changing it makes you its owner, so its runs act as you. A paused trigger stays paused."),
    actions: button("Close", { size: "sm", onClick: close }),
    body: h("div", { class: "input-form" },
      trigger.inputsProtected ? callout("info", "Fixed inputs are protected", "Leave the field blank to keep them. Enter a JSON object to replace them.") : null,
      inputs.nodes, when.nodes, h("div", { class: "form-actions" }, save), feedback),
  });
}

// The area below the table, which shows one thing about a trigger at a time.
// `show` returns a function that fills the area later, unless something else
// has been shown by then.
function panel() {
  const element = h("div");
  let latest = 0;
  return {
    element,
    show(...content) {
      const call = ++latest;
      replace(element, ...content);
      return (...later) => {
        if (call === latest) replace(element, ...later);
      };
    },
  };
}

function pausedNote(trigger) {
  return [
    h("p", null, "It paused because of ", h("code", null, trigger.pausedReason), "."),
    trigger.drainRun
      ? h("p", null, "The accepted firing ", h("a", { href: href.run(trigger.drainRun) }, "may still run"), ". Pause again to hold it.")
      : null,
    trigger.lastRun
      ? h("p", null, "Read ", h("a", { href: href.run(trigger.lastRun) }, "its last run"), " first. A run that ended with an unknown outcome may have written; resuming can repeat that write.")
      : null,
    h("p", null, "Other queued runs start once it resumes, with the revision they were queued for. Cancel first any that shouldn't run."),
    trigger.kind === "schedule" ? h("p", null, "Firings missed while paused aren't made up.") : null,
  ];
}

// What a trigger's approval of a previewed revision covers, and the button that
// sends it once any write steps are authorized. `send` gets the approval field
// of the request.
export function approvalReview(ctx, preview, label, send) {
  const writes = preview.writeSet;
  const box = h("input", { type: "checkbox", id: uid("authorize"), class: "checkbox" });
  const action = button(label, { kind: "primary" });
  action.disabled = writes.length > 0;
  box.addEventListener("change", () => {
    action.disabled = !box.checked;
  });
  const feedback = h("div", { "aria-live": "polite" });
  action.addEventListener("click", async () => {
    action.disabled = true;
    try {
      await send(writes.length ? { approval: preview.approval } : {});
    } catch (error) {
      action.disabled = writes.length > 0 && !box.checked;
      if (ctx.alive()) replace(feedback, errorCallout(error));
    }
  });
  const revision = h("code", { title: preview.revision }, shortId(preview.revision, 12));
  return [
    preview.readiness.executable ? null : callout("warning", "This revision can't run now", h("p", null, "Firings will pause the trigger until an administrator runs a compatibility check.")),
    writes.length
      ? h(
          "div",
          { class: "authorize" },
          box,
          h("label", { for: box.id }, h("span", { class: "authorize-title" }, "Authorize every firing of revision ", revision, " to run these write steps: "), writeSetChips(writes)),
        )
      : h("p", null, "Revision ", revision, " only reads, so it needs no write approval."),
    h("div", { class: "form-actions" }, action),
    feedback,
  ];
}

// Points a trigger at another revision, with that revision's approval. Its
// inputs and webhook mapping can change in the same request, as a revision
// with different inputs needs.
function repointCard(ctx, trigger, close, moved, reload) {
  const revision = h("select", { class: "select", disabled: true });
  const inputs = inputsFields(trigger.inputs, trigger.inputsText);
  const mapping = trigger.kind === "webhook" ? webhookFields(trigger.webhook) : null;
  const listing = h("div", { "aria-live": "polite" });
  const review = h("div", { "aria-live": "polite" });
  const next = button("Review approval", { kind: "primary" });
  // Counts edits, so a review requested before an edit is never shown.
  let edits = 0;
  for (const control of [revision, ...inputs.controls, ...(mapping?.controls ?? [])]) {
    control.addEventListener("input", () => {
      edits += 1;
      replace(review);
    });
  }
  next.addEventListener("click", async () => {
    const chosen = revision.value;
    if (!chosen) {
      replace(review, callout("danger", "Choose a revision"));
      return;
    }
    let patch;
    let fixed;
    try {
      patch = { ...inputs.patch(), ...mapping?.patch() };
      if (trigger.inputsProtected && !patch.inputs) {
        throw new Error("Enter the protected fixed inputs again to review this revision.");
      }
      fixed = patch.inputs ?? new Exact(trigger.inputsText);
    } catch (error) {
      replace(review, callout("danger", error.message));
      return;
    }
    replace(review, spinner("Previewing"));
    const reviewed = edits;
    try {
      // A schedule's inputs are complete, so the preview checks them too.
      const preview = await api.preview(trigger.recipe, chosen, trigger.kind === "schedule" ? fixed : undefined, { signal: ctx.signal });
      if (!ctx.alive() || edits !== reviewed) return;
      replace(
        review,
        approvalReview(ctx, preview, "Re-point trigger", async (approval) => {
          // Re-pointing also resumes the trigger, so a pause since then counts.
          if (await changedSince(ctx, trigger, ["revision", "state", ...Object.keys(patch)])) {
            if (ctx.alive()) replace(review, changedElsewhere(reload));
            return;
          }
          await api.updateTrigger(trigger.id, { ...patch, revision: chosen, ...approval }, { signal: ctx.signal });
          moved();
        }),
      );
    } catch (error) {
      if (ctx.alive() && edits === reviewed) replace(review, errorCallout(error));
    }
  });
  revisionLister(ctx, revision, listing, trigger.revision)(trigger.recipe);

  return card({
    title: h("span", null, "Re-point ", h("span", { class: "mono" }, trigger.id)),
    subtitle: h("span", null, "It runs ", recipeRef(trigger.recipe, trigger.revision), ". Pointing it at a revision takes that revision's approval, makes you its owner and resumes it if it's paused."),
    actions: button("Close", { size: "sm", onClick: close }),
    body: h(
      "div",
      { class: "input-form" },
      trigger.state === "paused" ? callout("warning", "Re-pointing resumes this trigger", pausedNote(trigger)) : null,
      trigger.inputsProtected ? callout("info", "Enter protected inputs again", "Provide the fixed inputs to review the new revision.") : null,
      field("Revision", revision, "Change the inputs or mapping below too if the new revision needs different ones."),
      listing,
      inputs.nodes,
      mapping?.nodes,
      h("div", { class: "form-actions" }, next),
      review,
    ),
  });
}

function deliveryResult(trigger, { outcome, conditions, inputs, diagnostics }) {
  const [problem] = diagnostics;
  return [
    trigger.state === "paused" ? callout("warning", "This trigger is paused", h("p", null, "A real delivery starts no run until it's resumed.")) : null,
    outcome === "started"
      ? callout("success", "This delivery would start a run")
      : outcome === "not-matching"
        ? callout("info", "This delivery would start no run", h("p", null, "A condition doesn't match, so it would be acknowledged and recorded as not matching."))
        : callout(
            "danger",
            "This delivery would be rejected",
            diagnosticLine(problem),
            problem.input ? h("p", null, "Input ", h("code", null, problem.input), " needs ", h("code", null, problem.pointer), ", which the delivery lacks.") : null,
          ),
    kv([
      [
        "Conditions",
        conditions.length
          ? table({
              caption: "Conditions",
              columns: [
                { label: "Pointer", render: (item) => h("code", null, item.pointer) },
                { label: "Must equal", render: (item) => h("code", null, JSON.stringify(item.expected)) },
                { label: "Result", render: (item) => (item.matched ? badge("matched", "success") : badge(item.present ? "differs" : "missing", "warning")) },
              ],
              rows: conditions,
            })
          : h("span", { class: "muted" }, "None"),
      ],
      ["Inputs", inputs ? jsonView(inputs, { label: "Inputs from the delivery" }) : undefined],
    ]),
    trigger.inputsProtected ? callout("info", "Fixed inputs are protected", "Resolved inputs are withheld from this preview.") : null,
  ];
}

// What a sample delivery would do, without sending it or starting a run.
function deliveryCard(ctx, trigger, close) {
  const sample = h("textarea", { class: "input mono", rows: 8, spellcheck: "false" }, "{}");
  const result = h("div", { "aria-live": "polite" });
  const preview = button("Preview", { kind: "primary" });
  // Counts edits, so the result for another delivery is never shown.
  let edits = 0;
  sample.addEventListener("input", () => {
    edits += 1;
    replace(result);
  });
  preview.addEventListener("click", async () => {
    let delivery;
    try {
      parseExact(sample.value);
      delivery = new Exact(sample.value);
    } catch (error) {
      replace(result, callout("danger", error instanceof SyntaxError ? "Enter the delivery as JSON." : error.message));
      return;
    }
    replace(result, spinner("Previewing"));
    const previewed = edits;
    try {
      const outcome = await api.mapDelivery(trigger.id, delivery, { signal: ctx.signal });
      if (!ctx.alive() || edits !== previewed) return;
      replace(result, deliveryResult(trigger, outcome));
    } catch (error) {
      if (ctx.alive() && edits === previewed) replace(result, errorCallout(error));
    }
  });

  return card({
    title: h("span", null, "Preview a delivery to ", h("span", { class: "mono" }, trigger.id)),
    subtitle: "What a sample delivery would produce with this trigger's conditions and mapping. Nothing is started or recorded.",
    actions: button("Close", { size: "sm", onClick: close }),
    body: h("div", { class: "input-form" }, field("Sample delivery", sample, "The JSON body a sender would post."), h("div", { class: "form-actions" }, preview), result),
  });
}

// Returns a function that lists a recipe's revisions in `select`, newest first,
// and shows a failure in `feedback` with a retry. Only the latest call fills it.
function revisionLister(ctx, select, feedback, current) {
  let latest = 0;
  return async function list(recipe) {
    const call = ++latest;
    replace(select);
    replace(feedback);
    select.disabled = true;
    if (!recipe) return;
    try {
      const history = await api.history(recipe, { signal: ctx.signal });
      if (!ctx.alive() || call !== latest) return;
      for (const [index, item] of history.entries()) {
        select.append(h("option", { value: item.revision }, `${item.revision}${index === 0 ? " (latest)" : ""}${item.revision === current ? " (current)" : ""}`));
      }
      select.disabled = false;
    } catch (error) {
      if (ctx.alive() && call === latest) replace(feedback, errorCallout(error, { retry: () => list(recipe) }));
    }
  };
}

function creatorCard(ctx, close, created) {
  const recipe = h("select", { class: "select" }, h("option", { value: "" }, "Choose a workflow"));
  const revision = h("select", { class: "select", disabled: true });
  const inputs = inputsFields({});
  const kind = h("select", { class: "select" }, h("option", { value: "schedule" }, "Schedule"), h("option", { value: "webhook" }, "Webhook"));
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const localStart = new Date(Date.now() + 60000);
  const localStamp = new Date(localStart.getTime() - localStart.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  const schedule = scheduleFields({ dtstart: localStamp, timezone: zone });
  const webhook = webhookFields(NEW_WEBHOOK);
  webhook.nodes.hidden = true;
  const review = h("div", { "aria-live": "polite" });
  const next = button("Review approval", { kind: "primary" });
  // Counts edits, so a review requested before an edit is never shown.
  let edits = 0;
  function changed() {
    edits += 1;
    replace(review);
  }

  kind.addEventListener("change", () => {
    schedule.nodes.hidden = kind.value !== "schedule";
    webhook.nodes.hidden = kind.value !== "webhook";
  });
  // Every control the request is built from clears the review.
  for (const control of [recipe, revision, kind, ...inputs.controls, ...schedule.controls, ...webhook.controls]) control.addEventListener("input", changed);

  const listing = h("div", { "aria-live": "polite" });
  async function listRecipes() {
    replace(listing);
    try {
      const list = await api.recipes({ signal: ctx.signal });
      for (const item of list) recipe.append(h("option", { value: item.recipe }, item.recipe));
    } catch (error) {
      if (ctx.alive()) replace(listing, errorCallout(error, { retry: listRecipes }));
    }
  }
  listRecipes();
  const listRevisions = revisionLister(ctx, revision, listing);
  recipe.addEventListener("change", () => listRevisions(recipe.value));

  function payload() {
    const when = kind.value === "schedule" ? schedule : webhook;
    return { recipe: recipe.value, revision: revision.value, ...inputs.value(), ...when.value() };
  }

  next.addEventListener("click", async () => {
    let body;
    try {
      if (!recipe.value || !revision.value) throw new Error("Choose a workflow and revision");
      body = payload();
    } catch (error) {
      replace(review, callout("danger", error.message));
      return;
    }
    replace(review, spinner("Previewing"));
    const reviewed = edits;
    try {
      // A schedule's inputs are complete, so the preview checks them too.
      const preview = await api.preview(body.recipe, body.revision, body.schedule ? body.inputs : undefined, { signal: ctx.signal });
      if (!ctx.alive() || edits !== reviewed) return;
      renderReview(body, preview);
    } catch (error) {
      if (ctx.alive() && edits === reviewed) replace(review, errorCallout(error));
    }
  });

  function renderReview(body, preview) {
    replace(
      review,
      approvalReview(ctx, preview, body.webhook ? "Create webhook" : "Create schedule", async (approval) => {
        const trigger = await api.createTrigger({ ...body, ...approval }, { signal: ctx.signal });
        created(trigger, trigger.secret);
      }),
    );
  }

  return card({
    title: "New trigger",
    subtitle: "It acts as you. Publishing a new revision never moves it; point it at another revision with that revision's approval.",
    actions: button("Cancel", { size: "sm", onClick: close }),
    body: h(
      "div",
      { class: "input-form" },
      field("Workflow", recipe),
      field("Revision", revision),
      listing,
      inputs.nodes,
      field("Kind", kind),
      schedule.nodes,
      webhook.nodes,
      h("div", { class: "form-actions" }, next),
      review,
    ),
  });
}

