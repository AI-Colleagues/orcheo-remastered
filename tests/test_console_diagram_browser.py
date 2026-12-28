"""Exercise the local Mermaid renderer in Chromium with synthetic plans."""
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from orcheo.api import CONSOLE_POLICY, DIAGRAM_POLICY, create_server


def svg_labels(frame):
    # Mermaid puts wrapped lines in separate tspans without a separating space.
    return frame.locator("svg text").evaluate_all(
        'elements => elements.map(el => Array.from(el.children, row => row.textContent).join(" "))'
    )


@pytest.fixture
def diagram_server():
    server = create_server(SimpleNamespace(workspace="default"), port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_mermaid_renders_in_sandbox_and_replaces_old_revision(diagram_server):
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed")
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route(
                "**/ui/diagram-test.html",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    headers={"Content-Security-Policy": CONSOLE_POLICY},
                    body='<!doctype html><html><head><link rel="stylesheet" href="app.css"></head><body></body></html>',
                ),
            )
            page.goto(f"{diagram_server}/ui/diagram-test.html")
            page.evaluate("""async () => {
              const { diagramView } = await import("./diagram-view.js");
              const leaf = { tool: "demo.read", effect: "read" };
              const plan = (name) => ({
                version: 1, route: [name], steps: { [name]: leaf },
              });
              const old = diagramView(plan("oldstep"));
              document.body.append(old.element);
              const current = diagramView({
                version: 1, route: ["first", "yes", "no"],
                steps: { first: leaf, yes: leaf, no: leaf },
                graph: {
                  edges: [{ from: "__start__", to: "first" }, { from: "yes", to: "__end__" }, { from: "no", to: "__end__" }],
                  branches: [{ from: "first", test: { op: "ne", left: { $state: ["first", "status"] }, right: "ok" }, true: "yes", false: "no" }],
                },
              });
              old.dispose();
              document.body.replaceChildren(current.element);
            }""")
            frame = page.frame_locator("iframe")
            frame.locator("svg").wait_for(timeout=20000)
            assert "first" in frame.locator("svg").text_content()
            assert "first · demo.read · read" in svg_labels(frame)
            assert 'state.first.status != "ok"' in svg_labels(frame)
            assert "oldstep" not in frame.locator("svg").text_content()
            assert frame.locator("svg script, svg foreignObject, svg a").count() == 0
            assert page.locator("iframe").get_attribute("sandbox") == "allow-scripts"
            response = page.request.get(f"{diagram_server}/ui/diagram-frame.html")
            assert response.headers["content-security-policy"] == DIAGRAM_POLICY
            assert response.headers["x-frame-options"] == "SAMEORIGIN"
            page.evaluate("""async () => {
              const { diagramView } = await import("./diagram-view.js");
              const leaf = { tool: "demo.read", effect: "read" };
              const plan = {
                version: 1, route: ["first", "yes", "no"], steps: { first: leaf, yes: leaf, no: leaf },
                graph: {
                  edges: [{ from: "__start__", to: "first" }, { from: "yes", to: "__end__" }, { from: "no", to: "__end__" }],
                  branches: [{ from: "first", test: { op: "eq", left: { $state: ["first", "status"] }, right: '<script>&#60;</script>' }, true: "yes", false: "no" }],
                },
              };
              document.body.replaceChildren(diagramView(plan).element);
            }""")
            frame.locator("svg").wait_for(timeout=20000)
            assert any('<script>&#60;</script>' in text for text in frame.locator("svg text").all_text_contents())
            assert frame.locator("svg script, svg foreignObject, svg a").count() == 0
            page.evaluate("""async () => {
              const { diagramView } = await import("./diagram-view.js");
              const leaf = { tool: "demo.read", effect: "read" };
              const plan = {
                version: 1, route: ["first", "yes", "no"], steps: { first: leaf, yes: leaf, no: leaf },
                graph: {
                  edges: [{ from: "__start__", to: "first" }, { from: "yes", to: "__end__" }, { from: "no", to: "__end__" }],
                  branches: [{ from: "first", test: { op: "eq", left: { $state: ["first"] }, right: "x".repeat(200) }, true: "yes", false: "no" }],
                },
              };
              document.body.replaceChildren(diagramView(plan).element);
            }""")
            frame.locator("svg").wait_for(timeout=20000)
            assert any("state.first ==" in text and "…" in text for text in frame.locator("svg text").all_text_contents())
            page.evaluate("""async () => {
              const { diagramView } = await import("./diagram-view.js");
              const leaf = { tool: "demo.read", effect: "read" };
              const path = { $state: ["data", "x".repeat(200)] };
              const child = { version: 1, route: ["child"], steps: { child: leaf } };
              const plan = {
                version: 1, route: ["first", "rows"],
                steps: { first: leaf, rows: { each: { over: path, concurrency: 7, plan: child } } },
                graph: {
                  edges: [{ from: "__start__", to: "first" }, { from: "rows", to: "__end__" }],
                  branches: [{ from: "first", test: { op: "eq", left: path, right: "ok" }, true: "rows", false: "__end__" }],
                },
              };
              document.body.replaceChildren(diagramView(plan).element);
            }""")
            frame.locator("svg").wait_for(timeout=20000)
            labels = ["".join(text.split()) for text in svg_labels(frame)]
            assert any('=="ok"' in text for text in labels)
            assert any("max100items·7concurrent" in text for text in labels)
            page.evaluate("""async () => {
              const { diagramView } = await import("./diagram-view.js");
              const leaf = { tool: "demo.read", effect: "read" };
              const child = { version: 1, route: ["child"], steps: { child: leaf } };
              const plan = {
                version: 1, route: ["left", "right", "rows"],
                steps: { left: leaf, right: leaf, rows: { effect: "read", each: {
                  over: { $state: ["left", "items"] }, concurrency: 2, plan: child,
                } } },
                graph: {
                  edges: [{ from: "__start__", to: "left" }, { from: "__start__", to: "right" },
                    { from: ["left", "right"], to: "rows" }, { from: "rows", to: "__end__" }],
                  branches: [],
                },
              };
              document.body.replaceChildren(diagramView(plan).element);
            }""")
            page.frame_locator("iframe").locator("svg").wait_for(timeout=20000)
            assert "Wait for all" in page.frame_locator("iframe").locator("svg").text_content()
            page.locator(".diagram-child summary").click()
            page.frame_locator("iframe").nth(1).locator("svg").wait_for(timeout=20000)
            assert "child" in page.frame_locator("iframe").nth(1).locator("svg").text_content()

            page.evaluate("""async () => {
              const { diagramView } = await import("./diagram-view.js");
              const lockText = '{"plan":{"version":1,"route":["first"],"steps":{"first":{"tool":"demo.read","effect":"read"}},"graph":{"edges":[{"from":"__start__","to":"first"}],"branches":[{"from":"first","test":{"op":"eq","left":{"$state":["data","a.b",0]},"right":[1.0,9007199254740993]},"true":"__end__","false":"__end__"}]}}}';
              const view = diagramView(JSON.parse(lockText).plan, undefined, lockText);
              document.body.replaceChildren(view.element);
            }""")
            page.frame_locator("iframe").locator("svg").wait_for(timeout=20000)
            labels = svg_labels(page.frame_locator("iframe"))
            assert any('state.data["a.b"][0]==[1.0,9007199254740993]' in
                       "".join(text.split()) for text in labels)

            page.route(
                "**/ui/mermaid-11-15-0.js",
                lambda route: route.fulfill(
                    content_type="text/javascript",
                    body="globalThis.mermaid = { initialize() {}, render() { throw new Error(); } };",
                ),
            )
            page.evaluate("""async () => {
              const { diagramView } = await import("./diagram-view.js");
              const plan = { version: 1, route: ["step"], steps: { step: { tool: "demo.read", effect: "read" } } };
              document.body.replaceChildren(diagramView(plan).element);
            }""")
            page.get_by_text("Unable to render this diagram.", exact=False).wait_for(timeout=20000)
            assert page.get_by_text("Mermaid source", exact=True).count() == 1
            assert not errors
        finally:
            browser.close()
