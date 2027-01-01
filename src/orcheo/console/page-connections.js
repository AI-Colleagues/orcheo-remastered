// Connections: the reviewed local servers applied on the host, and remote
// MCP servers that an administrator adds, signs in to and changes here.
//
// A remote sign-in leaves the console for the provider and comes back to
// /connections/callback, which this tab finishes with its own session.

import { api } from "./api.js";
import {
  badge,
  button,
  callout,
  card,
  chip,
  confirmDialog,
  copyButton,
  effectBadge,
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
import { href, policySummary, signInKind } from "./views.js";

export function mount(root, ctx) {
  if (location.hash.startsWith("#/connections/callback")) return callback(root, ctx);
  ctx.setTitle("Connections");
  const admin = ctx.can("administer");
  const body = h("div", null, loading());
  const adder = h("div");
  const expanded = new Set();
  const refreshResults = new Map();
  root.append(
    pageHeader({
      title: "Connections",
      subtitle: "Each alias names one connection: a server and the tools workflows may call through it. Credentials are never shown.",
      actions: [
        button("Refresh", { size: "sm", iconName: "refresh", onClick: () => load() }),
        admin ? button("Connect Stalwart", { size: "sm", onClick: () => openStalwart() }) : null,
        admin ? button("Add local server", { size: "sm", onClick: () => openLocalAdder() }) : null,
        admin ? button("Add remote server", { size: "sm", kind: "primary", iconName: "connections", onClick: () => openAdder() }) : null,
      ],
    }),
    callout(
      "info",
      null,
      h("p", null, "Remote servers are added and signed in to here; a tool is a write unless the server marks it read-only. Local servers are registered on the host. Administrators can bind workspace secrets to credentialed local connections here. A change that blocks published revisions needs its impact accepted."),
    ),
    adder,
    body,
  );

  async function load() {
    try {
      const connections = await api.connections({ signal: ctx.signal });
      if (!ctx.alive()) return;
      const remote = connections.filter((c) => c.kind === "remote");
      const builtin = connections.filter((c) => c.kind === "builtin");
      const local = connections.filter((c) => c.kind !== "remote" && c.kind !== "builtin");
      replace(
        body,
        connections.length
          ? [
              builtin.length || local.length ? h("h2", { class: "section-title" }, "Local servers") : null,
              builtin.length ? h("div", { class: "connection-grid" }, builtin.map((c) => localCard(c))) : null,
              local.length ? h("div", { class: "connection-grid" }, local.map((c) => localCard(c))) : null,
              remote.length ? h("h2", { class: "section-title" }, "Remote servers") : null,
              remote.length ? h("div", { class: "connection-grid" }, remote.map((c) => remoteCard(c))) : null,
            ]
          : card({ body: emptyState({ icon: "connections", title: "No connections yet", body: admin ? "Add a remote server, or apply reviewed local connections on the host." : "An administrator adds connections." }) }),
      );
    } catch (error) {
      if (ctx.alive()) replace(body, errorCallout(error, { retry: load }));
    }
  }

  function openStalwart() {
    const issuer = h("input", { class: "input mono", type: "url", placeholder: "https://mail.example.com" });
    const status = h("div", { "aria-live": "polite" });
    const submit = button("Connect and sign in", { kind: "primary" });
    submit.addEventListener("click", async () => {
      submit.disabled = true;
      try {
        const connection = await api.addStalwart({ issuer: issuer.value.trim() }, { signal: ctx.signal });
        if (ctx.alive()) await signIn(connection, status);
      } catch (error) {
        if (ctx.alive()) replace(status, errorCallout(error));
        submit.disabled = false;
      }
    });
    replace(adder, card({
      title: "Connect a Stalwart mailbox",
      subtitle: "Enter the Stalwart server URL. After consent, confirm the detected mailbox.",
      actions: button("Cancel", { size: "sm", onClick: () => replace(adder) }),
      body: [field("Stalwart URL", issuer), submit, status],
    }));
    adder.scrollIntoView({ block: "nearest" });
  }

  function openLocalAdder() {
    const name = h("input", { class: "input mono", placeholder: "myserver" });
    const executable = h("input", { class: "input mono", placeholder: "/opt/myserver/bin/server" });
    const argumentsInput = h("textarea", { class: "input mono", rows: 3, placeholder: "One argument per line" });
    const preview = h("div", { "aria-live": "polite" });
    const quote = (value) => "'" + value.replaceAll("'", "'\\''") + "'";
    function updatePreview() {
      const packageName = name.value.trim();
      const path = executable.value.trim();
      if (!/^[a-z][a-z0-9_-]*$/.test(packageName) || !path.startsWith("/")) {
        replace(preview, h("p", { class: "hint" }, "Enter a package name and an absolute executable path."));
        return;
      }
      const argv = argumentsInput.value.split("\n").filter((part) => part.length);
      const command = ["orcheo servers add", packageName, "--", quote(path), ...argv.map(quote)].join(" ");
      replace(preview, h("code", null, command), copyButton(command, "Copy host command"));
    }
    for (const input of [name, executable, argumentsInput]) input.addEventListener("input", updatePreview);
    replace(adder, card({
      title: "Add a local server",
      subtitle: "Run the command on the Orcheo host to discover and review tools. The host command requires an administrator grant and access to the profile file.",
      actions: button("Cancel", { size: "sm", onClick: () => replace(adder) }),
      body: [field("Package name", name), field("Executable path", executable),
        field("Arguments", argumentsInput), preview,
        h("p", { class: "hint" }, "Use the host CLI options for network access, credentials or additional artifacts. Refresh this page after registration.")],
    }));
    updatePreview();
    adder.scrollIntoView({ block: "nearest" });
  }

  function openAdder() {
    replace(adder, adderCard(ctx, () => replace(adder), (connection) => {
      replace(adder);
      load();
      if (connection.auth === "oauth") signIn(connection);
      else toast("Connection added", "success");
    }));
    adder.scrollIntoView({ block: "nearest" });
  }

  function remoteCard(connection) {
    const tools = h("div", { class: "connection-panel" });
    const feedback = h("div", { class: "connection-panel", "aria-live": "polite" },
      refreshResults.has(connection.id) ? refreshNotice(refreshResults.get(connection.id)) : null);
    const more = admin ? [
      ["Rename", () => rename(connection)],
      ["Disconnect", () => disconnect(connection), "danger"],
      ["Remove", () => remove(connection), "danger"],
    ] : [];
    return connectionCard(connection, {
      provider: `Remote · ${hostOf(connection.url)}`,
      count: connection.snapshot?.tools,
      expanded,
      details: [
        kv([
          ["Connection ID", idValue(connection.id, { full: true })],
          ["Package", h("code", null, connection.package)],
          ["Server URL", h("span", { class: "connection-value" },
            h("code", null, connection.url), copyButton(connection.url, "Copy server URL"))],
          ...(connection.stalwartMailbox ? [
            ["Stalwart mailbox", connection.stalwartMailbox.email
              ? h("span", { class: "connection-value" }, connection.stalwartMailbox.email,
                  copyButton(connection.stalwartMailbox.email, "Copy mailbox address"))
              : connection.stalwartMailbox.pending ? "Pending confirmation" : "Address unavailable"],
          ] : []),
          ...(connection.directMailbox ? [
            ["Workspace", idValue(connection.directMailbox.workspaceId, { full: true })],
            ["Mailbox ID", idValue(connection.directMailbox.mailboxId, { full: true })],
          ] : []),
          ...(connection.mailbox ? [
            ["Workspace", idValue(connection.mailbox.workspaceId, { full: true })],
            ["Mailbox ID", idValue(connection.mailbox.mailboxId, { full: true })],
            ["Mailbox policy", idValue(connection.mailbox.adapterPolicyVersion, { full: true })],
          ] : []),
          ["Sign-in", signInKind(connection.auth)],
          [
            "Tools",
            connection.snapshot
              ? h("span", null, `${connection.snapshot.tools} listed `, h("span", { class: "hint", title: formatDateTime(connection.snapshot.listed) }, timeAgo(connection.snapshot.listed)))
              : h("span", { class: "hint" }, "Not listed yet"),
          ],
          ["Disabled tools", connection.disabledTools?.length ? connection.disabledTools.map((tool) => chip(tool)) : h("span", { class: "hint" }, "None")],
        ]),
      ],
      actions: [
        button("Tools", { size: "sm", onClick: () => showTools(connection, tools) }),
        admin && connection.auth === "oauth" ? button(connection.signIn === "active" ? "Sign in again" : "Sign in", { size: "sm", kind: connection.signIn === "active" ? "default" : "primary", iconName: "key", onClick: () => signIn(connection, feedback) }) : null,
        admin && connection.auth === "token" ? button("Replace token", { size: "sm", kind: connection.signIn === "active" ? "default" : "primary", iconName: "key", onClick: () => replaceToken(connection, feedback) }) : null,
        admin ? button("Refresh tools", { size: "sm", iconName: "refresh", onClick: () => relist(connection, feedback) }) : null,
        admin && !connection.enabled ? button("Enable", { size: "sm", onClick: () => update(connection, { enabled: true }, "Connection enabled") }) : null,
      ],
      more,
      after: [feedback, tools],
    });
  }

  function localCard(connection) {
    const tools = h("div", { class: "connection-panel" });
    const allowed = connection.allowedTools ?? [];
    const links = allowed.map((tool) => h("a", { class: "plain-link", href: href.tool(tool) }, h("code", null, tool)));
    const secretStatus = connection.secretBindingStatus;
    const needsSecrets = secretStatus && secretStatus.bound < secretStatus.required;
    return connectionCard(connection, {
      provider: `${connection.kind === "builtin" ? "Built in" : "Local"} · ${connection.package}`,
      count: allowed.length,
      expanded,
      secretStatus,
      details: kv([
        ["Connection ID", idValue(connection.id, { full: true })],
        ["Policy version", idValue(connection.policyVersion, { full: true })],
        ...(admin && connection.secretRequirements ? connection.secretRequirements.map((item) => [
          item.env + (item.required ? "" : " (optional)"),
          item.secretId ? idValue(item.secretId, { full: true }) : "Not bound",
        ]) : admin && connection.secretBindable ? [
          ["Workspace secret", connection.secretId
            ? idValue(connection.secretId, { full: true })
            : connection.secretMigrationRequired ? "Legacy binding needs replacement" : "Not bound"],
        ] : []),
        ["Allowed tools", links.length ? links : "None"],
        ["Restrictions", policySummary(connection.policy)],
      ]),
      actions: [admin && connection.secretBindable ? button("Bind secrets", {
        size: "sm", kind: needsSecrets ? "primary" : "default", onClick: () => bindSecrets(connection),
      }) : null,
        button("Tools", { size: "sm", onClick: () => replace(tools,
        links.length ? h("ul", null, allowed.map((tool) => h("li", null, h("a", { href: href.tool(tool) }, h("code", null, tool)))))
          : h("p", { class: "hint" }, "No tools listed.")) })],
      more: [],
      after: tools,
    });
  }

  async function bindSecrets(connection) {
    try {
      const { secrets } = await api.secrets({ signal: ctx.signal });
      if (!ctx.alive()) return;
      const active = secrets.filter((secret) => !secret.revoked);
      const requirements = connection.secretRequirements ?? [
        { env: null, description: "Connection credential", secretId: connection.secretId },
      ];
      const rows = requirements.map((requirement) => {
        const label = requirement.env || "Connection secret";
        const select = h("select", { class: "input", id: uid("workspace-secret"),
          "aria-label": "Workspace secret for " + label, disabled: !active.length },
          h("option", { value: "", disabled: true }, "Select a workspace secret"),
          active.map((secret) => h("option", { value: secret.id }, secret.name + " · " + secret.id)));
        select.value = active.some((secret) => secret.id === requirement.secretId) ? requirement.secretId : "";
        return { requirement, select, row: h("tr", null,
          h("th", { scope: "row" }, h("span", { class: "mono" }, label),
            requirement.description ? h("p", { class: "hint" }, requirement.description) : null,
            requirement.env && !requirement.required ? h("p", { class: "hint" }, "Optional") : null),
          h("td", null, select)) };
      });
      const chosen = await confirmDialog({
        title: "Bind secrets to " + connection.alias,
        wide: true,
        body: [
          h("p", { class: "hint" }, active.length
            ? "Choose a workspace secret for each variable. Values remain in the workspace secret store."
            : "Create a secret on the Workspace page to make it available here."),
          h("table", { class: "secret-bindings" },
            h("thead", null, h("tr", null, h("th", { scope: "col" }, "Required secrets"),
              h("th", { scope: "col" }, "Workspace secrets"))),
            h("tbody", null, rows.map((row) => row.row))),
        ],
        confirmLabel: "Review bindings",
      });
      if (!chosen) return;
      const changed = rows.filter(({ requirement, select }) => select.value &&
        (select.value !== requirement.secretId || connection.secretMigrationRequired));
      if (!changed.length) return;
      const binding = connection.secretRequirements
        ? { bindings: Object.fromEntries(changed.map(({ requirement, select }) => [requirement.env, select.value])) }
        : { secretId: changed[0].select.value };
      const preview = await api.bindConnectionSecret(connection.id, { ...binding, dryRun: true }, { signal: ctx.signal });
      const accepted = await confirmDialog({
        title: "Apply bindings to " + connection.alias + "?",
        body: preview.blocked.length
          ? impactBody(preview.blocked, "These revisions need refreshed policy pins before they can run.")
          : h("p", null, "No published revisions are blocked by this change."),
        confirmLabel: "Apply bindings",
        tone: preview.blocked.length ? "danger" : "primary",
      });
      if (!accepted) return;
      await api.bindConnectionSecret(connection.id, { ...binding, acceptImpact: preview.impactDigest }, { signal: ctx.signal });
      toast("Secret bindings updated", "success");
      load();
    } catch (error) {
      if (ctx.alive()) toast(error.code, "danger");
    }
  }

  async function signIn(connection, details = adder) {
    try {
      const { authorizationUrl } = await api.beginSignIn(connection.id, { signal: ctx.signal });
      // The provider returns this tab to Orcheo, which hands the answer back.
      location.assign(authorizationUrl);
    } catch (error) {
      if (ctx.alive()) replace(details, errorCallout(error));
    }
  }

  async function replaceToken(connection, details) {
    const input = h("input", { class: "input mono", type: "password", autocomplete: "off", id: uid("token") });
    const ok = await confirmDialog({
      title: `Replace the access token for ${connection.alias}?`,
      body: h("div", null, h("label", { class: "label", for: input.id }, "New access token"), input, h("p", { class: "hint" }, "The server is listed with it first, so a token it refuses changes nothing. Published revisions run again as they are.")),
      confirmLabel: "Replace token",
    });
    if (!ok) return;
    try {
      await api.replaceToken(connection.id, input.value, { signal: ctx.signal });
      toast("Token replaced", "success");
      load();
    } catch (error) {
      if (ctx.alive()) {
        if (error.code === "SIGN_IN_REQUIRED") toast("The server refused that token. Nothing changed.", "danger");
        else replace(details, errorCallout(error));
      }
    }
  }

  async function showTools(connection, area, notice = null) {
    replace(area, loading());
    try {
      // The reply's connection is as current as its tools.
      const { connection: current, tools } = await api.remoteTools(connection.id, { signal: ctx.signal });
      if (!ctx.alive()) return;
      replace(area, notice, toolTable(current, tools, area));
    } catch (error) {
      if (ctx.alive()) replace(area, errorCallout(error, { retry: () => showTools(connection, area, notice) }));
    }
  }

  // Saving sends the whole list, so it must not undo what someone disabled or
  // enabled since this table was read.
  async function saveTools(connection, disabledTools, area) {
    const list = (tools) => JSON.stringify([...tools].sort());
    try {
      const { connection: latest } = await api.remoteTools(connection.id, { signal: ctx.signal });
      if (!ctx.alive()) return;
      if (list(latest.disabledTools) !== list(connection.disabledTools)) {
        showTools(connection, area, callout("warning", "The enabled tools changed since you opened them", h("p", null, "Nothing was saved, so that change stays. Here is what's enabled now.")));
        return;
      }
    } catch (error) {
      if (ctx.alive()) toast(error.code, "danger");
      return;
    }
    update(connection, { disabledTools }, "Tools updated");
  }

  function toolTable(connection, tools, area) {
    if (!tools.length) return emptyState({ icon: "catalog", title: "No tools listed", body: connection.signIn === "required" ? "Sign in to list the server's tools." : "Refresh tools to list the server again." });
    const boxes = new Map();
    const columns = [
      {
        label: "Tool",
        render: (t) => h("div", null, h("a", { class: "plain-link", href: href.tool(t.tool) }, h("code", null, t.tool)), t.title ? h("div", { class: "hint" }, t.title) : null, h("div", { class: "hint" }, t.summary)),
      },
      { label: "Effect", render: (t) => effectBadge(t.effect) },
      {
        label: "Used by",
        render: (t) =>
          t.revisions.length
            ? t.revisions.map((r) => h("div", null, h("a", { href: href.revision(r.recipe, r.revision) }, h("code", null, `${r.recipe}@${r.revision.slice(0, 8)}`)), r.fingerprint !== t.fingerprint ? [" ", badge("changed", "warning", "The server changed this tool since the revision pinned it. Its step fails before sending until the workflow is resolved again.")] : null))
            : h("span", { class: "hint" }, "—"),
      },
      {
        label: "Enabled",
        render: (t) => {
          const box = h("input", { type: "checkbox", checked: !t.disabled, disabled: !admin, "aria-label": `Enable ${t.tool}` });
          boxes.set(t.tool, box);
          return box;
        },
      },
    ];
    // A disabled tool the server no longer lists has no box, and stays disabled
    // so that it doesn't come back enabled.
    const disabled = () => [
      ...connection.disabledTools.filter((tool) => !boxes.has(tool)),
      ...[...boxes].filter(([, box]) => !box.checked).map(([tool]) => tool),
    ];
    const save = admin
      ? button("Save enabled tools", { size: "sm", kind: "primary", onClick: () => saveTools(connection, disabled(), area) })
      : null;
    return h("div", null, table({ columns, rows: tools, caption: `Tools of ${connection.alias}` }), save ? h("div", { class: "row-actions" }, save) : null);
  }

  async function relist(connection, area) {
    replace(area, loading("Listing the server's tools…"));
    try {
      const result = await api.refreshRemote(connection.id, { signal: ctx.signal });
      if (!ctx.alive()) return;
      refreshResults.set(connection.id, result);
      replace(area, refreshNotice(result));
      load();
    } catch (error) {
      if (ctx.alive()) replace(area, errorCallout(error));
    }
  }

  async function rename(connection) {
    const input = h("input", { class: "input mono", value: connection.alias, spellcheck: "false", id: uid("alias") });
    const ok = await confirmDialog({
      title: "Rename this connection",
      body: h("div", null, h("label", { class: "label", for: input.id }, "Alias"), input, h("p", { class: "hint" }, "Workflows name connections by alias. Published revisions keep working; new edits use the new name.")),
      confirmLabel: "Rename",
    });
    if (ok && input.value.trim() !== connection.alias) update(connection, { alias: input.value.trim() }, "Renamed");
  }

  // A change that blocks published revisions is previewed and its impact
  // accepted, as `orcheo connections apply` does.
  async function update(connection, change, message) {
    try {
      const preview = await api.updateRemote(connection.id, { ...change, dryRun: true }, { signal: ctx.signal });
      let accept;
      if (preview.blocked.length) {
        const ok = await confirmDialog({
          title: "This change blocks published revisions",
          body: impactBody(preview.blocked, "They stop running until they're republished against the new policy, or the change is undone."),
          confirmLabel: "Accept and apply",
          tone: "danger",
        });
        if (!ok) return;
        accept = preview.impactDigest;
      }
      await api.updateRemote(connection.id, { ...change, ...(accept ? { acceptImpact: accept } : {}) }, { signal: ctx.signal });
      toast(message, "success");
      load();
    } catch (error) {
      if (ctx.alive()) toast(error.code, "danger");
    }
  }

  async function disconnect(connection) {
    try {
      const preview = await api.disconnectRemote(connection.id, { dryRun: true }, { signal: ctx.signal });
      const ok = await confirmDialog({
        title: `Disconnect ${connection.alias}?`,
        body: h(
          "div",
          null,
          h("p", null, "The connection is disabled and its sign-in or token is deleted. Orcheo attempts to revoke OAuth access at the provider. If the stored sign-in cannot be read, revoke access at the provider yourself. Signing in again or replacing the token, then enabling it, reconnects."),
          preview.blocked.length ? impactBody(preview.blocked, "These revisions can't run while it's disconnected.") : null,
        ),
        confirmLabel: "Disconnect",
        tone: "danger",
      });
      if (!ok) return;
      const result = await api.disconnectRemote(connection.id, { acceptImpact: preview.impactDigest }, { signal: ctx.signal });
      toast(result.revoked ? "Disconnected and revoked" : "Disconnected; the provider didn't confirm revocation", result.revoked ? "success" : "warning");
      load();
    } catch (error) {
      if (ctx.alive()) toast(error.code, "danger");
    }
  }

  // Removal is for good, so it always asks, whatever depends on the connection.
  async function remove(connection) {
    try {
      const preview = await api.removeConnection(connection.id, { dryRun: true }, { signal: ctx.signal });
      const remote = connection.kind === "remote";
      const ok = await confirmDialog({
        title: `Remove ${connection.alias}?`,
        body: h(
          "div",
          null,
          h("p", null, `This can't be undone. The connection record is deleted. Its alias and package name become free${remote ? ", and any sign-in or access token is deleted" : ""}.`),
          preview.blocked.length
            ? impactBody(preview.blocked, "Existing workflows stop working: these published revisions can never run again. Publish a new revision against another connection to run them. Run history stays.")
            : h("p", null, "No published revision uses it."),
          preview.triggers.length
            ? h(
                "div",
                null,
                h("p", null, "These triggers run those revisions, and pause when they next fire:"),
                h("ul", null, preview.triggers.map((item) => h("li", null, `${item.kind} trigger on `, h("code", null, `${item.recipe}@${item.revision.slice(0, 8)}`)))),
              )
            : null,
        ),
        confirmLabel: "Remove",
        tone: "danger",
      });
      if (!ok) return;
      const result = await api.removeConnection(connection.id, { acceptImpact: preview.impactDigest }, { signal: ctx.signal });
      const unconfirmed = result.revoked === false;
      toast(unconfirmed ? "Removed; the provider didn't confirm revocation" : "Connection removed", unconfirmed ? "warning" : "success");
      load();
    } catch (error) {
      if (ctx.alive()) toast(error.code, "danger");
    }
  }

  load();
}

function impactBody(blocked, note) {
  return h(
    "div",
    null,
    h("p", null, note),
    h("ul", null, blocked.map((item) => h("li", null, h("a", { href: href.revision(item.recipe, item.revision) }, h("code", null, `${item.recipe}@${item.revision.slice(0, 8)}`)), item.head ? [" ", badge("head", "info")] : null))),
  );
}

function list(items) {
  return items.length ? items.map((item) => chip(item)) : h("span", { class: "hint" }, "None");
}

function refreshNotice(result) {
  const { added, removed, changed } = result.changes;
  const none = !added.length && !removed.length && !changed.length;
  return callout(
    result.affected.length ? "warning" : none ? "success" : "info",
    none ? "No tool changed" : "The server's tools changed",
    none ? null : kv([["Added", list(added)], ["Removed", list(removed)], ["Changed", list(changed)]]),
    result.affected.length
      ? h("div", null,
          h("p", null, "These published steps now fail before sending, until their workflow is resolved again with refreshed pins and republished:"),
          h("ul", null, result.affected.map((item) => h("li", null, h("a", { href: href.revision(item.recipe, item.revision) }, h("code", null, `${item.recipe}@${item.revision.slice(0, 8)}`)), " step ", h("code", null, item.step), " ", chip(item.tool)))))
      : null,
  );
}

function hostOf(url) {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

function field(label, control, hint) {
  const id = control.id || uid("field");
  control.id = id;
  return h("div", { class: "field" }, h("label", { class: "label", for: id }, label), control, hint ? h("p", { class: "hint" }, hint) : null);
}

function adderCard(ctx, close, added) {
  const url = h("input", { class: "input mono", type: "url", placeholder: "https://mcp.example.com/mcp", spellcheck: "false" });
  const details = h("div", { hidden: true });
  const status = h("div", { "aria-live": "polite" });
  const check = button("Check server", { kind: "primary" });
  // Counts edits, so the reply for an address that has changed is never shown.
  let edits = 0;

  url.addEventListener("input", () => {
    edits += 1;
    details.hidden = true;
    replace(status);
  });

  check.addEventListener("click", async () => {
    replace(status, spinner("Contacting the server"));
    const checked = edits;
    try {
      const found = await api.probeRemote(url.value.trim(), { signal: ctx.signal });
      if (!ctx.alive() || edits !== checked) return;
      replace(status);
      replace(details, detailsForm(found));
      details.hidden = false;
    } catch (error) {
      if (ctx.alive() && edits === checked) replace(status, errorCallout(error));
    }
  });

  function detailsForm(found) {
    // The server proposes a name from its own name or host; an address has none.
    const proposed = (found.package || "").toLowerCase();
    const name = /^[a-z][a-z0-9_-]{0,39}$/.test(proposed) ? proposed : "";
    const pkg = h("input", { class: "input mono", value: name, spellcheck: "false" });
    const alias = h("input", { class: "input mono", value: name, spellcheck: "false" });
    const token = h("input", { class: "input mono", type: "password", autocomplete: "off", spellcheck: "false" });
    const submit = button(found.signIn === "oauth" ? "Add and sign in" : "Add server", { kind: "primary" });
    const result = h("div", { "aria-live": "polite" });
    submit.addEventListener("click", async () => {
      replace(result, spinner("Adding"));
      try {
        const body = { url: found.url, package: pkg.value.trim(), alias: alias.value.trim() };
        if (found.signIn === "token") body.token = token.value;
        const connection = await api.addRemote(body, { signal: ctx.signal });
        token.value = "";
        if (ctx.alive()) added(connection);
      } catch (error) {
        if (ctx.alive()) replace(result, errorCallout(error));
      }
    });
    return h(
      "div",
      null,
      callout(
        "info",
        null,
        found.signIn === "oauth"
          ? h("p", null, "This server uses OAuth. After adding it, your browser goes to the provider to sign in and comes back here.")
          : found.signIn === "token"
            ? h("p", null, "This server needs an access token and offers no sign-in Orcheo can use. The token is encrypted and sent only to this server.")
            : h("p", null, `This server needs no sign-in. It lists ${found.tools} tools.`),
      ),
      kv([["Server", h("code", null, found.url)]]),
      field("Package", pkg, "Workflows call its tools as package.tool. Lowercase letters, digits, - and _."),
      field("Alias", alias, "The connection name workflows select."),
      found.signIn === "token" ? field("Access token", token) : null,
      h("div", { class: "row-actions" }, submit),
      result,
    );
  }

  return card({
    title: "Add a remote server",
    subtitle: "A Streamable HTTP MCP server. Every tool it lists is available; disable any you don't want used.",
    actions: button("Cancel", { size: "sm", onClick: close }),
    body: [field("Server URL", url, "HTTPS, or HTTP on this machine only."), h("div", { class: "row-actions" }, check), status, details],
  });
}

// The provider returned here. Forward its answer with this tab's session,
// and drop the code from the address so it isn't kept in history.
async function callback(root, ctx) {
  ctx.setTitle("Signing in");
  const values = Object.fromEntries(["code", "state", "error", "iss"].map((key) => [key, ctx.query.get(key)]).filter(([, value]) => value !== null));
  // Keep the route, so links back to Connections still navigate.
  history.replaceState(null, "", `${location.pathname}${location.search}#/connections/callback`);
  const body = h("div", null, loading("Finishing sign-in…"));
  root.append(pageHeader({ title: "Remote sign-in", back: { href: "#/connections", label: "Connections" } }), body);
  if (!values.state) {
    replace(body, callout("danger", "Nothing to finish", h("p", null, "This page is reached from a provider's sign-in. Start again from Connections.")));
    return;
  }
  try {
    const result = await api.finishSignIn(values, { signal: ctx.signal });
    if (!ctx.alive()) return;
    if (result.confirmation) {
      const { email, token } = result.confirmation;
      const status = h("div", { "aria-live": "polite" });
      async function decide(accept) {
        try {
          await api.confirmStalwart({ token, accept }, { signal: ctx.signal });
          if (!ctx.alive()) return;
          replace(body, callout("success", accept ? "Mailbox connected" : "Enrollment cancelled",
            button("Back to connections", { size: "sm", href: "#/connections" })));
        } catch (error) {
          if (ctx.alive()) replace(status, errorCallout(error));
        }
      }
      replace(body, card({
        title: "Confirm detected mailbox",
        body: [h("p", null, "Stalwart returned ", h("strong", null, email), ". Connect this mailbox?"),
          button("Confirm mailbox", { kind: "primary", onClick: () => decide(true) }),
          button("Cancel", { onClick: () => decide(false) }), status],
      }));
      return;
    }
    const connection = result.connection;
    replace(
      body,
      callout(
        result.listing ? "warning" : "success",
        `Signed in to ${connection.alias}`,
        result.listing
          ? h("p", null, "The sign-in is stored, but listing the server's tools failed with ", h("code", null, result.listing.code), ". Refresh tools from Connections.")
          : h("p", null, `${connection.snapshot?.tools ?? 0} tools listed.`),
        button("Back to connections", { size: "sm", kind: "primary", href: "#/connections" }),
      ),
    );
  } catch (error) {
    if (ctx.alive()) replace(body, errorCallout(error));
  }
}

// All connection types share the same summary and disclosure. Actions stay
// outside the details so a collapsed card remains useful.
function connectionCard(connection, { provider, count, expanded, details, actions, more, after, secretStatus }) {
  const detailsId = uid("connection-details");
  const panel = h("div", { id: detailsId, class: "connection-details", hidden: !expanded.has(connection.id) }, details);
  const disclosure = h("button", {
    type: "button", class: "btn btn-sm", "aria-controls": detailsId,
    "aria-expanded": String(expanded.has(connection.id)), "aria-label": `Details for ${connection.alias}`,
  }, "Details");
  disclosure.addEventListener("click", () => {
    panel.hidden = !panel.hidden;
    disclosure.setAttribute("aria-expanded", String(!panel.hidden));
    if (panel.hidden) expanded.delete(connection.id);
    else expanded.add(connection.id);
  });

  let menu = null;
  if (more.length) {
    const menuId = uid("connection-actions");
    const toggle = h("button", {
      type: "button", class: "btn btn-sm", "aria-label": `More actions for ${connection.alias}`,
      "aria-controls": menuId, "aria-expanded": "false",
    }, "…");
    const options = h("div", { id: menuId, class: "connection-menu-options", hidden: true, role: "group", "aria-label": `Actions for ${connection.alias}` });
    const close = () => {
      options.hidden = true;
      toggle.setAttribute("aria-expanded", "false");
    };
    for (const [label, action, kind] of more) {
      options.append(button(label, { size: "sm", kind, onClick: () => { close(); toggle.focus(); action(); } }));
    }
    toggle.addEventListener("click", () => {
      if (!options.hidden) close();
      else {
        options.hidden = false;
        toggle.setAttribute("aria-expanded", "true");
      }
    });
    menu = h("div", { class: "connection-menu" }, toggle, options);
    menu.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !options.hidden) {
        event.preventDefault();
        event.stopPropagation();
        close();
        toggle.focus();
      }
    });
    menu.addEventListener("focusout", (event) => {
      if (!menu.contains(event.relatedTarget)) close();
    });
  }
  const mailbox = connection.stalwartMailbox;
  return h("section", { class: ["card", "connection-card", !connection.enabled && "card-muted"] },
    h("div", { class: "connection-heading" },
      h("div", { class: "connection-identity" },
        h("h3", { class: "card-title mono" }, connection.alias),
        h("p", { class: "card-subtitle" }, provider)),
      h("div", { class: "connection-status" },
        badge(connection.enabled ? "enabled" : "disabled", connection.enabled ? "success" : "danger"),
        secretStatus?.bound < secretStatus?.required ? badge(
          "Needs secrets · " + secretStatus.bound + "/" + secretStatus.required,
          "warning",
          "Required workspace secrets bound"
        ) : null,
        connection.signIn === "required" ? badge("sign-in required", "warning") : null,
        mailbox?.pending || connection.mailboxPending ? badge("mailbox pending", "warning") : null)),
    mailbox?.email ? h("p", { class: "connection-mailbox" }, "Mailbox: ", mailbox.email) : null,
    h("p", { class: "connection-count" }, count == null ? "Tools not listed" : `${count} ${count === 1 ? "tool" : "tools"}`),
    h("div", { class: "connection-actions" }, actions, disclosure, menu),
    panel, after);
}
