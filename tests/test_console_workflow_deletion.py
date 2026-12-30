"""Console controls for reviewing and deleting workflows."""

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


def test_delete_requires_confirmation_and_reports_blockers(tmp_path):
    result = run_page(tmp_path, """
const page = await import("./console/page-recipe.js");
let deletedAt = null;
const calls = [];
api.history = async () => [{ revision: "r1" }];
api.workflow = async () => ({ head: "r1", deletedAt });
api.revisionText = async () => ({ revision: "r1", parent: "new", fixtures: {},
  lock: { plan: { version: 1, route: ["fetch"], steps: { fetch: { tool: "demo.read", effect: "read" } }, inputs: {} } } });
api.deleteWorkflow = async (recipe) => { calls.push(recipe); throw new ApiError("WORKFLOW_TRIGGERS_ACTIVE"); };
let leave = dom.mount(page, { params: { recipe: "notes" } });
await dom.settle();
await dom.press("Delete workflow");
await dom.press("Cancel");
const cancelled = calls.length === 0;
await dom.press("Delete workflow");
await dom.press("Delete workflow", dom.one((node) => node.tagName === "DIALOG", "dialog"));
const blocked = dom.text().includes("Workflow has active triggers");
leave();
deletedAt = "2026-12-01T00:00:00Z";
dom.mount(page, { params: { recipe: "notes" } });
await dom.settle();
report({ cancelled, blocked, calls, noDelete: !dom.text().includes("Delete workflow"), history: dom.text().includes("Deleted") });
""")
    assert result == {"cancelled": True, "blocked": True, "calls": ["notes"], "noDelete": True, "history": True}
