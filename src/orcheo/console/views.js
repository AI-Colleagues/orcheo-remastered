// Orcheo-specific views shared by several pages.

import {
  badge,
  chip,
  durationBetween,
  effectBadge,
  expressionView,
  formatDuration,
  h,
  icon,
  isReference,
  jsonView,
  parseTime,
  shortId,
  statePill,
  table,
  timeAgo,
} from "./ui.js";

const enc = encodeURIComponent;

// The standard delivery header is implicit in the review. Keep the stored
// declaration intact for compilation, activation and promotion.
export function triggerReview(declaration) {
  if (!declaration || declaration.kind !== "webhook") return declaration ?? {};
  const review = { ...declaration };
  if (typeof review.delivery_header === "string" && review.delivery_header.toLowerCase() === "x-delivery-id") {
    delete review.delivery_header;
  }
  return review;
}

export function triggerReviews(declarations) {
  return Object.fromEntries(Object.entries(declarations ?? {}).map(([name, declaration]) => [name, triggerReview(declaration)]));
}

export const href = {
  recipe: (recipe) => `#/workflows/${enc(recipe)}`,
  revision: (recipe, revision, tab) => `#/workflows/${enc(recipe)}/revisions/${enc(revision)}${tab ? `?tab=${enc(tab)}` : ""}`,
  publish: (recipe, from) => (recipe ? `#/workflows/${enc(recipe)}/publish${from ? `?from=${enc(from)}` : ""}` : "#/publish"),
  launch: (recipe, revision, from) => `#/workflows/${enc(recipe)}/revisions/${enc(revision)}/run${from ? `?from=${enc(from)}` : ""}`,
  run: (id) => `#/runs/${enc(id)}`,
  runs: (filters = {}) => {
    const search = new URLSearchParams(Object.entries(filters).filter(([, value]) => value)).toString();
    return `#/runs${search ? `?${search}` : ""}`;
  },
  tool: (tool, version) => `#/catalog/${enc(tool)}${version ? `?version=${enc(version)}` : ""}`,
};

export const ACTIVE_STATES = new Set(["queued", "running"]);

// How a remote connection signs in to its server.
export const signInKind = (auth) => (auth === "oauth" ? "OAuth" : auth === "token" ? "Access token" : "None");

// True when the step's call never left Orcheo, so the step changed nothing.
// Older records lack `sent`; a failed step without a start time was never
// reserved, so it was never sent either.
export function notSent(step) {
  if (step.sent !== undefined) return step.sent === false;
  return step.diagnostic?.code === "DISPATCH_WITHHELD" || (step.state === "failed" && !step.started);
}

export function runDuration(run) {
  if (run.started) return durationBetween(run.started, run.finished);
  if (run.finished) return null;
  return durationBetween(run.created);
}

export function stepBar(run) {
  // The service lists consequential writes first; the bar shows execution order.
  const started = (step) => parseTime(step.started)?.getTime() ?? Infinity;
  const steps = [...(run.steps ?? [])].sort((a, b) => started(a) - started(b));
  if (!steps.length) return h("span", { class: "muted" }, ACTIVE_STATES.has(run.state) ? "Waiting" : "—");
  const summary = steps.map((step) => `${step.step}: ${step.state}${step.state === "failed" && notSent(step) ? " (not sent)" : ""}`).join(", ");
  return h(
    "span",
    { class: "stepbar", role: "img", "aria-label": `Steps: ${summary}`, title: summary },
    steps.map((step) => h("span", { class: ["stepbar-seg", `seg-${step.state}`] })),
  );
}

export function runsTable(runs, { showRecipe = true, empty } = {}) {
  const columns = [
    {
      label: "Run",
      render: (run) => [
        h("a", { class: "mono strong", href: href.run(run.id), title: run.id }, shortId(run.id)),
        run.cancelRequested && ACTIVE_STATES.has(run.state) ? [" ", badge("cancelling", "warning")] : null,
      ],
    },
    showRecipe
      ? {
          label: "Workflow",
          render: (run) => recipeRef(run.recipe, run.revision),
        }
      : {
          label: "Revision",
          render: (run) => h("a", { class: "mono", href: href.revision(run.recipe, run.revision), title: run.revision }, shortId(run.revision)),
        },
    { label: "State", render: (run) => statePill(run.state) },
    { label: "Steps", render: (run) => stepBar(run) },
    { label: "Submitted", render: (run) => timeAgo(run.created) },
    { label: "Duration", className: "numeric", render: (run) => formatDuration(runDuration(run)) },
  ];
  return table({ columns, rows: runs, empty, caption: "Runs", rowClass: (run) => (run.state === "unknown" ? "row-attention" : null) });
}

export function recipeRef(recipe, revision) {
  return h(
    "span",
    { class: "recipe-ref" },
    h("a", { href: href.recipe(recipe) }, recipe),
    // Wraps only between the name and the revision, never inside either.
    h("span", null, h("span", { class: "muted" }, "@"), h("a", { class: "mono", href: href.revision(recipe, revision), title: revision }, shortId(revision))),
  );
}

// The execution route of a compiled plan, from START to END.
//
// `values` optionally maps each step to resolved arguments from a preview.
export function routeFlow(plan, { values } = {}) {
  const inputs = Object.keys(plan.inputs?.properties ?? {});
  const list = h("ol", { class: "flow" });
  list.append(
    h(
      "li",
      { class: "flow-terminal" },
      h("span", { class: "flow-node flow-node-start" }, "START"),
      inputs.length ? h("span", { class: "muted" }, "inputs ", inputs.map((name, index) => [index ? ", " : "", h("code", null, name)])) : h("span", { class: "muted" }, "no inputs"),
    ),
  );
  plan.route.forEach((name, index) => {
    const step = plan.steps[name];
    if (step.each) {
      list.append(h("li", { class: "flow-step" },
        h("div", { class: "flow-card" },
          h("div", { class: "flow-step-header" }, h("span", { class: "flow-name mono" }, name),
            h("span", null, "For each item")),
          h("p", null, `Up to ${step.each.concurrency} concurrent items`),
          h("details", null, h("summary", null, "Child graph"), routeFlow(step.each.plan)))));
      return;
    }
    const args = values?.[name] ?? step.args;
    list.append(
      h(
        "li",
        { class: ["flow-step", step.effect === "write" && "flow-step-write"] },
        h(
          "div",
          { class: "flow-card" },
          h(
          "div",
          { class: "flow-step-header" },
          h("span", { class: "flow-index", "aria-hidden": "true" }, String(index + 1)),
          h("span", { class: "flow-name mono" }, name),
          effectBadge(step.effect),
          h("a", { class: "mono flow-tool", href: href.tool(step.tool, step.pin?.version) }, step.tool),
          step.pin?.version ? h("span", { class: "muted mono" }, `v${step.pin.version}`) : null,
        ),
        h(
          "p",
          { class: "flow-meta" },
          icon("connections", { size: 14 }),
          " via ",
          h("code", null, step.pin?.connection ?? step.selector?.connection ?? step.tool.split(".")[0]),
          step.pin?.connectionId ? [" → ", h("code", { title: step.pin.connectionId }, shortId(step.pin.connectionId))] : null,
          step.pin?.policyVersion ? [h("span", { class: "muted" }, " · policy "), h("code", { title: step.pin.policyVersion }, shortId(step.pin.policyVersion))] : null,
        ),
        argumentList(args),
        ),
      ),
    );
  });
  list.append(
    h(
      "li",
      { class: "flow-terminal" },
      h("span", { class: "flow-node flow-node-end" }, "END"),
      outputSummary(plan.output),
    ),
  );
  return list;
}

export function argumentList(args) {
  const entries = Object.entries(args ?? {});
  if (!entries.length) return h("p", { class: "muted flow-args-empty" }, "No arguments");
  return h(
    "dl",
    { class: "flow-args" },
    entries.map(([key, value]) => [h("dt", null, h("code", null, key)), h("dd", null, isLiteralTree(value) ? literalValue(value) : expressionView(value))]),
  );
}

function isLiteralTree(value) {
  if (isReference(value)) return false;
  if (Array.isArray(value)) return value.every(isLiteralTree);
  if (value && typeof value === "object") return !("$object" in value) && Object.values(value).every(isLiteralTree);
  return true;
}

function literalValue(value) {
  if (value !== null && typeof value === "object") return jsonView(value, { label: "Argument value" });
  return expressionView(value);
}

function outputSummary(output) {
  if (output && typeof output === "object" && !Array.isArray(output) && !isReference(output) && !("$object" in output)) {
    const entries = Object.entries(output);
    if (!entries.length) return h("span", { class: "muted" }, "no output");
    return h("span", { class: "flow-output" }, h("span", { class: "muted" }, "output "), entries.map(([key, value], index) => [index ? ", " : "", h("code", null, key), " = ", expressionView(value)]));
  }
  return h("span", { class: "flow-output" }, h("span", { class: "muted" }, "output "), expressionView(output));
}

export function writeSetChips(writeSet) {
  if (!writeSet?.length) return h("span", { class: "muted" }, "read-only");
  return writeSet.map((step) => chip(writeLabel(step), { title: "Write step" }));
}

export function writeLabel(step) {
  return typeof step === "string" ? step : `${step.path.join("/")} (up to ${step.limit})`;
}

export function writePath(step) {
  return typeof step === "string" ? step : step.path.join("/");
}

export function flatSteps(plan, prefix = []) {
  return plan.route.flatMap((name) => {
    const step = plan.steps[name];
    const path = [...prefix, name];
    return step.each ? flatSteps(step.each.plan, path) : [{ name: path.join("/"), ...step }];
  });
}

export function writeSet(plan, prefix = []) {
  return plan.route.flatMap((name) => {
    const step = plan.steps[name];
    const path = [...prefix, name];
    if (step.each) return writeSet(step.each.plan, path);
    if (step.effect !== "write") return [];
    return [path.length === 1 ? name : { path, limit: Math.min(10000, 100 ** (path.length - 1)) }];
  });
}

export function policySummary(policy) {
  if (!policy || typeof policy !== "object") return h("span", { class: "muted" }, "—");
  const entries = Object.entries(policy);
  if (!entries.length) return h("span", { class: "muted" }, "No restrictions");
  return h(
    "span",
    { class: "cell-stack" },
    entries.map(([key, value]) =>
      h("span", null, h("span", { class: "muted" }, `${key}: `), Array.isArray(value) ? (value.length ? value.map((item) => chip(String(item))) : h("span", { class: "muted" }, "none")) : h("code", null, JSON.stringify(value))),
    ),
  );
}
