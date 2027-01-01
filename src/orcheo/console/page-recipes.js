import { api } from "./api.js";
import { button, card, emptyState, errorCallout, h, loading, pageHeader, plural, replace, shortId, statePill, table, timeAgo } from "./ui.js";
import { href, writeSetChips } from "./views.js";

export function mount(root, ctx) {
  ctx.setTitle("Workflows");
  let loadSequence = 0;
  const body = h("div", null, loading());
  root.append(
    pageHeader({
      title: "Workflows",
      subtitle: "Published workflows, their head revisions and latest runs.",
      actions: ctx.can("publish") ? [button("New workflow", { kind: "primary", href: href.publish() })] : [],
    }),
    card({ body }),
  );

  async function load() {
    const sequence = ++loadSequence;
    replace(body, loading());
    try {
      const recipes = await api.workflows({ signal: ctx.signal });
      if (!ctx.alive() || sequence !== loadSequence) return;
      replace(body, render(recipes));
    } catch (error) {
      if (ctx.alive() && sequence === loadSequence) replace(body, errorCallout(error, { retry: load }));
    }
  }

  function render(recipes) {
    const columns = [
      { label: "Workflow", render: (item) => h("a", { class: "strong", href: href.recipe(item.recipe) }, item.recipe) },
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
      caption: "Workflows",
      columns,
      rows: recipes,
      empty: emptyState({
        icon: "recipes",
        title: "No workflows published yet",
        body: ctx.can("publish") ? "Choose New workflow to write one, check its plan and publish it." : "Someone with publish access can add one here, or an agent can.",
      }),
    });
  }

  load();
}
