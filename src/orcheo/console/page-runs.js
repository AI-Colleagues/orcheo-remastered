import { api } from "./api.js";
import { button, callout, card, emptyState, errorCallout, h, loading, pageHeader, plural, replace } from "./ui.js";
import { ACTIVE_STATES, runsTable } from "./views.js";

const STATES = [
  ["queued", "Queued"],
  ["running", "Running"],
  ["succeeded", "Succeeded"],
  ["failed", "Failed"],
  ["cancelled", "Cancelled"],
  ["unknown", "Unknown outcome"],
];
const PAGE_SIZE = 25;

export function mount(root, ctx) {
  ctx.setTitle("Runs");
  const filters = {
    recipe: ctx.query.get("recipe") ?? "",
    state: STATES.some(([value]) => value === ctx.query.get("state")) ? ctx.query.get("state") : "",
  };
  const recipeSelect = h("select", { id: "filter-recipe", class: "select" }, h("option", { value: "" }, "All workflows"));
  if (filters.recipe) recipeSelect.append(h("option", { value: filters.recipe, selected: true }, filters.recipe));
  const stateSelect = h(
    "select",
    { id: "filter-state", class: "select" },
    h("option", { value: "" }, "All states"),
    STATES.map(([value, label]) => h("option", { value, selected: value === filters.state }, label)),
  );
  const body = h("div", null, loading());
  const footer = h("div", { class: "load-more" });
  let runs = [];
  let next = null;
  let pagedBeyondFirst = false;
  // Only the latest request may render, so a slow response for an earlier
  // filter can't replace newer results.
  let generation = 0;

  const onFilter = () => {
    filters.recipe = recipeSelect.value;
    filters.state = stateSelect.value;
    ctx.setQuery(filters);
    loadFirst();
  };
  recipeSelect.addEventListener("change", onFilter);
  stateSelect.addEventListener("change", onFilter);

  root.append(
    pageHeader({
      title: "Runs",
      subtitle: "Every submitted run, newest first. Inputs and outputs stay private; open a run to see its authorized outputs.",
      actions: button("Refresh", { size: "sm", iconName: "refresh", onClick: () => loadFirst() }),
    }),
    card({
      body: [
        h(
          "div",
          { class: "filters" },
          h("div", { class: "filter" }, h("label", { class: "label", for: "filter-recipe" }, "Workflow"), recipeSelect),
          h("div", { class: "filter" }, h("label", { class: "label", for: "filter-state" }, "State"), stateSelect),
        ),
        body,
        footer,
      ],
    }),
  );

  api
    .recipes({ signal: ctx.signal })
    .then((recipes) => {
      if (!ctx.alive()) return;
      for (const item of recipes) {
        if (item.recipe !== filters.recipe) recipeSelect.append(h("option", { value: item.recipe }, item.recipe));
      }
    })
    .catch(() => {
      // The filter still works with a recipe named in the URL.
    });

  function query(before) {
    return { recipe: filters.recipe || undefined, state: filters.state || undefined, limit: PAGE_SIZE, before };
  }

  async function loadFirst({ quiet = false } = {}) {
    const current = ++generation;
    if (!quiet) {
      replace(body, loading());
      replace(footer);
    }
    try {
      const page = await api.runs(query(), { signal: ctx.signal });
      if (!ctx.alive() || current !== generation) return;
      runs = page.runs;
      next = page.next;
      pagedBeyondFirst = false;
      render(page.recoveryStatus);
    } catch (error) {
      if (ctx.alive() && current === generation && !quiet) replace(body, errorCallout(error, { retry: () => loadFirst() }));
    }
  }

  async function loadMore() {
    const current = ++generation;
    replace(footer, loading("Loading more runs…"));
    try {
      const page = await api.runs(query(next), { signal: ctx.signal });
      if (!ctx.alive() || current !== generation) return;
      runs = runs.concat(page.runs);
      next = page.next;
      pagedBeyondFirst = true;
      render(page.recoveryStatus);
    } catch (error) {
      if (ctx.alive() && current === generation) replace(footer, errorCallout(error, { retry: loadMore }));
    }
  }

  function render(recoveryStatus) {
    const filtered = Boolean(filters.recipe || filters.state);
    replace(
      body,
      recoveryStatus === "unverified_snapshot"
        ? callout("warning", "Showing a restored snapshot", h("p", null, "History is unverified, so these records may not reflect the latest state."))
        : null,
      runsTable(runs, {
        empty: emptyState({
          icon: "runs",
          title: filtered ? "No runs match these filters" : "No runs yet",
          body: filtered ? "Try another workflow or state." : "Open a workflow revision and choose Run to submit one.",
        }),
      }),
    );
    replace(
      footer,
      next
        ? button("Load more", { onClick: loadMore })
        : runs.length > PAGE_SIZE
          ? h("p", { class: "muted" }, `Showing all ${plural(runs.length, "run")}`)
          : null,
    );
  }

  loadFirst();
  ctx.poll(() => {
    if (!pagedBeyondFirst && runs.some((run) => ACTIVE_STATES.has(run.state))) return loadFirst({ quiet: true });
    return undefined;
  }, 4000);
}
