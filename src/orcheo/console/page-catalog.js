import { api } from "./api.js";
import { badge, card, codeView, effectBadge, emptyState, errorCallout, h, icon, jsonView, kv, loading, pageHeader, replace, schemaTable } from "./ui.js";
import { href } from "./views.js";

const POLICIES = {
  approved_repositories: "Each call's repository must be listed in the connection policy.",
  approved_extensions: "Each destination's file extension must be allowed by the connection policy.",
};

// Published manifests remain unchanged because their full content is pinned.
function displaySummary(entry) {
  if (entry.tool === "browser.run_script" && entry.version === "1.1.0") {
    return entry.contract.summary.replace("literal in the recipe;", "literal in the workflow;");
  }
  return entry.contract.summary;
}

export function mount(root, ctx) {
  ctx.setTitle("Catalog");
  const body = h("div", null, loading());
  root.append(
    pageHeader({
      title: "Catalog",
      subtitle: "Curated MCP tools that workflows can use. Package versions are immutable, and recommended versions resolve unpinned selectors.",
    }),
    body,
  );

  async function load() {
    try {
      const catalog = await api.packages({ signal: ctx.signal });
      if (ctx.alive()) render(entries(catalog));
    } catch (error) {
      if (ctx.alive()) replace(body, errorCallout(error, { retry: load }));
    }
  }

  function render(all) {
    if (!all.length) {
      replace(body, card({ body: emptyState({ icon: "catalog", title: "The catalog is empty" }) }));
      return;
    }
    const wanted = ctx.params.tool;
    const version = ctx.query.get("version");
    let selected =
      all.find((entry) => entry.tool === wanted && (!version || entry.version === version)) ??
      all.find((entry) => entry.tool === wanted) ??
      all.find((entry) => entry.recommended) ??
      all[0];
    const search = h("input", { type: "search", id: "catalog-search", class: "input", placeholder: "Search tools", autocomplete: "off", spellcheck: false, "aria-controls": "catalog-list" });
    const list = h("ul", { id: "catalog-list", class: "catalog-list", "aria-label": "Tools" });
    const detail = h("div", { class: "split-main" });

    const renderList = () => {
      const terms = search.value.toLowerCase().match(/[a-z0-9]+/g) ?? [];
      const matches = all.filter((entry) => terms.every((term) => `${entry.tool} ${entry.contract.summary} ${displaySummary(entry)}`.toLowerCase().includes(term)));
      replace(
        list,
        matches.length
          ? matches.map((entry) =>
              h(
                "li",
                null,
                h(
                  "a",
                  {
                    href: href.tool(entry.tool, entry.version),
                    class: ["catalog-item", entry === selected && "active"],
                    "aria-current": entry === selected ? "true" : null,
                    on: {
                      click: (event) => {
                        event.preventDefault();
                        selected = entry;
                        history.replaceState(null, "", href.tool(entry.tool, entry.version));
                        ctx.setTitle(entry.tool);
                        renderList();
                        renderDetail();
                      },
                    },
                  },
                  h("span", { class: "catalog-item-name mono" }, entry.tool),
                  h("span", { class: "catalog-item-meta" }, effectBadge(entry.contract.effect), h("span", { class: "muted mono" }, `v${entry.version}`), entry.recommended ? null : badge("not recommended", "neutral")),
                  h("span", { class: "catalog-item-summary" }, displaySummary(entry)),
                ),
              ),
            )
          : h("li", { class: "muted catalog-empty" }, "No tool matches."),
      );
    };

    const renderDetail = () => {
      const { contract } = selected;
      replace(
        detail,
        card({
          title: h("span", { class: "mono" }, selected.tool),
          subtitle: displaySummary(selected),
          actions: [effectBadge(contract.effect), selected.recommended ? badge("recommended", "accent") : badge(`v${selected.version}`, "neutral")],
          body: kv([
            ["Package", h("code", null, `${selected.package}@${selected.version}`)],
            ["Effect", contract.effect === "write" ? "Write: changes external state, so every run must authorize it" : "Read: does not change external state"],
            ["Policy", h("span", null, h("code", null, contract.policy), POLICIES[contract.policy] ? h("span", { class: "muted" }, ` · ${POLICIES[contract.policy]}`) : null)],
            ["Decoder", h("code", null, contract.decoder)],
            contract.upstreamFingerprint ? ["Upstream fingerprint", h("code", null, contract.upstreamFingerprint)] : undefined,
          ]),
        }),
        card({ title: "Arguments", headingLevel: 3, body: schemaTable(contract.arguments, { empty: "No arguments." }) }),
        card({ title: "Result", headingLevel: 3, body: schemaTable(contract.result) }),
        card({ title: "Example", headingLevel: 3, subtitle: "Declare the tool, then bind it to a named step.", body: codeView(contract.example, { label: `Example for ${selected.tool}` }) }),
        h("details", { class: "details" }, h("summary", null, "Contract JSON"), jsonView(contract, { label: `Contract of ${selected.tool}` })),
      );
    };

    search.addEventListener("input", renderList);
    replace(
      body,
      h(
        "div",
        { class: "split" },
        h(
          "div",
          { class: "card catalog-card" },
          h("div", { class: "catalog-search" }, h("label", { class: "visually-hidden", for: "catalog-search" }, "Search tools"), icon("search", { size: 16 }), search),
          list,
        ),
        detail,
      ),
    );
    ctx.setTitle(selected.tool);
    renderList();
    renderDetail();
  }

  load();
}

function entries(catalog) {
  const result = [];
  for (const manifest of catalog.manifests ?? []) {
    for (const [name, contract] of Object.entries(manifest.tools ?? {})) {
      result.push({
        tool: `${manifest.package}.${name}`,
        package: manifest.package,
        version: manifest.version,
        contract,
        recommended: catalog.recommended?.[manifest.package] === manifest.version,
      });
    }
  }
  return result.sort((a, b) => a.tool.localeCompare(b.tool) || Number(b.recommended) - Number(a.recommended) || b.version.localeCompare(a.version));
}
