import { api } from "./api.js";
import { button, callout, card, emptyState, errorCallout, h, icon, loading, pageHeader, plural, replace, shortId, statePill, table, timeAgo } from "./ui.js";
import { ACTIVE_STATES, href, runsTable } from "./views.js";

export function mount(root, ctx) {
  ctx.setTitle("Overview");
  const stats = h("div", { class: "stats" }, loading());
  const attention = h("div");
  const recent = h("div", null, loading());
  const recipes = h("div", null, loading());
  let active = false;

  const refresh = button("Refresh", { size: "sm", iconName: "refresh", onClick: () => load() });
  root.append(
    pageHeader({ title: "Overview", subtitle: h("span", null, "Workspace ", h("code", null, ctx.status.workspace)), actions: refresh }),
    stats,
    attention,
    h("div", { class: "grid-2" }, card({ title: "Recent runs", actions: h("a", { href: "#/runs" }, "All runs"), body: recent }), card({ title: "Workflows", actions: h("a", { href: "#/workflows" }, "All workflows"), body: recipes })),
  );

  async function load() {
    const options = { signal: ctx.signal };
    const [recipeList, runPage, unknownPage, connectionList] = await Promise.allSettled([
      api.recipes(options),
      api.runs({ limit: 50 }, options),
      api.runs({ state: "unknown", limit: 10 }, options),
      api.connections(options),
    ]);
    if (!ctx.alive()) return;
    const status = await ctx.refreshStatus();
    if (!ctx.alive()) return;
    renderStats(status, recipeList, runPage, connectionList);
    renderAttention(unknownPage);
    renderRecent(runPage);
    renderRecipes(recipeList);
    active = runPage.status === "fulfilled" && runPage.value.runs.some((run) => ACTIVE_STATES.has(run.state));
  }

  function renderStats(status, recipeList, runPage, connectionList) {
    const execution = !status.verified
      ? ["History unverified", "Execution is blocked until recovery", "danger"]
      : status.paused
        ? ["Paused", "Queued runs wait for resume", "warning"]
        : ["Active", "The worker may dispatch queued runs", "success"];
    const items = [stat("Execution", execution[0], execution[1], "#/workspace", execution[2])];
    if (recipeList.status === "fulfilled") {
      const revisions = recipeList.value.reduce((sum, item) => sum + item.revisions, 0);
      items.push(stat("Workflows", String(recipeList.value.length), plural(revisions, "published revision"), "#/workflows"));
    } else {
      items.push(stat("Workflows", "—", "Unavailable", "#/workflows"));
    }
    if (runPage.status === "fulfilled") {
      const runs = runPage.value.runs;
      const count = (state) => runs.filter((run) => run.state === state).length;
      const activeCount = count("queued") + count("running");
      const detail = `${count("succeeded")} succeeded · ${count("failed") + count("cancelled")} failed or cancelled`;
      items.push(stat(runs.length >= 50 ? "Last 50 runs" : "Runs", String(runs.length), activeCount ? `${activeCount} active · ${detail}` : detail, "#/runs"));
    } else {
      items.push(stat("Runs", "—", "Unavailable", "#/runs"));
    }
    if (connectionList.status === "fulfilled") {
      const enabled = connectionList.value.filter((item) => item.enabled).length;
      items.push(stat("Connections", String(connectionList.value.length), `${enabled} enabled`, "#/connections"));
    } else {
      items.push(stat("Connections", "—", "Unavailable", "#/connections"));
    }
    replace(stats, items);
  }

  function renderAttention(unknownPage) {
    if (unknownPage.status !== "fulfilled") {
      replace(attention, errorCallout(unknownPage.reason));
      return;
    }
    const runs = unknownPage.value.runs;
    if (!runs.length) {
      replace(attention);
      return;
    }
    replace(
      attention,
      callout(
        "danger",
        `${plural(runs.length, "run")} with an unknown write outcome`,
        h("p", null, "A write may or may not have taken effect. Inspect each destination and reconcile it manually. Orcheo never replays an unknown write."),
        h(
          "ul",
          { class: "attention-list" },
          runs.map((run) =>
            h(
              "li",
              null,
              h("a", { class: "mono", href: href.run(run.id) }, shortId(run.id)),
              " ",
              h("span", { class: "muted" }, run.recipe),
              " · ",
              timeAgo(run.finished ?? run.created),
            ),
          ),
        ),
        unknownPage.value.next ? h("p", null, h("a", { href: href.runs({ state: "unknown" }) }, "View all")) : null,
      ),
    );
  }

  function renderRecent(runPage) {
    if (runPage.status !== "fulfilled") {
      replace(recent, errorCallout(runPage.reason, { retry: load }));
      return;
    }
    replace(
      recent,
      runsTable(runPage.value.runs.slice(0, 8), {
        empty: emptyState({ icon: "runs", title: "No runs yet", body: "Runs appear here after a revision is submitted." }),
      }),
    );
  }

  function renderRecipes(recipeList) {
    if (recipeList.status !== "fulfilled") {
      replace(recipes, errorCallout(recipeList.reason, { retry: load }));
      return;
    }
    replace(
      recipes,
      table({
        caption: "Workflows",
        columns: [
          { label: "Workflow", render: (item) => h("a", { class: "strong", href: href.recipe(item.recipe) }, item.recipe) },
          { label: "Head", render: (item) => h("a", { class: "mono", href: href.revision(item.recipe, item.head), title: item.head }, shortId(item.head)) },
          { label: "Last run", render: (item) => (item.lastRun ? h("a", { href: href.run(item.lastRun.id), class: "plain-link" }, statePill(item.lastRun.state)) : h("span", { class: "muted" }, "Never run")) },
          { label: "Updated", render: (item) => timeAgo(item.updated) },
        ],
        rows: recipeList.value.slice(0, 8),
        empty: emptyState({ icon: "recipes", title: "No workflows yet", body: "Publish a reviewed workflow from the Workflows page." }),
      }),
    );
  }

  load().catch((error) => {
    if (ctx.alive()) replace(stats, errorCallout(error, { retry: load }));
  });
  ctx.poll(() => (active ? load() : undefined), 5000);
}

function stat(label, value, detail, link, tone) {
  return h(
    "a",
    { class: ["stat", tone && `stat-${tone}`], href: link },
    h("span", { class: "stat-label" }, label),
    h("span", { class: "stat-value" }, tone ? h("span", { class: "stat-dot", "aria-hidden": "true" }) : null, value),
    h("span", { class: "stat-detail" }, detail),
    h("span", { class: "stat-arrow", "aria-hidden": "true" }, icon("chevron", { size: 14 })),
  );
}
