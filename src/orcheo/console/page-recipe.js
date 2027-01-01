import { api, hookUrl } from "./api.js";
import { diagramView } from "./diagram-view.js";
import { describe } from "./messages.js";
import { approvalReview } from "./page-triggers.js";
import {
  badge,
  button,
  callout,
  card,
  chip,
  codeView,
  confirmDialog,
  copyButton,
  diagnosticLine,
  downloadButton,
  diffView,
  emptyState,
  errorCallout,
  expressionView,
  formatDateTime,
  h,
  idValue,
  jsonView,
  kv,
  loading,
  pageHeader,
  plural,
  replace,
  schemaTable,
  shortId,
  table,
  tabs,
  timeAgo,
  toast,
} from "./ui.js";
import { flatSteps, href, policySummary, routeFlow, signInKind, triggerReview, writeSet, writeSetChips } from "./views.js";

const TABS = ["plan", "source", "changes", "fixtures", "pins", "triggers"];
const PIN_FIELDS = [
  ["version", "Package version"],
  ["connection", "Connection alias"],
  ["connectionId", "Connection ID"],
  ["policyVersion", "Policy version"],
  ["contractFingerprint", "Contract fingerprint"],
  ["manifestDigest", "Manifest digest"],
];

export function mount(root, ctx) {
  const recipe = ctx.params.recipe;
  ctx.setTitle(recipe);
  const records = new Map();

  function revision(id) {
    if (!records.has(id)) {
      const pending = api.revisionText(recipe, id, { signal: ctx.signal });
      records.set(id, pending);
      pending.catch(() => records.delete(id));
    }
    return records.get(id);
  }

  async function load() {
    replace(root, loading());
    try {
      const [history, workflow] = await Promise.all([
        api.history(recipe, { signal: ctx.signal }),
        api.workflow(recipe, { signal: ctx.signal }),
      ]);
      if (!ctx.alive()) return;
      if (!history.length) {
        replace(
          root,
          pageHeader({ title: recipe, back: { href: "#/workflows", label: "Workflows" } }),
          card({ body: emptyState({ icon: "recipes", title: "Workflow not found", body: "No revision of this workflow has been published in this workspace." }) }),
        );
        return;
      }
      const head = history[0].revision;
      const record = await revision(ctx.params.revision ?? head);
      if (!ctx.alive()) return;
      render(history, head, record, workflow);
    } catch (error) {
      if (!ctx.alive()) return;
      replace(root, pageHeader({ title: recipe, back: { href: "#/workflows", label: "Workflows" } }), errorCallout(error, { retry: load }));
    }
  }

  function render(history, head, record, workflow) {
    const isHead = record.revision === head;
    ctx.setTitle(`${recipe}@${shortId(record.revision)}`);
    const actions = [button("Runs", { iconName: "runs", href: href.runs({ recipe }) })];
    const feedback = h("div", { "aria-live": "polite" });
    if (!workflow.deletedAt && ctx.can("publish")) {
      actions.push(button(isHead ? "New revision" : "New revision from this one", { iconName: "commit", href: href.publish(recipe, isHead ? null : record.revision) }));
      actions.push(button("Delete workflow", { kind: "danger", onClick: async () => {
        try {
          const preview = await api.previewWorkflowDeletion(recipe, { signal: ctx.signal });
          if (!ctx.alive()) return;
          const ok = await confirmDialog({ title: `Delete ${recipe}?`, tone: "danger", confirmLabel: "Delete workflow",
            body: h("p", null, `This permanently deletes the workflow, its ${preview.revisionCount} revision(s), ${preview.runCount} run(s) and ${preview.triggerCount} trigger(s). This cannot be undone. The name can be reused.`) });
          if (!ok || !ctx.alive()) return;
          await api.deleteWorkflow(recipe, preview.confirmation, { signal: ctx.signal });
          if (ctx.alive()) { toast("Workflow deleted", "success"); location.hash = "#/workflows"; }
        } catch (error) {
          if (ctx.alive()) replace(feedback, errorCallout(error));
        }
      } }));
    }
    if (!workflow.deletedAt && ctx.can("execute")) {
      actions.push(button(isHead ? "Run head revision" : "Run this revision", { kind: "primary", iconName: "play", href: href.launch(recipe, record.revision) }));
    }
    let active = TABS.includes(ctx.query.get("tab")) ? ctx.query.get("tab") : "plan";
    const panel = h("div", { class: "tab-panel", role: "tabpanel", tabindex: "0" });
    let disposeDiagram = () => {};
    const select = (id) => {
      active = id;
      ctx.setQuery({ tab: id === "plan" ? null : id });
      renderTab();
    };
    const tabList = tabs(
      [
        { id: "plan", label: "Plan" },
        { id: "source", label: "Source" },
        { id: "changes", label: "Changes" },
        { id: "fixtures", label: "Fixtures", count: Object.keys(record.fixtures ?? {}).length },
        { id: "pins", label: "Pins" },
        { id: "triggers", label: "Triggers", count: Object.keys(record.lock?.plan?.triggers ?? {}).length },
      ],
      active,
      select,
      { label: "Revision details" },
    );

    function renderTab() {
      disposeDiagram();
      disposeDiagram = () => {};
      panel.setAttribute("aria-labelledby", `tab-${active}`);
      if (active === "plan") replace(panel, planTab(record, (dispose) => { disposeDiagram = dispose; }));
      else if (active === "source") replace(panel, sourceTab(record));
      else if (active === "changes") changesTab(record);
      else if (active === "fixtures") replace(panel, fixturesTab(record));
      else if (active === "triggers") triggersTab(record);
      else replace(panel, pinsTab(record));
    }

    async function triggersTab(current) {
      const declarations = current.lock?.plan?.triggers ?? {};
      replace(panel, loading("Loading triggers…"));
      try {
        const { triggers } = await api.triggers({ signal: ctx.signal });
        if (!ctx.alive() || active !== "triggers") return;
        const live = triggers.filter((t) => t.recipe === recipe && t.declaration);
        const review = h("div", { "aria-live": "polite" });
        async function reviewTrigger(name, existing) {
          replace(review, loading("Reviewing revision…"));
          try {
            const [preview, previous] = await Promise.all([
              api.preview(recipe, current.revision, undefined, { signal: ctx.signal }),
              existing ? revision(existing.revision) : null,
            ]);
            if (!ctx.alive() || active !== "triggers") return;
            replace(review, card({
              title: existing ? `Promote ${name}` : `Activate ${name}`,
              subtitle: existing ? "The trigger keeps its current active or paused state." : "This creates an active trigger.",
              body: [
                existing
                  ? diffView(JSON.stringify(triggerReview(previous.lock?.plan?.triggers?.[name]), null, 2),
                      JSON.stringify(triggerReview(declarationFor(current, name)), null, 2))
                  : jsonView(triggerReview(declarationFor(current, name))),
                approvalReview(ctx, preview, existing ? "Promote trigger" : "Activate trigger", async (approval) => {
                  if (existing) {
                    await api.promoteTrigger(existing.id, {
                      revision: current.revision, expectedRevision: existing.revision, ...approval,
                    }, { signal: ctx.signal });
                  } else {
                    await api.createTrigger({
                      recipe, revision: current.revision, declaration: name, ...approval,
                    }, { signal: ctx.signal });
                  }
                  if (ctx.alive()) {
                    toast(existing ? "Trigger promoted" : "Trigger activated", "success");
                    triggersTab(current);
                  }
                }),
              ],
            }));
          } catch (error) {
            if (ctx.alive()) replace(review, errorCallout(error));
          }
        }
        function declarationFor(record, name) {
          return record.lock?.plan?.triggers?.[name];
        }
        const cards = Object.entries(declarations).map(([name, declaration]) => {
          const existing = live.find((t) => t.declaration === name);
          const same = existing?.revision === current.revision;
          const kindChanged = existing && existing.kind !== declaration.kind;
          return card({
            title: name,
            subtitle: existing ? `${existing.state} · revision ${shortId(existing.revision)}` : "Not activated",
            body: [
              jsonView(triggerReview(declaration)),
              kindChanged ? callout("warning", "Trigger kind changed", "Delete the existing trigger before activating this declaration.") : null,
              !workflow.deletedAt && ctx.can("execute") && !same && !kindChanged
                ? button(existing ? "Review promotion" : "Review activation", { onClick: () => reviewTrigger(name, existing) })
                : null,
              existing?.kind === "webhook" ? h("p", null, "Webhook: ", h("code", null, hookUrl(existing.recipe, existing.declaration)), " ", copyButton(hookUrl(existing.recipe, existing.declaration), "Copy webhook URL")) : null,
            ],
          });
        });
        const removed = live.filter((t) => !Object.hasOwn(declarations, t.declaration));
        replace(panel, cards.length ? cards : card({ body: emptyState({ title: "No trigger declarations", body: "Add schedule() or webhook() to the workflow source." }) }),
          removed.length ? card({ title: "Live triggers absent from this revision", body: [
            h("p", null, removed.map((t) => `${t.declaration} (${t.state})`).join(", ")),
            h("a", { href: "#/triggers" }, "Manage triggers"),
          ] }) : null, review);
      } catch (error) {
        if (ctx.alive() && active === "triggers") replace(panel, errorCallout(error, { retry: () => triggersTab(current) }));
      }
    }

    async function changesTab(current) {
      if (current.parent === "new") {
        replace(panel, card({ body: emptyState({ icon: "commit", title: "First revision", body: "This revision created the workflow, so there is no parent to compare with." }) }));
        return;
      }
      replace(panel, card({ body: loading("Loading the parent revision…") }));
      try {
        const parent = await revision(current.parent);
        if (!ctx.alive() || active !== "changes") return;
        const compared = h("span", null, "Compared with parent ", h("a", { class: "mono", href: href.revision(recipe, parent.revision, "changes"), title: parent.revision }, shortId(parent.revision)));
        replace(
          panel,
          card({ title: "Plan and pins", subtitle: compared, body: planChanges(parent, current) }),
          card({ title: "Fixtures", body: fixtureChanges(parent.fixtures ?? {}, current.fixtures ?? {}) }),
          card({ title: "Source", body: diffView(parent.source, current.source) }),
        );
      } catch (error) {
        if (ctx.alive() && active === "changes") replace(panel, errorCallout(error, { retry: () => changesTab(current) }));
      }
    }

    replace(
      root,
      pageHeader({
        eyebrow: "Workflow",
        title: recipe,
        back: { href: "#/workflows", label: "Workflows" },
        subtitle: [
          "Head ",
          h("a", { class: "mono", href: href.revision(recipe, head), title: head }, shortId(head)),
          ` · ${plural(history.length, "revision")}`,
          workflow.deletedAt ? [" · Deleted ", timeAgo(workflow.deletedAt)] : null,
        ],
        actions,
      }),
      feedback,
      h(
        "div",
        { class: "split" },
        historyPanel(history, head, record.revision),
        h(
          "div",
          { class: "split-main" },
          h(
            "div",
            { class: "revision-heading" },
            h("h2", { class: "section-title" }, "Revision ", h("span", { class: "mono" }, shortId(record.revision, 12))),
            isHead ? badge("head", "accent", "The workflow's current revision") : badge("earlier revision", "neutral", "Still runnable while its pins remain valid"),
            h("span", { class: "muted" }, "published ", timeAgo(record.created), record.author ? ` by ${record.author}` : ""),
          ),
          tabList,
          panel,
        ),
      ),
    );
    renderTab();
  }

  function historyPanel(history, head, selected) {
    return card({
      title: "History",
      className: "history-card",
      body: h(
        "ol",
        { class: "history" },
        history.map((item) =>
          h(
            "li",
            null,
            h(
              "a",
              {
                href: href.revision(recipe, item.revision, ctx.query.get("tab")),
                class: ["history-item", item.revision === selected && "active"],
                "aria-current": item.revision === selected ? "page" : null,
              },
              h("span", { class: "history-dot", "aria-hidden": "true" }),
              h("span", { class: "history-main" }, h("span", { class: "mono strong", title: item.revision }, shortId(item.revision)), item.revision === head ? badge("head", "accent") : null),
              h("span", { class: "history-meta" }, timeAgo(item.created), item.author ? ` · ${item.author}` : ""),
            ),
          ),
        ),
      ),
    });
  }

  function planTab(record, onDiagram) {
    const lock = record.lock ?? {};
    const plan = lock.plan;
    const diagram = diagramView(plan, ctx.signal, record.lockText);
    onDiagram(diagram.dispose);
    let writes = null;
    let route = null;
    try {
      if (plan) {
        writes = writeSet(plan);
        route = routeFlow(plan);
      }
    } catch {
      // An unavailable or unsupported plan must not hide the other revision tabs.
    }
    return [
      card({
        title: "Summary",
        body: kv([
          ["Revision", idValue(record.revision, { full: true })],
          ["Parent", record.parent === "new" ? h("span", { class: "muted" }, "None, this revision created the workflow") : idValue(record.parent, { href: href.revision(recipe, record.parent) })],
          ["Published", [formatDateTime(record.created), record.author ? h("span", { class: "muted" }, ` by ${record.author}`) : null]],
          ["Plan digest", idValue(lock.planDigest, { length: 16 })],
          ["Source digest", idValue(lock.sourceDigest, { length: 16 })],
          ["Write steps", writes ? writeSetChips(writes) : h("span", { class: "muted" }, "Unavailable")],
          ["Toolchain", h("span", { class: "muted" }, `compiler ${lock.compilerVersion} · LangGraph ${lock.backendVersion}`)],
        ]),
      }),
      lock.diagnostics?.length
        ? callout(
            "info",
            "Compiler notes",
            h(
              "ul",
              { class: "plain-list" },
              lock.diagnostics.map((diagnostic) =>
                h(
                  "li",
                  null,
                  diagnosticLine(diagnostic),
                  describe(diagnostic.code).hint ? h("p", { class: "hint" }, describe(diagnostic.code).hint) : null,
                  diagnostic.source ? h("p", { class: "hint" }, `Source line ${diagnostic.source.line}, column ${diagnostic.source.column}`) : null,
                ),
              ),
            ),
          )
        : null,
      card({ title: "Workflow diagram", subtitle: "Routing for this published revision. Joins wait for all incoming steps.", body: diagram.element }),
      plan?.inputs ? card({ title: "Inputs", body: schemaTable(plan.inputs, { empty: "This workflow takes no inputs." }) }) : null,
      route ? card({ title: "Steps", subtitle: "Steps in compiler order. Branches may skip steps and forks may run steps together. Write steps require explicit authorization.", body: route }) : null,
    ];
  }

  // The revision with its lock and fixtures as the server wrote them.
  const asText = (record) => api.revisionText(recipe, record.revision, { signal: ctx.signal });

  function sourceTab(record) {
    return card({
      title: "workflow.py",
      subtitle: "The exact source stored with this revision. With its lock file beside it, orcheo validate, preview and test check it offline.",
      actions: [
        copyButton(record.source, "Copy source"),
        downloadButton(`${recipe}.py`, async () => record.source, "Download source"),
        downloadButton(`${recipe}.lock.json`, async () => (await asText(record)).lockText, "Download lock"),
        downloadButton(`${recipe}.defaults.json`, async () => (await asText(record)).defaultsText, "Download defaults"),
      ],
      body: codeView(record.source, { label: `Source of ${record.revision}` }),
    });
  }

  function fixturesTab(record) {
    const entries = Object.entries(record.fixtures ?? {}).sort(([a], [b]) => a.localeCompare(b));
    if (!entries.length) return card({ body: emptyState({ title: "No fixtures stored" }) });
    return [
      h("p", { class: "muted section-intro" }, "Publication ran every fixture against this exact plan and stored it with its inputs. Successful fixtures together reach every write step."),
      ...entries.map(([name, fixture]) => {
        const failure = fixture.expectFailure;
        return card({
          title: h("span", { class: "mono" }, name),
          headingLevel: 3,
          actions: [
            failure ? badge("expects failure", "warning") : badge("expects success", "success"),
            downloadButton(name, async () => (await asText(record)).fixtureTexts[name]),
          ],
          body: [
            kv([
              ["Inputs", expressionView(fixture.inputs)],
              ["Calls", fixture.expectCalls?.length ? h("span", { class: "call-chain" }, fixture.expectCalls.map((step, index) => [index ? " → " : "", chip(step)])) : h("span", { class: "muted" }, "No calls")],
              failure ? ["Expected failure", diagnosticLine(failure)] : ["Expected outputs", jsonView(fixture.expectOutputs, { label: "Expected outputs" })],
            ]),
            h("details", { class: "details" }, h("summary", null, "Fixture JSON"), jsonView(fixture, { label: `Fixture ${name}` })),
          ],
        });
      }),
    ];
  }

  function pinsTab(record) {
    const lock = record.lock ?? {};
    if (!lock.plan) return callout("warning", "Plan unavailable", "The source remains available in the Source tab.");
    const steps = flatSteps(lock.plan);
    return [
      card({
        title: "Step pins",
        subtitle: "Facts the source doesn't determine. Changing any pin requires accepting a new plan digest.",
        body: table({
          caption: "Step pins",
          columns: [
            { label: "Step", render: (step) => h("code", null, step.name) },
            { label: "Tool", render: (step) => [h("a", { class: "mono", href: href.tool(step.tool, step.pin.version) }, step.tool), h("span", { class: "muted" }, ` v${step.pin.version}`)] },
            { label: "Connection", render: (step) => h("span", { class: "cell-stack" }, h("code", null, step.pin.connection), idValue(step.pin.connectionId)) },
            { label: "Policy version", render: (step) => idValue(step.pin.policyVersion) },
            { label: "Contract", render: (step) => idValue(step.pin.contractFingerprint, { length: 12 }) },
            { label: "Manifest", render: (step) => idValue(step.pin.manifestDigest, { length: 12 }) },
          ],
          rows: steps,
        }),
      }),
      card({
        title: "Connections at publication",
        subtitle: "Safe summaries captured in the revision lock. Current settings are on the Connections page.",
        body: table({
          caption: "Connections at publication",
          columns: [
            { label: "Connection", render: (item) => idValue(item.id) },
            { label: "Package", render: (item) => h("code", null, item.package) },
            { label: "Enabled", render: (item) => (item.enabled ? badge("enabled", "success") : badge("disabled", "danger")) },
            { label: "Policy", render: (item) => (item.kind === "remote" ? remoteServer(item) : policySummary(item.policy)) },
            { label: "Allowed tools", render: (item) => (item.kind === "remote" ? remoteTools(item) : item.allowedTools.map((tool) => chip(tool))) },
          ],
          rows: Object.values(lock.connections ?? {}),
        }),
      }),
      card({
        title: "Lock",
        body: kv([
          ["Kind", lock.kind],
          ["Packages", (lock.manifests ?? []).map((manifest) => chip(`${manifest.package}@${manifest.version}`))],
          ["Service signature", idValue(lock.serviceSignature, { length: 16 })],
        ]),
      }),
    ];
  }

  load();
}

// A remote connection has a server and disabled tools where a local one has a
// policy and allowed tools.
function remoteServer(item) {
  return h(
    "span",
    { class: "cell-stack" },
    h("span", null, h("span", { class: "muted" }, "server: "), h("code", null, item.url)),
    h("span", null, h("span", { class: "muted" }, "sign-in: "), signInKind(item.auth)),
  );
}

function remoteTools(item) {
  if (!item.disabledTools.length) return "Every listed tool";
  return h("span", { class: "cell-stack" }, h("span", null, "Every listed tool except"), h("span", null, item.disabledTools.map((tool) => chip(tool))));
}

function planChanges(before, after) {
  if (!before.lock?.plan || !after.lock?.plan) return callout("warning", "Plan comparison unavailable");
  const a = Object.fromEntries(flatSteps(before.lock.plan).map((step) => [step.name, step]));
  const b = Object.fromEntries(flatSteps(after.lock.plan).map((step) => [step.name, step]));
  const names = [...new Set([...Object.keys(a), ...Object.keys(b)])].sort();
  const rows = [];
  for (const name of names) {
    const old = a[name];
    const next = b[name];
    if (!old) {
      rows.push({ step: name, change: "Step added", after: h("code", null, next.tool) });
      continue;
    }
    if (!next) {
      rows.push({ step: name, change: "Step removed", before: h("code", null, old.tool) });
      continue;
    }
    if (old.tool !== next.tool) rows.push({ step: name, change: "Tool", before: h("code", null, old.tool), after: h("code", null, next.tool) });
    for (const [field, label] of PIN_FIELDS) {
      if (old.pin?.[field] !== next.pin?.[field]) {
        rows.push({ step: name, change: label, before: pinValue(old.pin?.[field]), after: pinValue(next.pin?.[field]) });
      }
    }
    for (const key of [...new Set([...Object.keys(old.args), ...Object.keys(next.args)])].sort()) {
      if (JSON.stringify(old.args[key]) !== JSON.stringify(next.args[key])) {
        rows.push({
          step: name,
          change: h("span", null, "Argument ", h("code", null, key)),
          before: key in old.args ? expressionView(old.args[key]) : null,
          after: key in next.args ? expressionView(next.args[key]) : null,
        });
      }
    }
  }
  const routeChanged = JSON.stringify(a.route) !== JSON.stringify(b.route);
  const inputsChanged = JSON.stringify(a.inputs) !== JSON.stringify(b.inputs);
  const outputChanged = JSON.stringify(a.output) !== JSON.stringify(b.output);
  return [
    kv([
      ["Plan digest", before.lock.planDigest === after.lock.planDigest ? "Unchanged" : h("span", null, h("code", null, shortId(before.lock.planDigest, 12)), " → ", h("code", null, shortId(after.lock.planDigest, 12)))],
      ["Route", routeChanged ? h("span", null, h("code", null, a.route.join(" → ")), " became ", h("code", null, b.route.join(" → "))) : "Unchanged"],
      ["Inputs", inputsChanged ? "Changed, see the source diff" : "Unchanged"],
      ["Output", outputChanged ? h("span", null, expressionView(a.output), " became ", expressionView(b.output)) : "Unchanged"],
    ]),
    rows.length
      ? table({
          caption: "Step changes",
          columns: [
            { label: "Step", render: (row) => h("code", null, row.step) },
            { label: "Change", render: (row) => row.change },
            { label: "Before", render: (row) => row.before ?? h("span", { class: "muted" }, "—") },
            { label: "After", render: (row) => row.after ?? h("span", { class: "muted" }, "—") },
          ],
          rows,
        })
      : h("p", { class: "muted" }, "No step, argument or pin changed."),
  ];
}

function pinValue(value) {
  if (value === undefined || value === null) return null;
  return h("code", { title: String(value) }, String(value).length > 20 ? shortId(String(value), 12) : String(value));
}

function fixtureChanges(before, after) {
  const names = [...new Set([...Object.keys(before), ...Object.keys(after)])].sort();
  if (!names.length) return h("p", { class: "muted" }, "No fixtures.");
  return h(
    "ul",
    { class: "fixture-changes" },
    names.map((name) => {
      const status = !(name in before)
        ? badge("added", "success")
        : !(name in after)
          ? badge("removed", "danger")
          : JSON.stringify(before[name]) === JSON.stringify(after[name])
            ? badge("unchanged", "neutral")
            : badge("changed", "warning");
      return h("li", null, h("code", null, name), " ", status);
    }),
  );
}

