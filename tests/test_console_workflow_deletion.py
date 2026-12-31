"""Console controls for reviewing and deleting workflows."""

import pytest
from console_page import needs_node, run_page

pytestmark = needs_node


def test_workflow_list_can_show_deleted_history(tmp_path):
    result = run_page(tmp_path, """
const page = await import("./console/page-recipes.js");
const calls = [];
api.workflows = async (include) => {
  calls.push(include);
  const active = { recipe: "active", head: "r1", revisions: 1, steps: 1, writeSet: [] };
  return include ? [active, { ...active, recipe: "archived", deletedAt: "2026-12-01T00:00:00Z" }] : [active];
};
dom.mount(page);
await dom.settle();
const hidden = !dom.text().includes("archived");
await dom.press("Show deleted");
report({ hidden, calls, shown: dom.text().includes("archived"), deleted: dom.text().includes("deleted") });
""")
    assert result == {"hidden": True, "calls": [False, True], "shown": True, "deleted": True}


@pytest.mark.parametrize("stale_failure", [False, True])
def test_workflow_list_ignores_superseded_responses(tmp_path, stale_failure):
    result = run_page(tmp_path, """
const page = await import("./console/page-recipes.js");
const active = { recipe: "active", head: "r1", revisions: 1, steps: 1, writeSet: [] };
let resolveShow, rejectShow;
api.workflows = (include) => include
  ? new Promise((resolve, reject) => { resolveShow = resolve; rejectShow = reject; })
  : Promise.resolve([active]);
dom.mount(page);
await dom.settle();
await dom.press("Show deleted");
await dom.press("Hide deleted");
if (stale_failure) rejectShow(new ApiError("ACCESS_DENIED"));
else resolveShow([active, { ...active, recipe: "archived", deletedAt: "2026-12-01T00:00:00Z" }]);
await dom.settle();
report({ active: dom.text().includes("active"), archived: dom.text().includes("archived"),
  error: dom.text().includes("Access denied"), show: dom.buttons("Show deleted").length });
""", stale_failure=stale_failure)
    assert result == {"active": True, "archived": False, "error": False, "show": 1}


def test_delete_requires_confirmation_and_reports_blockers(tmp_path):
    result = run_page(tmp_path, """
const page = await import("./console/page-recipe.js");
let deletedAt = null;
const calls = [];
api.history = async () => [{ revision: "r1" }];
api.workflow = async () => ({ head: "r1", deletedAt });
api.revisionText = async () => ({ revision: "r1", parent: "new", fixtures: {},
  lock: { plan: { version: 1, route: ["fetch"], steps: { fetch: { tool: "demo.read", effect: "read" } }, inputs: {} } } });
api.previewWorkflowDeletion = async () => ({ triggerCount: 2, confirmation: "signed" });
api.deleteWorkflow = async (recipe, confirmation) => { calls.push([recipe, confirmation]); throw new ApiError("WORKFLOW_DELETE_CHANGED"); };
let leave = dom.mount(page, { params: { recipe: "notes" } });
await dom.settle();
await dom.press("Delete workflow");
await dom.press("Cancel");
const cancelled = calls.length === 0;
await dom.press("Delete workflow");
await dom.press("Delete workflow", dom.one((node) => node.tagName === "DIALOG", "dialog"));
const blocked = dom.text().includes("Workflow triggers changed");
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
  return { triggerCount: 0, confirmation: "empty" };
};
api.deleteWorkflow = async (...args) => { calls.push(args.slice(0, 2)); };
dom.mount(page, { params: { recipe: "notes" } });
await dom.settle();
await dom.press("Delete workflow");
const error = dom.text().includes("Workflow has unfinished runs");
blocked = false;
await dom.press("Delete workflow");
const dialog = dom.text().includes("Revision and run history");
await dom.press("Delete workflow", dom.one((node) => node.tagName === "DIALOG", "dialog"));
report({ error, dialog, calls });
""")
    assert result == {"error": True, "dialog": True, "calls": [["notes", "empty"]]}
