"""Check the console navigation with a synthetic session and API responses."""

from console_page import needs_node, run_page

pytestmark = needs_node


def test_workflows_navigation_uses_the_workflow_icon(tmp_path):
    result = run_page(
        tmp_path,
        """
        const events = {};
        const root = document.createElement("div");
        document.body.append(root);
        document.getElementById = (id) => id === "app" ? root : null;
        window.addEventListener = (name, callback) => (events[name] = callback);
        window.scrollTo = () => {};
        api.workspace = async () => ({ workspace: "test", actor: "test", permissions: ["read"], verified: true });
        api.workflows = async () => [];
        api.recipes = async () => [];
        api.runs = async () => ({ runs: [], next: null });
        setToken("synthetic-test-token");
        location.hash = "#/workflows";
        await import("./console/app.js");
        await dom.settle();
        const navLink = (label) => dom.one((node) => node.tagName === "A" && node.className.includes("nav-link") && node.textContent === label);
        const svg = (link) => link.children[0];
        const shape = (link) => ({
          attributes: svg(link).attributes,
          paths: svg(link).children.map((path) => path.getAttribute("d")),
        });
        const workflows = navLink("Workflows");
        const active = { href: workflows.href, current: workflows.getAttribute("aria-current"),
          className: workflows.className, shape: shape(workflows), other: shape(navLink("Runs")).attributes };
        location.hash = "#/runs";
        events.hashchange();
        await dom.settle();
        const inactive = { current: workflows.getAttribute("aria-current"), className: workflows.className,
          shape: shape(workflows) };
        report({ active, inactive });
        """,
    )
    active, inactive = result["active"], result["inactive"]
    assert active["href"] == "#/workflows"
    assert active["current"] == "page" and "active" in active["className"].split()
    assert inactive["current"] is None and "active" not in inactive["className"].split()
    assert inactive["shape"] == active["shape"]
    attrs = active["shape"]["attributes"]
    assert attrs["viewBox"] == "0 0 24 24"
    assert attrs["width"] == attrs["height"] == "18"
    assert attrs["stroke"] == "currentColor" and attrs["stroke-width"] == "2"
    assert attrs["aria-hidden"] == "true"
    assert all(attrs[key] == active["other"][key] for key in ("width", "height", "stroke", "stroke-width"))
    # Two rounded steps and the two connectors of the Lucide workflow icon.
    assert active["shape"]["paths"] == [
        "M5 3h4a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z",
        "M7 11v4a4 4 0 0 0 4 4h2",
        "M15 13h4a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2h-4a2 2 0 0 1-2-2v-4a2 2 0 0 1 2-2z",
        "M17 13V9a4 4 0 0 0-4-4h-2",
    ]
