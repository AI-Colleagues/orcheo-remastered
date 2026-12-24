// Schedules and webhooks: list, create, pause, resume, rotate and delete.
//
// A webhook's secret is shown once, here, when it is created or rotated. The
// API stores only its encryption and never returns it again.

import { api, hookUrl } from "./api.js";
import {
  badge,
  button,
  callout,
  card,
  confirmDialog,
  copyButton,
  emptyState,
  errorCallout,
  formatDateTime,
  h,
  idValue,
  kv,
  loading,
  pageHeader,
  replace,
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
    const details = h("div");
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
            ? h("div", null, h("code", { class: "nowrap" }, t.schedule.cron), h("div", { class: "hint" }, t.schedule.timezone, t.state === "active" ? [" · next ", timeAgo(t.schedule.next)] : null))
            : h(
                "div",
                null,
                h("span", { class: "id-value" }, h("span", { class: "mono", title: hookUrl(t.id) }, "Webhook URL"), copyButton(hookUrl(t.id), "Copy webhook URL")),
                h("div", { class: "hint" }, t.webhook.scheme === "hmac" ? `Signed in ${t.webhook.signatureHeader}` : "Bearer secret"),
              ),
      },
      {
        label: "Actions",
        render: (t) =>
          h(
            "div",
            { class: "row-actions" },
            button("Firings", { size: "sm", onClick: () => showFirings(t, details) }),
            canChange
              ? [
                  t.state === "active"
                    ? button("Pause", { size: "sm", iconName: "pause", onClick: () => change(t, { paused: true }, "Paused") })
                    : button("Resume", { size: "sm", iconName: "play", onClick: () => resume(t) }),
                  t.kind === "webhook" ? button("Rotate secret", { size: "sm", iconName: "key", onClick: () => rotate(t) }) : null,
                  button("Delete", { size: "sm", kind: "danger", onClick: () => remove(t) }),
                ]
              : null,
          ),
      },
    ];
    return [card({ body: table({ columns, rows: triggers, caption: "Triggers", rowClass: (t) => (t.state === "paused" ? "row-attention" : null) }) }), details];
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
      body: h(
        "div",
        null,
        h("p", null, "It paused because of ", h("code", null, trigger.pausedReason), "."),
        trigger.lastRun
          ? h("p", null, "Read ", h("a", { href: href.run(trigger.lastRun) }, "its last run"), " first. A run that ended with an unknown outcome may have written; resuming can repeat that write.")
          : null,
        h("p", null, "Runs it has queued start once it resumes. Cancel first any that shouldn't run."),
        trigger.kind === "schedule" ? h("p", null, "Firings missed while paused aren't made up.") : null,
      ),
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
      const { secret } = await api.rotateSecret(trigger.id, { signal: ctx.signal });
      showSecret(trigger, secret);
    } catch (error) {
      if (ctx.alive()) toast(error.code, "danger");
    }
  }

  async function remove(trigger) {
    const ok = await confirmDialog({
      title: "Delete this trigger?",
      body: h("p", null, "Its firing records are deleted too, and its queued runs are cancelled. Its other runs are kept.", trigger.kind === "webhook" ? " Its URL stops accepting deliveries." : ""),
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
    replace(area, loading());
    try {
      const { firings } = await api.firings(trigger.id, { limit: 50 }, { signal: ctx.signal });
      if (!ctx.alive()) return;
      const columns = [
        { label: "Received", render: (f) => timeAgo(f.received) },
        { label: trigger.kind === "schedule" ? "Due" : "Delivery", render: (f) => (f.due ? formatDateTime(f.due) : h("code", { title: f.delivery }, f.delivery?.slice(0, 16))) },
        { label: "Outcome", render: (f) => h("span", null, badge(f.outcome, f.outcome === "started" ? "success" : f.outcome === "not-matching" ? "neutral" : "warning"), f.code ? [" ", h("code", null, f.code)] : null) },
        { label: "Run", render: (f) => (f.run ? idValue(f.run, { href: href.run(f.run) }) : h("span", { class: "muted" }, "—")) },
      ];
      replace(
        area,
        card({
          title: h("span", null, "Firings of ", h("span", { class: "mono" }, trigger.id)),
          subtitle: "Newest first. Records are kept for 30 days.",
          actions: button("Close", { size: "sm", onClick: () => replace(area) }),
          body: table({ columns, rows: firings, caption: "Firings", empty: emptyState({ icon: "clock", title: "No firings yet" }) }),
        }),
      );
    } catch (error) {
      if (ctx.alive()) replace(area, errorCallout(error));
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

function parseObject(text, name) {
  const value = text.trim() ? JSON.parse(text) : {};
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(`${name} must be a JSON object`);
  return value;
}

// Returns a function that lists a recipe's revisions in `select`, newest first,
// and shows a failure in `feedback` with a retry. Only the latest call fills it.
function revisionLister(ctx, select, feedback) {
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
      for (const [index, item] of history.entries()) select.append(h("option", { value: item.revision }, `${item.revision}${index === 0 ? " (latest)" : ""}`));
      select.disabled = false;
    } catch (error) {
      if (ctx.alive() && call === latest) replace(feedback, errorCallout(error, { retry: () => list(recipe) }));
    }
  };
}

function creatorCard(ctx, close, created) {
  const recipe = h("select", { class: "select" }, h("option", { value: "" }, "Choose a recipe"));
  const revision = h("select", { class: "select", disabled: true });
  const inputs = h("textarea", { class: "input mono", rows: 4, spellcheck: "false" }, "{}");
  const kind = h("select", { class: "select" }, h("option", { value: "schedule" }, "Schedule"), h("option", { value: "webhook" }, "Webhook"));
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const cron = h("input", { class: "input mono", value: "0 9 * * mon-fri", spellcheck: "false" });
  const timezone = h("input", { class: "input mono", value: zone, spellcheck: "false" });
  const scheme = h("select", { class: "select" }, h("option", { value: "hmac" }, "HMAC-SHA256 signature"), h("option", { value: "bearer" }, "Bearer secret"));
  const signatureHeader = h("input", { class: "input mono", value: GITHUB.signatureHeader });
  const signaturePrefix = h("input", { class: "input mono", value: GITHUB.signaturePrefix });
  const deliveryHeader = h("input", { class: "input mono", value: GITHUB.deliveryHeader });
  const pointers = h("textarea", { class: "input mono", rows: 3, spellcheck: "false" }, '{"repo": "/repository/name"}');
  const conditions = h("textarea", { class: "input mono", rows: 3, spellcheck: "false" }, '{"/action": "published"}');
  const scheduleFields = h("div", null, field("Cron expression", cron, "Minute, hour, day of month, month, day of week. A firing is skipped while the previous run is unfinished."), field("Timezone", timezone, "IANA name. Times the clock skips aren't fired; repeated ones fire once."));
  const hmacFields = h("div", null, field("Signature header", signatureHeader), field("Signature prefix", signaturePrefix));
  const webhookFields = h(
    "div",
    { hidden: true },
    field("Verification", scheme),
    hmacFields,
    field("Delivery ID header", deliveryHeader, "Each delivery ID starts at most one run. Leave empty to identify deliveries by the digest of their body."),
    field("Inputs from the delivery", pointers, "Input name to JSON pointer. Map only fields that select what the recipe reads; take destinations from fixed inputs."),
    field("Conditions", conditions, "JSON pointer to the value it must equal. Other deliveries are acknowledged and recorded as not matching."),
  );
  const review = h("div", { "aria-live": "polite" });
  const next = button("Review approval", { kind: "primary" });
  // Counts edits, so a review requested before an edit is never shown.
  let edits = 0;
  function changed() {
    edits += 1;
    replace(review);
  }

  kind.addEventListener("change", () => {
    scheduleFields.hidden = kind.value !== "schedule";
    webhookFields.hidden = kind.value !== "webhook";
  });
  scheme.addEventListener("change", () => {
    hmacFields.hidden = scheme.value !== "hmac";
  });
  // Every control the request is built from clears the review.
  for (const control of [recipe, revision, inputs, kind, cron, timezone, scheme, signatureHeader, signaturePrefix, deliveryHeader, pointers, conditions]) control.addEventListener("input", changed);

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
    const body = { recipe: recipe.value, revision: revision.value, inputs: parseObject(inputs.value, "Fixed inputs") };
    if (kind.value === "schedule") {
      body.schedule = { cron: cron.value.trim(), timezone: timezone.value.trim() };
    } else {
      body.webhook = {
        scheme: scheme.value,
        deliveryHeader: deliveryHeader.value.trim() || null,
        inputs: parseObject(pointers.value, "Inputs from the delivery"),
        conditions: parseObject(conditions.value, "Conditions"),
      };
      if (scheme.value === "hmac") Object.assign(body.webhook, { signatureHeader: signatureHeader.value.trim(), signaturePrefix: signaturePrefix.value });
    }
    return body;
  }

  next.addEventListener("click", async () => {
    let body;
    try {
      if (!recipe.value || !revision.value) throw new Error("Choose a recipe and revision");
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
    const writes = preview.writeSet;
    const box = h("input", { type: "checkbox", id: uid("authorize"), class: "checkbox" });
    const create = button(kind.value === "webhook" ? "Create webhook" : "Create schedule", { kind: "primary" });
    create.disabled = writes.length > 0;
    box.addEventListener("change", () => {
      create.disabled = !box.checked;
    });
    const feedback = h("div", { "aria-live": "polite" });
    create.addEventListener("click", async () => {
      create.disabled = true;
      try {
        const trigger = await api.createTrigger({ ...body, ...(writes.length ? { approval: preview.approval } : {}) }, { signal: ctx.signal });
        created(trigger, trigger.secret);
      } catch (error) {
        create.disabled = false;
        if (ctx.alive()) replace(feedback, errorCallout(error));
      }
    });
    replace(
      review,
      preview.readiness.executable ? null : callout("warning", "This revision can't run now", h("p", null, "Firings will pause the trigger until an administrator runs a compatibility check.")),
      writes.length
        ? h(
            "div",
            { class: "authorize" },
            box,
            h("label", { for: box.id }, h("span", { class: "authorize-title" }, "Authorize every firing to run these write steps: "), writeSetChips(writes)),
          )
        : h("p", null, "This revision only reads, so it needs no write approval."),
      h("div", { class: "form-actions" }, create),
      feedback,
    );
  }

  return card({
    title: "New trigger",
    subtitle: "It acts as you. Publishing a new revision never moves it; point it at another revision with that revision's approval.",
    actions: button("Cancel", { size: "sm", onClick: close }),
    body: h(
      "div",
      { class: "input-form" },
      field("Recipe", recipe),
      field("Revision", revision),
      listing,
      field("Fixed inputs", inputs, "A JSON object. A schedule needs every input; a webhook takes the rest from each delivery."),
      field("Kind", kind),
      scheduleFields,
      webhookFields,
      h("div", { class: "form-actions" }, next),
      review,
    ),
  });
}

