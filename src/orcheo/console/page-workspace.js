import { api } from "./api.js";
import { AUDIT_ACTIONS, PERMISSIONS } from "./messages.js";
import {
  badge,
  button,
  callout,
  card,
  chip,
  codeView,
  confirmDialog,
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
} from "./ui.js";

export function mount(root, ctx) {
  ctx.setTitle("Workspace");
  let busy = false;
  let checkResult = null;
  let checkError = null;
  let actionError = null;
  const agentsSlot = h("div");
  const grantsSlot = h("div");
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
      h("div", { class: "grid-2" }, executionCard(status, admin), accessCard(status)),
      agentsSlot,
      admin ? grantsSlot : null,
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
    loadAgents();
    if (ctx.can("administer")) {
      loadGrants();
      loadAudit();
    }
  }

  async function loadGrants() {
    try {
      const { grants } = await api.grants({ signal: ctx.signal });
      if (ctx.alive()) replace(grantsSlot, grantsCard(grants));
    } catch (error) {
      if (ctx.alive()) replace(grantsSlot, card({ title: "Access", body: errorCallout(error, { retry: loadGrants }) }));
    }
  }

  function grantsCard(grants) {
    return card({
      title: "Access",
      subtitle: "Every actor with a grant in this workspace. Change grants on the host with orcheo grants apply.",
      body: table({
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
                row.token ? h("span", null, "API token") : null,
              ),
          },
        ],
        rows: grants,
      }),
    });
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
      subtitle: "Reruns raw contract tests and every revision's stored fixtures against the active runtime and server builds, then records the evidence that runs require.",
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
    kv([
      ["Runtime", idValue(result.runtime, { length: 16 })],
      ["Contract tests", result.contractTestsPassed ? badge("passed", "success") : badge("failed", "danger")],
      ["Checked", plural(result.checkedRevisions.length, "revision")],
      ["Blocked", result.blocked.length ? result.blocked.map((revision) => chip(revision)) : h("span", { class: "muted" }, "None")],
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
