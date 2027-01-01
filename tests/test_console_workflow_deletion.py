"""Console controls for reviewing and deleting workflows."""

from console_page import needs_node, run_page

pytestmark = needs_node


def test_workflow_list_has_no_deleted_toggle(tmp_path):
    result = run_page(tmp_path, """
const page = await import("./console/page-recipes.js");
let calls = 0;
api.workflows = async () => {
  calls++;
  return [{ recipe: "active", head: "r1", revisions: 1, steps: 1, writeSet: [] }];
};
dom.mount(page, { query: new URLSearchParams("deleted=1") });
await dom.settle();
report({ calls, active: dom.text().includes("active"), show: dom.buttons("Show deleted").length,
  hide: dom.buttons("Hide deleted").length });
""")
    assert result == {"calls": 1, "active": True, "show": 0, "hide": 0}


def test_delete_requires_confirmation_and_reports_blockers(tmp_path):
    result = run_page(tmp_path, """
const page = await import("./console/page-recipe.js");
let deletedAt = null;
const calls = [];
api.history = async () => [{ revision: "r1" }];
api.workflow = async () => ({ head: "r1", deletedAt });
api.revisionText = async () => ({ revision: "r1", parent: "new", fixtures: {},
  lock: { plan: { version: 1, route: ["fetch"], steps: { fetch: { tool: "demo.read", effect: "read" } }, inputs: {} } } });
api.previewWorkflowDeletion = async () => ({ triggerCount: 2, revisionCount: 3, runCount: 4, confirmation: "signed" });
api.deleteWorkflow = async (recipe, confirmation) => { calls.push([recipe, confirmation]); throw new ApiError("WORKFLOW_DELETE_CHANGED"); };
let leave = dom.mount(page, { params: { recipe: "notes" } });
await dom.settle();
await dom.press("Delete workflow");
await dom.press("Cancel");
const cancelled = calls.length === 0;
await dom.press("Delete workflow");
await dom.press("Delete workflow", dom.one((node) => node.tagName === "DIALOG", "dialog"));
const blocked = dom.text().includes("Workflow changed");
leave();
deletedAt = "2026-12-01T00:00:00Z";
dom.mount(page, { params: { recipe: "notes" } });
await dom.settle();
report({ cancelled, blocked, calls, noDelete: !dom.text().includes("Delete workflow"), history: dom.text().includes("Deleted") });
""")
    assert result == {"cancelled": True, "blocked": True, "calls": [["notes", "signed"]], "noDelete": True, "history": True}

def test_delete_without_triggers_and_preview_blockers(tmp_path):
    result = run_page(tmp_path, """
const page = await import("./console/page-recipe.js");
api.history = async () => [{ revision: "r1" }];
api.workflow = async () => ({ head: "r1" });
api.revisionText = async () => ({ revision: "r1", parent: "new", fixtures: {},
  lock: { plan: { version: 1, route: ["fetch"], steps: { fetch: { tool: "demo.read", effect: "read" } }, inputs: {} } } });
let blocked = true, calls = [];
api.previewWorkflowDeletion = async () => {
  if (blocked) throw new ApiError("WORKFLOW_RUNS_ACTIVE");
  return { triggerCount: 0, revisionCount: 1, runCount: 0, confirmation: "empty" };
};
api.deleteWorkflow = async (...args) => { calls.push(args.slice(0, 2)); };
dom.mount(page, { params: { recipe: "notes" } });
await dom.settle();
await dom.press("Delete workflow");
const error = dom.text().includes("Workflow has unfinished runs");
blocked = false;
await dom.press("Delete workflow");
const dialog = dom.text().includes("permanently deletes");
await dom.press("Delete workflow", dom.one((node) => node.tagName === "DIALOG", "dialog"));
report({ error, dialog, calls });
""")
    assert result == {"error": True, "dialog": True, "calls": [["notes", "empty"]]}
