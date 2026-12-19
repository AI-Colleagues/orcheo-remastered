import { api } from "./api.js";
import { badge, callout, card, chip, emptyState, errorCallout, h, idValue, kv, loading, pageHeader, replace } from "./ui.js";
import { href, policySummary } from "./views.js";

export function mount(root, ctx) {
  ctx.setTitle("Connections");
  const body = h("div", null, loading());
  root.append(
    pageHeader({
      title: "Connections",
      subtitle: "Each alias names one connection: a server, the tools it may call, and its reviewed restrictions. Credentials and launch settings are never shown.",
    }),
    callout(
      "info",
      null,
      h("p", null, "Connections change only from a reviewed file with ", h("code", null, "orcheo connections apply"), ". A change that blocks published revisions requires accepting its impact digest."),
    ),
    body,
  );

  async function load() {
    try {
      const connections = await api.connections({ signal: ctx.signal });
      if (!ctx.alive()) return;
      replace(
        body,
        connections.length
          ? h("div", { class: "connection-grid" }, connections.map(connectionCard))
          : card({ body: emptyState({ icon: "connections", title: "No connections configured", body: "An administrator applies reviewed connections on the host." }) }),
      );
    } catch (error) {
      if (ctx.alive()) replace(body, errorCallout(error, { retry: load }));
    }
  }

  load();
}

function connectionCard(connection) {
  return card({
    title: h("span", { class: "mono" }, connection.alias),
    subtitle: h("span", null, "Package ", h("code", null, connection.package)),
    actions: connection.enabled ? badge("enabled", "success") : badge("disabled", "danger"),
    className: connection.enabled ? null : "card-muted",
    body: kv([
      ["Connection ID", idValue(connection.id)],
      ["Policy version", idValue(connection.policyVersion)],
      ["Allowed tools", connection.allowedTools.map((tool) => h("a", { class: "plain-link", href: href.tool(tool) }, chip(tool)))],
      ["Restrictions", policySummary(connection.policy)],
    ]),
  });
}
