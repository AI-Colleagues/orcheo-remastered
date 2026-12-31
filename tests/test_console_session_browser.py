"""Check shared sessions with real browser storage and Web Locks."""

from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from orcheo.api import create_server


def test_persistent_profile_tabs_coordinate_refresh_and_signout(tmp_path):
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed")
        server = create_server(SimpleNamespace(workspace="default"), port=0)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        profile = str(tmp_path / "profile")
        refreshes = []
        current = {"access": "a", "refresh": "r", "revoked": False}

        def install(context):
            def handle(route):
                path = route.request.url.split(origin)[-1]
                if path == "/ui/session-test.html":
                    route.fulfill(content_type="text/html", body="<!doctype html><body>Session test</body>")
                    return
                if path == "/auth/refresh":
                    body = route.request.post_data_json
                    refreshes.append(body["refreshToken"])
                    assert body["refreshToken"] == current["refresh"]
                    current.update(access=body["nextAccessToken"], refresh=body["nextRefreshToken"])
                    data = {"accessToken": current["access"], "refreshToken": current["refresh"], "expiresIn": 900}
                elif path == "/auth/logout":
                    assert route.request.headers["authorization"] == "Bearer " + current["refresh"]
                    current["revoked"] = True
                    data = {"signedOut": True}
                elif path == "/workspace":
                    assert route.request.headers["authorization"] == "Bearer " + current["access"]
                    data = "ok"
                else:
                    route.continue_()
                    return
                route.fulfill(json={"version": 1, "ok": True, "data": data})

            context.route("**/*", handle)

        def open_tab(context):
            page = context.new_page()
            page.goto(origin + "/ui/session-test.html")
            page.evaluate("async () => { window.client = await import('./api.js'); }")
            return page

        context = None
        try:
            context = playwright.chromium.launch_persistent_context(profile, headless=True)
            install(context)
            first = open_tab(context)
            first.evaluate("() => client.setSession({accessToken:'a',refreshToken:'r',expiresIn:900})")
            context.close()
            context = playwright.chromium.launch_persistent_context(profile, headless=True)
            install(context)
            first, second = open_tab(context), open_tab(context)
            assert first.evaluate("() => client.getToken()") == "a"
            first.evaluate("""() => {
              const key = 'orcheo.console.session';
              const value = JSON.parse(localStorage.getItem(key));
              value.expiresAt = value.renewAt = 0;
              localStorage.setItem(key, JSON.stringify(value));
            }""")
            first.evaluate("""() => {
              window.held = false;
              navigator.locks.request('orcheo.console.session', () => new Promise(resolve => {
                window.release = resolve;
                window.held = true;
              }));
            }""")
            first.wait_for_function("() => window.held")
            for page in (first, second):
                page.evaluate("""() => {
                  window.result = null;
                  client.request('GET', '/workspace').then(v => window.result = v)
                    .catch(e => window.result = e.code);
                }""")
            first.evaluate("() => window.release()")
            for page in (first, second):
                page.wait_for_function("() => window.result !== null")
                assert page.evaluate("() => window.result") == "ok"
            assert refreshes == ["r"]
            second.evaluate("() => client.signOutSession()")
            first.wait_for_function("() => !client.getToken()")
            assert current["revoked"]
        finally:
            if context:
                context.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
