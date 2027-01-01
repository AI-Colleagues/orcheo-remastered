import { api, isSession, openWorkspace, setToken } from "./api.js";
import { AUDIT_ACTIONS, PERMISSIONS, describe } from "./messages.js";
import {
  badge,
  button,
  callout,
  card,
  chip,
  codeView,
  confirmDialog,
  copyButton,
  errorCallout,
  h,
  icon,
  idValue,
  kv,
  pageHeader,
  plural,
  replace,
  spinner,
  statusPill,
  table,
  timeAgo,
  toast,
  uid,
} from "./ui.js";

export function mount(root, ctx) {
  ctx.setTitle("Workspace");
  let busy = false;
  let checkResult = null;
  let checkError = null;
  let actionError = null;
  const agentsSlot = h("div");
  const directorySlot = h("div");
  // Kept apart from the Access card, which reloads after every change.
  const tokenSlot = h("div", { "aria-live": "polite" });
  let changingToken = false;
  const grantsSlot = h("div");
  const secretsSlot = h("div");
  const auditSlot = h("div");
  let auditEvents = [];
  let auditNext = null;

  function render() {
    const status = ctx.status;
    const admin = ctx.can("administer");
    replace(
      root,
      pageHeader({
        title: "Workspace",
        subtitle: h("span", null, "Workspace ", h("code", null, status.workspace)),
        actions: button("Refresh", { size: "sm", iconName: "refresh", onClick: refresh }),
      }),
      directorySlot,
      h("div", { class: "grid-2" }, executionCard(status, admin), accessCard(status)),
      agentsSlot,
      admin ? tokenSlot : null,
      admin ? grantsSlot : null,
      admin ? secretsSlot : null,
      admin ? auditSlot : null,
      admin && status.verified ? compatibilityCard(status) : null,
      status.verified ? null : recoveryCard(),
    );
  }

  async function refresh() {
    await ctx.refreshStatus();
    if (ctx.alive()) render();
    loadAdministration();
  }

  function loadAdministration() {
    loadDirectory();
    loadAgents();
    if (ctx.can("administer")) {
      loadGrants();
      loadSecrets();
      loadAudit();
    }
  }

  async function loadDirectory() {
    try {
      const { workspaces, canCreate } = await api.workspaces({ signal: ctx.signal });
      if (!ctx.alive()) return;
      const form = h("div");
      const create = () => {
        const name = h("input", { type: "text", required: true, pattern: "[A-Za-z0-9_-]{1,64}",
          maxLength: 64, placeholder: "Workspace ID", autocomplete: "off" });
        const submit = h("button", { type: "submit", class: "button primary" }, "Create workspace");
        const feedback = h("div");
        replace(form, h("form", { on: { submit: async (event) => {
          event.preventDefault();
          submit.disabled = true;
          try {
            const result = await api.createWorkspace(name.value, { signal: ctx.signal });
            if (ctx.alive()) openWorkspace(result.id);
          } catch (error) {
            if (ctx.alive()) replace(feedback, errorCallout(error));
          } finally {
            submit.disabled = false;
          }
        } } }, name, submit, feedback));
      };
      replace(directorySlot, card({
        title: "Workspaces",
        subtitle: "Open a workspace you have access to.",
        actions: canCreate ? button("Create workspace", { size: "sm", onClick: create }) : null,
        body: [
          ...workspaces.map(({ id }) => button(id, { size: "sm", onClick: () => openWorkspace(id) })),
          form,
        ],
      }));
    } catch (error) {
      // Older single workspace deployments do not expose the directory.
      if (ctx.alive() && error.code !== "ACCESS_DENIED") replace(directorySlot);
    }
  }

  async function loadSecrets() {
    try {
      const { secrets } = await api.secrets({ signal: ctx.signal });
      if (!ctx.alive()) return;
      const form = h("div");
      function open(row) {
        const name = h("input", { type: "text", required: true, autocomplete: "off" });
        const value = h("input", { type: "password", required: true, autocomplete: "new-password" });
        const error = h("div");
        const submit = h("button", { type: "submit", class: "button primary" }, row ? "Rotate secret" : "Create secret");
        const element = h("form", { on: { submit: async (event) => {
          event.preventDefault();
          submit.disabled = true;
          try {
            if (row) await api.rotateWorkspaceSecret(row.id, value.value, { signal: ctx.signal });
            else await api.createSecret(name.value, value.value, { signal: ctx.signal });
            value.value = "";
            await loadSecrets();
          } catch (problem) {
            value.value = "";
            replace(error, errorCallout(problem));
          } finally { submit.disabled = false; }
        } } }, row ? h("p", null, "Rotate ", row.name, ". Existing bindings keep their ID.") :
          h("label", null, "Name", name), h("label", null, "Secret value", value),
          submit, button("Cancel", { onClick: () => { value.value = ""; replace(form); } }), error);
        replace(form, element);
      }
      async function revoke(row) {
        if (!window.confirm(`Revoke ${row.name}? New launches using this secret will fail.`)) return;
        try { await api.revokeSecret(row.id, { signal: ctx.signal }); await loadSecrets(); }
        catch (problem) { replace(form, errorCallout(problem)); }
      }
      replace(secretsSlot, card({
        title: "Local connection secrets",
        subtitle: "Secret values are never displayed. Bind a secret ID in the connection configuration.",
        actions: button("Add secret", { size: "sm", onClick: () => open(null) }),
        body: [table({ caption: "Workspace secrets", empty: h("p", { class: "muted" }, "No secrets."),
          columns: [
            { label: "Name", render: row => h("span", { class: "cell-stack" }, row.name, h("code", null, row.id)) },
            { label: "Status", render: row => row.revoked ? "Revoked" : "Active" },
            { label: "Actions", render: row => row.revoked ? null : [
              button("Rotate", { size: "sm", onClick: () => open(row) }),
              button("Revoke", { size: "sm", onClick: () => revoke(row) })] }
          ], rows: secrets }), form]
      }));
    } catch (problem) {
      if (ctx.alive()) replace(secretsSlot, card({ title: "Local connection secrets", body: errorCallout(problem, { retry: loadSecrets }) }));
    }
  }

  async function loadGrants() {
    try {
      const { grants, signIn } = await api.grants({ signal: ctx.signal });
      if (ctx.alive()) replace(grantsSlot, grantsCard(grants, signIn));
    } catch (error) {
      if (ctx.alive()) replace(grantsSlot, card({ title: "Access", body: errorCallout(error, { retry: loadGrants }) }));
    }
  }

  function grantsCard(grants, signIn) {
    const form = h("div");
    const open = (row, tokenOnly = false) => {
      replace(form, grantForm(row, grants, signIn, () => replace(form), tokenOnly));
      form.scrollIntoView({ block: "nearest" });
    };
    return card({
      title: "Access",
      subtitle: "Manage people and API keys for scripts and integrations.",
      actions: [
        button("Create API key", { size: "sm", iconName: "key", onClick: () => open(null, true) }),
        button("Add user", { size: "sm", onClick: () => open(null) }),
      ],
      body: [
        table({
          caption: "Grants",
          empty: h("p", { class: "muted" }, "No grants."),
          columns: [
            { label: "Actor", render: (row) => h("code", null, row.actor) },
            { label: "Permissions", render: (row) => (row.permissions.length ? row.permissions.map((name) => chip(name)) : h("span", { class: "muted" }, "None")) },
            {
              label: "Signs in with",
              render: (row) =>
                h(
                  "span",
                  { class: "cell-stack" },
                  row.email ? h("span", null, "Email ", h("code", null, row.email)) : null,
                  row.token ? h("span", null, "API key") : null,
                  row.email || row.token ? null : h("span", { class: "muted" }, "Nothing"),
                ),
            },
            {
              label: "Actions",
              render: (row) =>
                h(
                  "div",
                  { class: "row-actions" },
                  button("Edit", { size: "sm", title: `Edit ${row.actor}`, onClick: () => open(row) }),
                  button(row.token ? "Replace API key" : "Create API key", { size: "sm", iconName: "key", title: `${row.token ? "Replace" : "Create"} the API key for ${row.actor}`, onClick: () => changeToken(row, "issue") }),
                  row.token ? button("Remove API key", { size: "sm", title: `Remove the API key for ${row.actor}`, onClick: () => changeToken(row, "remove") }) : null,
                ),
            },
          ],
          rows: grants,
        }),
        form,
      ],
    });
  }

  // The server keeps only a token's digest, so this is the one chance to copy it.
  function showToken(actor, token) {
    replace(
      tokenSlot,
      callout(
        "warning",
        `Copy the API key for ${actor} now`,
        h("p", null, "Orcheo shows it only once. Scripts and ", h("code", null, "orcheo mcp"), " expect it in ", h("code", null, "ORCHEO_TOKEN"), ". It doesn't expire, so remove it here when it's no longer needed."),
        kv([["API key", h("span", { class: "id-value" }, h("code", { class: "secret" }, token), copyButton(token, "Copy API key"))]]),
        button("I've stored it", { size: "sm", onClick: () => replace(tokenSlot) }),
      ),
    );
    tokenSlot.scrollIntoView({ block: "nearest" });
  }

  // Creates, replaces or removes an actor's token from their row.
  async function changeToken(row, tokenAction) {
    const remove = tokenAction === "remove";
    // This tab may have signed in with the very token being changed.
    const ownSignIn = row.actor === ctx.status.actor && !isSession();
    if (row.token) {
      const body = [h("p", null, "The current API key stops working at once, for scripts, the command line and agents approved with it.")];
      if (remove && !row.email) body.push(h("p", null, `${row.actor} has no email address, so nobody can sign in as them until you create a new token.`));
      if (remove && ownSignIn) body.push(h("p", null, "This tab signed in with it, so you'll be signed out."));
      const confirmed = await confirmDialog({
        title: `${remove ? "Remove" : "Replace"} the API key for ${row.actor}?`,
        body,
        confirmLabel: remove ? "Remove API key" : "Replace API key",
        tone: "danger",
      });
      if (!confirmed || !ctx.alive()) return;
    }
    // A second click must not replace a token before it has been shown.
    if (changingToken) return;
    changingToken = true;
    replace(tokenSlot, spinner(remove ? "Removing the token" : "Creating the token"));
    try {
      const { token } = await api.changeGrant({ actor: row.actor, tokenAction });
      // Carry on with the new token rather than being signed out.
      if (token && ownSignIn) setToken(token);
      if (!ctx.alive()) return;
      if (token) {
        showToken(row.actor, token);
      } else {
        replace(tokenSlot);
        toast("Token removed", "success");
      }
      if (remove && ownSignIn) {
        ctx.refreshStatus();
      } else {
        loadGrants();
        loadAudit();
      }
    } catch (error) {
      if (ctx.alive()) replace(tokenSlot, errorCallout(error));
    } finally {
      changingToken = false;
    }
  }

  // Adds a user, or changes an actor's permissions and address. An existing
  // actor's token is changed from their row.
  function grantForm(row, grants, signIn, close, tokenOnly = false) {
    const actor = h("input", { class: "input mono", id: uid("actor"), value: row?.actor ?? "", readonly: Boolean(row), spellcheck: "false" });
    const email = h("input", { class: "input", id: uid("email"), type: "email", value: row?.email ?? "", autocomplete: "off", spellcheck: "false" });
    const boxes = Object.entries(PERMISSIONS).map(([name, description]) => {
      const box = h("input", { type: "checkbox", id: uid(name), class: "checkbox", value: name, checked: row ? row.permissions.includes(name) : name === "read" });
      return { name, box, element: h("label", { class: "checkbox-line", for: box.id }, box, h("span", null, h("code", null, name), " ", h("span", { class: "muted" }, description))) };
    });
    const create = h("input", { type: "checkbox", id: uid("token"), class: "checkbox", checked: tokenOnly || Boolean(signIn && !signIn.email) });
    const outcome = h("div", { "aria-live": "polite" });
    const save = button("Save", { kind: "primary", type: "submit" });
    const domains = signIn?.domains ?? [];

    async function submit(event) {
      event.preventDefault();
      const name = actor.value.trim();
      const address = email.value.trim().toLowerCase();
      const permissions = boxes.filter(({ box }) => box.checked).map((item) => item.name);
      const moved = address !== (row?.email ?? "");
      const self = name === ctx.status.actor;
      let wrong = null;
      if (!name) wrong = "Give the user a name. It appears on their runs and in the audit log.";
      else if (!row && grants.some((grant) => grant.actor === name)) wrong = `${name} already has access. Choose Edit on that row instead.`;
      else if (!row && !address && !create.checked) wrong = "Give the email address their sign-in codes go to, create an API key, or both.";
      else if (row?.email && !address) wrong = "An address can't be removed, only changed. To end this person's access, clear every permission.";
      else if (!row && !permissions.length) wrong = "Choose at least one permission.";
      else if (address && moved && domains.length && !domains.includes(address.slice(address.lastIndexOf("@") + 1))) wrong = `Only addresses at ${domains.join(", ")} can sign in here.`;
      if (wrong) {
        replace(outcome, callout("danger", wrong));
        return;
      }
      const warnings = [];
      if (row && !permissions.length && row.permissions.length) warnings.push(`${name} will be able to do nothing in this workspace.`);
      if (self && moved && row?.email) warnings.push("Changing your own address signs you out everywhere. Sign in again with the new one.");
      if (self && row?.permissions.includes("administer") && !permissions.includes("administer")) warnings.push("You will no longer be able to manage users or connections.");
      else if (!self && moved && row?.email) warnings.push(`${name} is signed out everywhere, and agents they connected are disconnected.`);
      if (moved && row && !row.email && row.token) warnings.push(`Agents approved with ${self ? "your" : `${name}'s`} token are disconnected.`);
      if (warnings.length) {
        const confirmed = await confirmDialog({ title: `Change ${name}'s access?`, body: warnings.map((warning) => h("p", null, warning)), confirmLabel: "Change access", tone: "danger" });
        if (!confirmed || !ctx.alive()) return;
      }
      save.disabled = true;
      replace(outcome, spinner("Saving"));
      try {
        // Saving sends every permission, so it must not put back what someone
        // took away since this form was filled.
        const { grants: latest } = await api.grants({ signal: ctx.signal });
        if (!ctx.alive()) return;
        const access = (grant) => JSON.stringify(grant ? [[...grant.permissions].sort(), grant.email ?? null] : null);
        if (access(latest.find((grant) => grant.actor === name)) !== access(row)) {
          replace(outcome, callout("warning", `${name}'s access changed since you opened this form`, h("p", null, "Nothing was saved, so that change stays."), button("Load current access", { size: "sm", onClick: loadGrants })));
          return;
        }
        const tokenAction = !row && create.checked ? "issue" : null;
        const { token } = await api.changeGrant({ actor: name, permissions, email: address || null, tokenAction }, { signal: ctx.signal });
        if (!ctx.alive()) return;
        toast(row ? "Access changed" : "User added", "success");
        if (token) showToken(name, token);
        if (self) {
          await ctx.refreshStatus();
          if (ctx.alive()) refresh();
        } else {
          loadGrants();
          loadAudit();
        }
      } catch (error) {
        if (!ctx.alive()) return;
        save.disabled = false;
        replace(outcome, errorCallout(error));
      }
    }

    return h(
      "form",
      { class: "input-form grant-form", novalidate: true, on: { submit } },
      h("h3", { class: "section-title" }, row ? `Edit ${row.actor}` : tokenOnly ? "Create API key" : "Add user"),
      signIn && !signIn.email
        ? callout("warning", "Email sign-in isn't set up on this server", h("p", null, "Someone added here needs an API key to sign in."))
        : null,
      h("div", { class: "field" }, h("label", { class: "label", for: actor.id }, "Name"), actor),
      h(
        "div",
        { class: "field" },
        h("label", { class: "label", for: email.id }, "Email"),
        email,
        h("p", { class: "hint" }, "Sign-in codes are sent here.", domains.length ? ` Only addresses at ${domains.join(", ")} can sign in.` : "", row ? "" : " Leave it empty for a script or agent that only uses a token."),
      ),
      row
        ? null
        : h("label", { class: "checkbox-line", for: create.id }, create, h("span", null, "Create an API key ", h("span", { class: "muted" }, "for scripts, or agents that use one"))),
      h("fieldset", { class: "permission-set" }, h("legend", { class: "label" }, "Permissions"), boxes.map((item) => item.element)),
      outcome,
      h("div", { class: "form-actions" }, save, button("Cancel", { onClick: close })),
    );
  }

  async function loadAudit({ more = false } = {}) {
    try {
      const page = await api.audit({ limit: 25, before: more ? auditNext : undefined }, { signal: ctx.signal });
      if (!ctx.alive()) return;
      auditEvents = more ? [...auditEvents, ...page.events] : page.events;
      auditNext = page.next;
      replace(auditSlot, auditCard());
    } catch (error) {
      if (ctx.alive()) replace(auditSlot, card({ title: "Audit log", body: errorCallout(error, { retry: () => loadAudit({ more }) }) }));
    }
  }

  function auditCard() {
    return card({
      title: "Audit log",
      subtitle: "Administrative actions recorded in this workspace, newest first.",
      body: [
        table({
          caption: "Audit events",
          empty: h("p", { class: "muted" }, "No administrative actions are recorded yet."),
          columns: [
            { label: "When", render: (row) => timeAgo(row.created) },
            { label: "Actor", render: (row) => h("code", null, row.actor ?? "—") },
            { label: "Action", render: (row) => h("span", { title: row.action }, AUDIT_ACTIONS[row.action] ?? row.action) },
            { label: "Details", render: (row) => auditDetails(row) },
          ],
          rows: auditEvents,
        }),
        auditNext ? h("div", { class: "form-actions" }, button("Show older events", { size: "sm", onClick: () => loadAudit({ more: true }) })) : null,
      ],
    });
  }

  async function loadAgents() {
    try {
      const agents = await api.agents({ signal: ctx.signal });
      if (ctx.alive()) replace(agentsSlot, agentsCard(agents));
    } catch (error) {
      if (ctx.alive()) replace(agentsSlot, card({ title: "Connected agents", body: errorCallout(error, { retry: loadAgents }) }));
    }
  }

  function agentsCard(agents) {
    const admin = ctx.can("administer");
    return card({
      title: "Connected agents",
      subtitle: admin
        ? "AI agents that any actor allowed to use the MCP endpoint. Disconnecting one ends its access at once."
        : "AI agents you allowed to use the MCP endpoint as you. Disconnecting one ends its access at once.",
      body: table({
        caption: "Connected agents",
        empty: h("p", { class: "muted" }, "No agents are connected. Agents connect at ", h("code", null, new URL("../mcp", location.href).href), "."),
        columns: [
          { label: "Agent", render: (row) => h("span", null, h("strong", null, row.client.name || "Unnamed agent"), " ", h("code", { class: "muted" }, row.client.id)) },
          ...(admin ? [{ label: "Actor", render: (row) => h("code", null, row.actor) }] : []),
          { label: "Permissions", render: (row) => (row.scopes || []).map((scope) => chip(scope)) },
          { label: "Connected", render: (row) => timeAgo(row.connected) },
          { label: "", className: "actions-cell", render: (row) => button("Disconnect", { size: "sm", onClick: () => disconnect(row) }) },
        ],
        rows: agents,
      }),
    });
  }

  async function disconnect(row) {
    const confirmed = await confirmDialog({
      title: "Disconnect this agent?",
      body: h("p", null, h("strong", null, row.client.name || "This agent"), " loses access now. To use Orcheo again, it must ask for access and someone must approve it."),
      confirmLabel: "Disconnect",
      tone: "danger",
    });
    if (!confirmed || !ctx.alive()) return;
    try {
      await api.disconnectAgent(row.id, { signal: ctx.signal });
      toast("Agent disconnected", "success");
    } catch (error) {
      toast(error.code === "AGENT_NOT_FOUND" ? "The agent was already disconnected" : "Couldn't disconnect the agent", "danger");
    }
    loadAgents();
  }

  function executionCard(status, admin) {
    const rows = kv([
      ["Execution", status.paused ? statusPill("warning", "Paused") : statusPill("succeeded", "Active")],
      ["History", status.verified ? statusPill("succeeded", "Verified") : statusPill("failed", "Unverified")],
    ]);
    let controls;
    if (!admin) {
      controls = h("p", { class: "muted" }, "Only administrators can pause or resume execution.");
    } else if (!status.verified) {
      controls = h("p", { class: "muted" }, "Execution stays paused until the history is verified or its loss is acknowledged.");
    } else {
      controls = h(
        "div",
        { class: "form-actions" },
        status.paused
          ? button("Resume execution", { kind: "primary", iconName: "play", disabled: busy, onClick: () => toggle(false) })
          : button("Pause execution", { kind: "danger", iconName: "pause", disabled: busy, onClick: () => toggle(true) }),
        busy ? spinner("Working") : null,
      );
    }
    return card({
      title: "Execution",
      subtitle: status.paused ? "The worker keeps running but claims no runs and dispatches no new calls while paused." : "The worker may claim queued runs and dispatch their calls.",
      body: [rows, actionError ? errorCallout(actionError) : null, controls],
    });
  }

  function accessCard(status) {
    return card({
      title: "Your access",
      subtitle: h("span", null, "Signed in as ", h("code", null, status.actor)),
      body: table({
        caption: "Permissions",
        columns: [
          {
            label: "Permission",
            render: (row) => h("span", { class: "inline-meta nowrap" }, row.granted ? icon("check", { size: 14, label: "Granted" }) : icon("minus", { size: 14, label: "Not granted" }), h("code", null, row.name)),
          },
          { label: "Allows", render: (row) => h("span", { class: row.granted ? null : "muted" }, row.description) },
        ],
        rows: Object.entries(PERMISSIONS).map(([name, description]) => ({ name, description, granted: status.permissions.includes(name) })),
      }),
    });
  }

  async function toggle(pause) {
    const confirmed = await confirmDialog(
      pause
        ? {
            title: "Pause execution?",
            body: [
              h("p", null, "The worker stops claiming runs and dispatching new calls, and waits until execution resumes. A call that was already sent settles and records its outcome. A run in progress that still has calls to make is marked failed."),
              h("p", null, "Queued runs wait, and new runs can't be submitted until execution resumes. The pause persists across restarts."),
            ],
            confirmLabel: "Pause execution",
            cancelLabel: "Keep running",
            tone: "danger",
          }
        : {
            title: "Resume execution?",
            body: [
              h("p", null, "Resume only after compatibility checks pass for the active runtime and server builds."),
              h("p", null, "The worker picks up queued runs in order once execution resumes. If you stopped its service for a compatibility check, start it again with ", h("code", null, workerCommand("start", ctx.status.workspace)), "."),
            ],
            confirmLabel: "Resume execution",
            cancelLabel: "Stay paused",
          },
    );
    if (!confirmed || !ctx.alive()) return;
    busy = true;
    actionError = null;
    render();
    try {
      await (pause ? api.pause({ signal: ctx.signal }) : api.resume({ signal: ctx.signal }));
      toast(pause ? "Execution paused" : "Execution resumed", "success");
    } catch (error) {
      actionError = error;
    } finally {
      busy = false;
      await ctx.refreshStatus();
      if (ctx.alive()) render();
    }
  }

  function compatibilityCard(status) {
    const run = button("Run compatibility check", {
      iconName: "shield",
      disabled: busy || !status.paused,
      onClick: runCheck,
      title: status.paused ? null : "Pause execution first",
    });
    return card({
      title: "Compatibility check",
      subtitle: "Reruns raw contract tests and every revision's stored fixtures against the active runtime and server builds, starts the bundled browser where a revision uses it, then records the evidence that runs require.",
      body: [
        status.paused
          ? h(
              "div",
              { class: "stack-sm" },
              h("p", { class: "hint" }, "The check needs the host's execution slot, which a running worker holds. Stop the worker service first, and start it again after resuming execution:"),
              codeView(workerCommand("stop", status.workspace), { language: "shell", label: "Stop worker command" }),
            )
          : callout("info", "Pause execution first", h("p", null, "The check runs only while execution is paused and the worker service is stopped.")),
        checkError ? errorCallout(checkError) : null,
        checkResult ? checkSummary(checkResult) : null,
        h("div", { class: "form-actions" }, run, busy ? spinner("Checking") : null),
      ],
    });
  }

  async function runCheck() {
    busy = true;
    checkError = null;
    render();
    try {
      checkResult = await api.runtimeCheck({ signal: ctx.signal });
      toast(checkResult.contractTestsPassed && !checkResult.blocked.length ? "Compatibility check passed" : "Compatibility check found problems", checkResult.contractTestsPassed && !checkResult.blocked.length ? "success" : "warning");
    } catch (error) {
      checkError = error;
    } finally {
      busy = false;
      if (ctx.alive()) render();
    }
  }

  render();
  loadAdministration();
}

function auditDetails(event) {
  const details = event.details ?? {};
  const entries = Object.entries(details).filter(([, value]) => value !== null && value !== undefined && !(Array.isArray(value) && !value.length));
  if (!entries.length) return h("span", { class: "muted" }, "—");
  return h(
    "span",
    { class: "cell-stack" },
    entries.map(([key, value]) =>
      h(
        "span",
        null,
        h("span", { class: "muted" }, `${key} `),
        Array.isArray(value)
          ? value.map((item) => chip(typeof item === "string" ? item : JSON.stringify(item)))
          : typeof value === "string" && /^[0-9a-f]{32,}$/.test(value)
            ? idValue(value, { length: 16 })
            : h("code", null, typeof value === "string" ? value : JSON.stringify(value)),
      ),
    ),
  );
}

function workerCommand(action, workspace) {
  return `systemctl ${action} orcheo-worker@${workspace}`;
}

function checkSummary(result) {
  const passed = result.contractTestsPassed && !result.blocked.length;
  return h(
    "div",
    { class: "check-result" },
    passed
      ? callout("success", "Every checked revision can run", h("p", null, "Contract tests passed and stored fixtures passed for the active runtime."))
      : callout("warning", "Some revisions are blocked", h("p", null, "Blocked revisions can't run with the active runtime and server builds until their evidence passes or they are republished.")),
    result.superseded?.length ? callout("info", "Historical policies changed", h("p", null, "These revisions cannot run with their old policies. Re-point any triggers using them to a reviewed replacement.")) : null,
    kv([
      ["Runtime", idValue(result.runtime, { length: 16 })],
      ["Contract tests", result.contractTestsPassed ? badge("passed", "success") : badge("failed", "danger")],
      result.browser ? ["Browser", h("span", null, `${describe(result.browser).title}. ${describe(result.browser).hint ?? ""} `, h("code", null, result.browser))] : null,
      ["Checked", plural(result.checkedRevisions.length, "revision")],
      ["Blocked", result.blocked.length ? result.blocked.map((revision) => chip(revision)) : h("span", { class: "muted" }, "None")],
      result.superseded?.length ? ["Stale historical revisions", result.superseded.map((revision) => chip(revision))] : null,
    ]),
  );
}

function recoveryCard() {
  return card({
    title: "Recover the history",
    subtitle: "The console can't acknowledge a loss. These steps need host access.",
    body: [
      h(
        "ol",
        { class: "steps-list" },
        h("li", null, "Keep execution paused. Stop the worker and confirm that its entire execution group has exited."),
        h("li", null, "Stop the API and quiesce other mutating database sessions. Restore the base backup and replay the retained WAL to the precise history head, then restart the API."),
        h("li", null, "If the complete history is irretrievable, record an explicit acknowledgment on the host:"),
      ),
      codeView('orcheo workspace acknowledge-loss --reason "Describe the lost history and reconciliation" --json', { language: "shell", label: "Acknowledge loss command" }),
      h("p", { class: "hint" }, "Then review connection policies and access grants, reconcile possible external writes, and resume execution. See the operator guide for details."),
    ],
  });
}
