"""Check connection card layout and keyboard controls in a local browser."""

import os
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from playwright.sync_api import sync_playwright

from console_page import CONSOLE
from orcheo import bundled


class QuietConsole(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def use_installed_shell(monkeypatch):
    # Orcheo installs only the headless shell. Playwright's executable_path
    # points to the full Chromium build, which need not be installed.
    if bundled.installed():
        configured, _ = bundled.locations(os.environ)
        # Set this before starting the Playwright driver.
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", configured)
        return True
    return False


def browser_launch_options(playwright, shell):
    if shell:
        return {}
    chromium = Path(playwright.chromium.executable_path)
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = chromium if chromium.exists() else chrome
    if not executable.exists():
        pytest.skip("Chromium or local Chrome is not installed")
    return {"executable_path": str(executable)}


def test_shell_only_install_uses_playwright_default(monkeypatch):
    monkeypatch.setattr(bundled, "installed", lambda: True)
    assert use_installed_shell(monkeypatch)
    # The full Chromium executable need not exist or even be queried.
    assert browser_launch_options(object(), True) == {}


def test_cards_fit_narrow_and_wide_viewports(monkeypatch):
    shell = use_installed_shell(monkeypatch)
    with sync_playwright() as playwright:
        options = browser_launch_options(playwright, shell)
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietConsole, directory=str(CONSOLE)))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            browser = playwright.chromium.launch(**options)
            try:
                page = browser.new_page()
                page.route("**/cards-test.html", lambda route: route.fulfill(
                    content_type="text/html",
                    body='<!doctype html><link rel="stylesheet" href="/app.css"><main id="root"></main>',
                ))
                page.goto(f"http://127.0.0.1:{server.server_port}/cards-test.html")
                page.evaluate("""async () => {
                  const { api } = await import("/api.js");
                  const page = await import("/page-connections.js");
                  const remote = { id: "conn_" + "x".repeat(150), alias: "tracker", package: "tracker",
                    kind: "remote", url: "https://mcp.example.invalid/" + "long".repeat(100),
                    auth: "oauth", signIn: "required", enabled: true, snapshot: { tools: 2 },
                    disabledTools: [] };
                  api.connections = async () => [remote, { ...remote, id: "other", alias: "other" }];
                  page.mount(document.querySelector("#root"), { setTitle() {}, can: () => true,
                    alive: () => true, signal: new AbortController().signal });
                }""")
                page.get_by_role("button", name="Details for tracker").wait_for()
                for width in (360, 1280):
                    page.set_viewport_size({"width": width, "height": 900})
                    disclosure = page.get_by_role("button", name="Details for tracker")
                    disclosure.focus()
                    disclosure.press("Enter")
                    assert disclosure.get_attribute("aria-expanded") == "true"
                    assert page.locator(".connection-card").evaluate_all(
                        "cards => cards.every(c => c.scrollWidth <= c.clientWidth + 1)"
                    )
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    disclosure.press("Space")
                    menu = page.get_by_role("button", name="More actions for tracker")
                    menu.focus()
                    menu.press("Enter")
                    assert menu.get_attribute("aria-expanded") == "true"
                    assert page.locator(".connection-menu-options:visible").evaluate("""el => {
                      const menu = el.getBoundingClientRect();
                      const card = el.closest(".connection-card").getBoundingClientRect();
                      const next = el.closest(".connection-card").nextElementSibling.getBoundingClientRect();
                      const contained = menu.left >= card.left && menu.right <= card.right
                        && menu.top >= card.top && menu.bottom <= card.bottom;
                      const noOverlap = menu.right <= next.left || menu.left >= next.right
                        || menu.bottom <= next.top || menu.top >= next.bottom;
                      return contained && noOverlap;
                    }""")
                    page.keyboard.press("Tab")
                    assert page.evaluate("document.activeElement.textContent") == "Rename"
                    page.keyboard.press("Escape")
                    assert menu.get_attribute("aria-expanded") == "false"
                    assert menu.evaluate("el => el === document.activeElement")
            finally:
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def test_secret_binding_dialog_has_two_columns_at_narrow_and_wide_widths(monkeypatch):
    shell = use_installed_shell(monkeypatch)
    with sync_playwright() as playwright:
        options = browser_launch_options(playwright, shell)
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietConsole, directory=str(CONSOLE)))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            browser = playwright.chromium.launch(**options)
            try:
                page = browser.new_page()
                page.route("**/bindings-test.html", lambda route: route.fulfill(
                    content_type="text/html",
                    body='<!doctype html><link rel="stylesheet" href="/app.css"><main id="root"></main>',
                ))
                page.goto(f"http://127.0.0.1:{server.server_port}/bindings-test.html")
                page.evaluate("""async () => {
                  const { api } = await import("/api.js");
                  const page = await import("/page-connections.js");
                  api.connections = async () => [{ id: "local", alias: "demo", package: "demo",
                    enabled: true, policy: {}, allowedTools: [], secretBindable: true,
                    secretRequirements: ["API_KEY", "API_TOKEN"].map(env => ({ env, required: true })) }];
                  api.secrets = async () => ({ secrets: [{ id: "secret_1", name: "test" }] });
                  page.mount(document.querySelector("#root"), { setTitle() {}, can: () => true,
                    alive: () => true, signal: new AbortController().signal });
                }""")
                for width in (360, 1280):
                    page.set_viewport_size({"width": width, "height": 900})
                    assert page.get_by_role("button", name="Bind secrets").count() == 1
                    page.get_by_role("button", name="Bind secrets").click()
                    dialog = page.get_by_role("dialog")
                    assert dialog.get_by_role("columnheader").count() == 2
                    assert dialog.get_by_role("combobox").count() == 2
                    assert dialog.evaluate("""el => {
                      const r = el.getBoundingClientRect();
                      const cells = [...el.querySelectorAll("tbody tr")].map(tr =>
                        [...tr.children].map(c => c.getBoundingClientRect()));
                      return r.left >= 0 && r.right <= innerWidth &&
                        cells.every(([a, b]) => a.right <= b.left + 1);
                    }""")
                    dialog.get_by_role("button", name="Cancel").click()
            finally:
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
