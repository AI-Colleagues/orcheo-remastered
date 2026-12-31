"""Connection cards retain actions, identity and impact across disclosure and refresh."""

from console_page import needs_node, run_page

pytestmark = needs_node

SETUP = """
const remote = {
  id: "conn_" + "x".repeat(90), alias: "tracker", package: "tracker",
  kind: "remote", url: "https://mcp.example.invalid/" + "long".repeat(70),
  auth: "oauth", signIn: "required", enabled: true, snapshot: { tools: 3, listed: "2026-12-01T00:00:00Z" },
  disabledTools: ["tracker.delete"],
};
const local = { id: "local_1", alias: "files", package: "filesystem", kind: "local",
  enabled: true, policyVersion: "v1", policy: {}, allowedTools: ["filesystem.write"] };
const builtin = { ...local, id: "builtin_1", alias: "browser", package: "browser", kind: "builtin" };
const page = await import("./console/page-connections.js");
const byLabel = (label) => dom.one((n) => n.getAttribute("aria-label") === label, label);
const byId = (id) => dom.one((n) => n.id === id, id);
"""


def test_cards_share_summary_and_disclose_full_values(tmp_path):
    result = run_page(tmp_path, SETUP + """
      api.connections = async () => [remote, local, builtin];
      dom.mount(page);
      await dom.settle();
      const cards = dom.all((n) => n.classList.contains("connection-card"));
      const details = byLabel("Details for tracker");
      const panel = byId(details.getAttribute("aria-controls"));
      const before = [details.getAttribute("aria-expanded"), panel.hidden];
      details.click();
      const after = [details.getAttribute("aria-expanded"), panel.hidden];
      const shown = panel.textContent;
      const copy = dom.all((n) => n.getAttribute("aria-label") === "Copy server URL", panel).length;
      details.click();
      report({ cards: cards.length, summaries: cards.map((c) => dom.all((n) => n.classList.contains("connection-heading"), c).length),
        before, after, closed: panel.hidden, url: shown.includes(remote.url), id: shown.includes(remote.id),
        disabled: shown.includes("tracker.delete"), copy, signIn: dom.buttons("Sign in").length,
        tools: dom.buttons("Tools").length });
    """)
    assert result == {
        "cards": 3, "summaries": [1, 1, 1], "before": ["false", True],
        "after": ["true", False], "closed": True, "url": True, "id": True,
        "disabled": True, "copy": 1, "signIn": 1, "tools": 3,
    }


def test_local_servers_have_no_remove_action(tmp_path):
    result = run_page(tmp_path, SETUP + """
      api.connections = async () => [local, builtin, remote];
      dom.mount(page);
      await dom.settle();
      const localActions = dom.all((n) => n.getAttribute("aria-label") === "More actions for files");
      const builtinActions = dom.all((n) => n.getAttribute("aria-label") === "More actions for browser");
      const remoteActions = byLabel("More actions for tracker");
      remoteActions.click();
      report({ localActions: localActions.length, builtinActions: builtinActions.length,
        remoteRemove: dom.buttons("Remove").length });
    """)
    assert result == {"localActions": 0, "builtinActions": 0, "remoteRemove": 1}


def test_secret_status_and_primary_action_are_visible_without_expanding(tmp_path):
    result = run_page(tmp_path, SETUP + """
      api.connections = async () => [
        { ...local, secretBindable: true, secretBindingStatus: { required: 2, bound: 0 } },
        { ...local, id: "local_2", alias: "ready", secretBindable: true,
          secretBindingStatus: { required: 2, bound: 2 } },
        builtin,
      ];
      dom.mount(page);
      await dom.settle();
      const cards = dom.all((n) => n.classList.contains("connection-card"));
      const pending = cards[1];
      const ready = cards[2];
      report({
        pending: pending.textContent.includes("Needs secrets · 0/2"),
        ready: !ready.textContent.includes("Secrets bound") && !ready.textContent.includes("Needs secrets"),
        primary: dom.buttons("Bind secrets", pending)[0].classList.contains("btn-primary"),
        readyPrimary: dom.buttons("Bind secrets", ready)[0].classList.contains("btn-primary"),
        detailsClosed: dom.one((n) => n.classList.contains("connection-details"), "details", pending).hidden,
      });
    """)
    assert result == {"pending": True, "ready": True, "primary": True,
                      "readyPrimary": False, "detailsClosed": True}


def test_menu_is_keyboard_disclosable_and_remove_reviews_impact(tmp_path):
    result = run_page(tmp_path, SETUP + """
      const calls = [];
      api.connections = async () => [remote];
      api.removeConnection = async (id, body) => {
        calls.push(body);
        return { blocked: [{ recipe: "notes", revision: "rev_123456", head: true }],
          triggers: [], impactDigest: "impact" };
      };
      dom.mount(page);
      await dom.settle();
      const toggle = byLabel("More actions for tracker");
      const options = byId(toggle.getAttribute("aria-controls"));
      const initial = [toggle.getAttribute("aria-expanded"), options.hidden];
      toggle.click();
      const open = [toggle.getAttribute("aria-expanded"), options.hidden];
      options.parent.dispatch("keydown", { key: "Escape" });
      const escaped = [toggle.getAttribute("aria-expanded"), options.hidden, document.activeElement === toggle];
      toggle.click();
      await dom.press("Remove", options);
      const dialog = dom.one((n) => n.tagName === "DIALOG", "confirmation");
      const warning = dialog.textContent.includes("can't be undone") && dialog.textContent.includes("notes");
      await dom.press("Cancel", dialog);
      report({ initial, open, escaped, warning, calls, closed: options.hidden });
    """)
    assert result == {"initial": ["false", True], "open": ["true", False],
                      "escaped": ["false", True, True], "warning": True,
                      "calls": [{"dryRun": True}], "closed": True}


def test_refresh_keeps_changes_and_affected_steps_after_reload(tmp_path):
    result = run_page(tmp_path, SETUP + """
      const calls = [];
      api.connections = async () => [remote];
      api.refreshRemote = async (id) => {
        calls.push(id);
        return { changes: { added: ["tracker.new"], removed: ["tracker.old"], changed: ["tracker.edit"] },
          affected: [{ recipe: "notes", revision: "rev_123456", step: "write", tool: "tracker.edit" }] };
      };
      api.remoteTools = async () => ({ connection: remote, tools: [{ tool: "tracker.read", title: "", summary: "",
        effect: "read", revisions: [], fingerprint: "fp", disabled: false }] });
      dom.mount(page);
      await dom.settle();
      byLabel("Details for tracker").click();
      await dom.press("Refresh tools");
      const shown = dom.text();
      const stillExpanded = byLabel("Details for tracker").getAttribute("aria-expanded");
      await dom.press("Tools");
      report({ calls: calls.length, changes: ["Added", "Removed", "Changed", "tracker.new", "tracker.old", "tracker.edit", "write"].every((x) => shown.includes(x)),
        warning: shown.includes("published steps now fail before sending"), stillExpanded,
        tools: dom.text().includes("tracker.read") });
    """)
    assert result == {"calls": 1, "changes": True, "warning": True,
                      "stillExpanded": "true", "tools": True}


def test_stalwart_confirmed_and_pending_mailboxes_are_distinct(tmp_path):
    result = run_page(tmp_path, SETUP + """
      api.connections = async () => [
        { ...remote, stalwartMailbox: { email: "owner@example.invalid", pending: false },
          directMailbox: { workspaceId: "ws_one", mailboxId: "mbx_one" } },
        { ...remote, id: "conn_pending", alias: "pending", stalwartMailbox: { email: null, pending: true },
          directMailbox: { workspaceId: "ws_one", mailboxId: "mbx_pending" } },
      ];
      dom.mount(page);
      await dom.settle();
      byLabel("Details for tracker").click();
      byLabel("Details for pending").click();
      report({ address: dom.text().includes("owner@example.invalid"), pending: dom.text().includes("Pending confirmation"),
        pendingBadge: dom.text().includes("mailbox pending") });
    """)
    assert result == {"address": True, "pending": True, "pendingBadge": True}
