import { api } from "./api.js";
import { button, card, emptyState, errorCallout, h, loading, pageHeader, plural, replace, shortId, statePill, table, timeAgo } from "./ui.js";
import { href, writeSetChips } from "./views.js";

export function mount(root, ctx) {
  ctx.setTitle("Recipes");
  const body = h("div", null, loading());
  root.append(
    pageHeader({
      title: "Recipes",
      subtitle: "Published recipes, their head revisions and latest runs. Authors publish revisions with the orcheo CLI.",
    }),
    card({ body }),
  );

  async function load() {
    replace(body, loading());
    try {
      const recipes = await api.recipes({ signal: ctx.signal });
      if (!ctx.alive()) return;
      replace(body, render(recipes));
    } catch (error) {
      if (ctx.alive()) replace(body, errorCallout(error, { retry: load }));
    }
  }

  function render(recipes) {
    const columns = [
      { label: "Recipe", render: (item) => h("a", { class: "strong", href: href.recipe(item.recipe) }, item.recipe) },
      {
        label: "Head revision",
        render: (item) =>
          h(
            "span",
            { class: "cell-stack" },
            h("a", { class: "mono", href: href.revision(item.recipe, item.head), title: item.head }, shortId(item.head)),
            h("span", { class: "muted" }, plural(item.revisions, "revision")),
          ),
      },
      { label: "Steps", className: "numeric", render: (item) => String(item.steps) },
      { label: "Writes", render: (item) => writeSetChips(item.writeSet) },
      { label: "Updated", render: (item) => h("span", { class: "cell-stack" }, timeAgo(item.updated), item.author ? h("span", { class: "muted" }, `by ${item.author}`) : null) },
      {
        label: "Last run",
        render: (item) =>
          item.lastRun
            ? h("span", { class: "cell-stack" }, h("a", { href: href.run(item.lastRun.id), class: "plain-link" }, statePill(item.lastRun.state)), timeAgo(item.lastRun.created))
            : h("span", { class: "muted" }, "Never run"),
      },
    ];
    if (ctx.can("execute")) {
      columns.push({
        label: "Actions",
        className: "actions-cell",
        render: (item) => button("Run", { size: "sm", iconName: "play", href: href.launch(item.recipe, item.head), title: `Run ${item.recipe}@${item.head}` }),
      });
    }
    return table({
      caption: "Recipes",
      columns,
      rows: recipes,
      empty: emptyState({
        icon: "recipes",
        title: "No recipes published yet",
        body: "Review a recipe's plan and fixtures locally, then publish it with orcheo publish.",
      }),
    });
  }

  load();
}
