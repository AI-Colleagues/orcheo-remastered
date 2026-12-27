"""Console session renewal against a synthetic API, with a controllable clock."""

from console_page import needs_node, run_page

pytestmark = needs_node

SETUP = """
const { request, setSession } = await import("./console/api.js");
let now = 1_000_000;
Date.now = () => now;
const tokens = (accessToken, refreshToken, expiresIn) => ({ accessToken, refreshToken, expiresIn });
const calls = [];
const reply = (data) => ({ status: 200, json: async () => ({ version: 1, ok: true, data }) });
const denied = () => ({
  status: 409,
  json: async () => ({ version: 1, ok: false, diagnostics: [{ code: "ACCESS_DENIED" }] }),
});
const record = (url, options) => {
  const path = url.pathname.endsWith("/auth/refresh") ? "/auth/refresh" : "/" + url.pathname.split("/").at(-1);
  const call = { path, auth: options.headers.Authorization ?? null,
    body: options.body ? JSON.parse(options.body) : null };
  calls.push(call);
  return call;
};
"""


def test_short_tokens_do_not_rotate_on_every_request(tmp_path):
    result = run_page(tmp_path, SETUP + """
    setSession(tokens("a", "r", 30), "session");
    globalThis.fetch = async (url, options) => {
      const call = record(url, options);
      if (call.path === "/auth/refresh") return reply(tokens("b", "s", 20));
      return reply("ok");
    };
    await Promise.all([request("GET", "/one"), request("GET", "/two")]);
    now += 10_000;
    await request("GET", "/three");
    report(calls);
    """)
    assert [call["path"] for call in result] == ["/one", "/two", "/three"]
    assert all(call["auth"] == "Bearer a" for call in result)


def test_denied_short_token_shares_one_rotation_and_retries_once(tmp_path):
    result = run_page(tmp_path, SETUP + """
    setSession(tokens("a", "r", 30), "session");
    globalThis.fetch = async (url, options) => {
      const call = record(url, options);
      if (call.path === "/auth/refresh") return reply(tokens("b", "s", 15));
      return call.auth === "Bearer a" ? denied() : reply("ok");
    };
    const values = await Promise.all([request("GET", "/one"), request("GET", "/two")]);
    await request("GET", "/three");
    report({ calls, values });
    """)
    assert result["values"] == ["ok", "ok"]
    refresh = [call for call in result["calls"] if call["path"] == "/auth/refresh"]
    assert len(refresh) == 1
    assert refresh[0]["body"] == {"refreshToken": "r"}
    assert [call["auth"] for call in result["calls"] if call["path"] == "/three"] == ["Bearer b"]


def test_long_tokens_renew_at_margin_then_stop_when_short(tmp_path):
    result = run_page(tmp_path, SETUP + """
    setSession(tokens("a", "r", 900), "session");
    globalThis.fetch = async (url, options) => {
      const call = record(url, options);
      return call.path === "/auth/refresh" ? reply(tokens("b", "s", 45)) : reply("ok");
    };
    now += 839_000;
    await request("GET", "/before");
    now += 1_000;
    await request("GET", "/at");
    await request("GET", "/after");
    report(calls);
    """)
    assert [(call["path"], call["auth"]) for call in result] == [
        ("/before", "Bearer a"),
        ("/auth/refresh", None),
        ("/at", "Bearer b"),
        ("/after", "Bearer b"),
    ]


def test_legacy_session_waits_for_denial_and_expired_refresh_clears_it(tmp_path):
    result = run_page(tmp_path, SETUP + """
    sessionStorage.setItem("orcheo.console.session", JSON.stringify({
      id: "session", access: "a", refresh: "r", expiresAt: now + 5_000,
    }));
    globalThis.fetch = async (url, options) => {
      const call = record(url, options);
      return call.path === "/before" ? reply("ok") : denied();
    };
    await request("GET", "/before");
    now += 6_000;
    let code;
    try { await request("GET", "/expired"); } catch (error) { code = error.code; }
    report({ calls, code, stored: sessionStorage.getItem("orcheo.console.session") });
    """)
    assert [call["path"] for call in result["calls"]] == ["/before", "/expired", "/auth/refresh"]
    assert result["code"] == "ACCESS_DENIED"
    assert result["stored"] is None


def test_repeated_denial_does_not_retry_again(tmp_path):
    result = run_page(tmp_path, SETUP + """
    setSession(tokens("a", "r", 60), "session");
    globalThis.fetch = async (url, options) => {
      const call = record(url, options);
      return call.path === "/auth/refresh" ? reply(tokens("b", "s", 60)) : denied();
    };
    let code;
    try { await request("GET", "/forbidden"); } catch (error) { code = error.code; }
    report({ calls, code });
    """)
    assert [call["path"] for call in result["calls"]] == ["/forbidden", "/auth/refresh", "/forbidden"]
    assert result["code"] == "ACCESS_DENIED"
