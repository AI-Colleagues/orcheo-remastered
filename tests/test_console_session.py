"""Shared console sessions against a synthetic rotating API."""

from console_page import needs_node, run_page

pytestmark = needs_node


def test_workspace_and_trigger_secret_rotations_use_distinct_requests(tmp_path):
    result = run_page(tmp_path, """
    const calls = [];
    globalThis.fetch = async (url, options) => {
      const start = url.pathname.includes("/workspace/") ? "/workspace/" : "/triggers/";
      const path = url.pathname.slice(url.pathname.indexOf(start));
      calls.push({ path, method: options.method, body: JSON.parse(options.body) });
      return { status: 200, json: async () => ({ version: 1, ok: true, data: {} }) };
    };
    await api.rotateWorkspaceSecret("secret_123", "synthetic", { token: "test" });
    await api.rotateTriggerSecret("trigger_123", { token: "test" });
    report(calls);
    """)
    assert result == [
        {"path": "/workspace/secrets/secret_123", "method": "PUT", "body": {"value": "synthetic"}},
        {"path": "/triggers/trigger_123/secret", "method": "POST", "body": {}},
    ]

SETUP = """
const first = await import("./console/api.js");
const second = await import("./console/api.js?second-tab");
let now = 1_000_000;
Date.now = () => now;
const tokens = (accessToken, refreshToken, expiresIn = 900) => ({ accessToken, refreshToken, expiresIn });
const reply = (data) => ({ status: 200, json: async () => ({ version: 1, ok: true, data }) });
const denied = () => ({
  status: 409,
  json: async () => ({ version: 1, ok: false, diagnostics: [{ code: "ACCESS_DENIED" }] }),
});
const calls = [];
let access = "a", refresh = "r", revoked = false, rotations = 0;
let loseResponse = false, failBefore = false;
globalThis.fetch = async (url, options) => {
  const path = url.pathname.endsWith("/auth/refresh") ? "/auth/refresh" :
    url.pathname.endsWith("/auth/logout") ? "/auth/logout" : "/workspace";
  const body = options.body ? JSON.parse(options.body) : null;
  const auth = options.headers.Authorization?.slice(7) ?? null;
  calls.push({ path, body, auth });
  if (path === "/auth/refresh") {
    if (failBefore) { failBefore = false; throw new Error("offline"); }
    if (revoked) return denied();
    if (body.refreshToken === refresh) {
      access = body.nextAccessToken;
      refresh = body.nextRefreshToken;
      rotations++;
    } else if (body.nextAccessToken !== access || body.nextRefreshToken !== refresh) {
      revoked = true;
      return denied();
    }
    if (loseResponse) { loseResponse = false; throw new Error("lost"); }
    return reply(tokens(access, refresh));
  }
  if (path === "/auth/logout") {
    if (auth !== access && auth !== refresh) return denied();
    revoked = true;
    return reply({ signedOut: true });
  }
  return !revoked && auth === access ? reply("ok") : denied();
};
first.setSession(tokens("a", "r"), "session");
"""


def test_tabs_share_rotation_and_restart_after_access_expiry(tmp_path):
    result = run_page(tmp_path, SETUP + """
    now += 900_000;
    const values = await Promise.all([
      first.request("GET", "/workspace"), second.request("GET", "/workspace"),
    ]);
    // A newly loaded module represents a tab opened after a browser restart.
    const restarted = await import("./console/api.js?restart");
    now += 900_000;
    values.push(await restarted.request("GET", "/workspace"));
    report({ values, rotations, refreshCalls: calls.filter(c => c.path === "/auth/refresh").length,
      same: first.getToken() === second.getToken() && second.getToken() === restarted.getToken() });
    """)
    assert result == {"values": ["ok", "ok", "ok"], "rotations": 2, "refreshCalls": 2, "same": True}


def test_transient_and_lost_response_recover_same_rotation(tmp_path):
    result = run_page(tmp_path, SETUP + """
    now += 900_000;
    failBefore = true;
    const errors = [];
    try { await first.request("GET", "/workspace"); } catch (e) { errors.push(e.code); }
    const kept = Boolean(first.getToken());
    loseResponse = true;
    try { await second.request("GET", "/workspace"); } catch (e) { errors.push(e.code); }
    const value = await first.request("GET", "/workspace");
    const attempts = calls.filter(c => c.path === "/auth/refresh").map(c => JSON.stringify(c.body));
    report({ errors, kept, value, rotations, identical: new Set(attempts).size, attempts: attempts.length });
    """)
    assert result == {"errors": ["SERVICE_UNAVAILABLE", "SERVICE_UNAVAILABLE"], "kept": True,
                      "value": "ok", "rotations": 1, "identical": 1, "attempts": 3}


def test_signout_revokes_shared_session_and_prevents_late_refresh(tmp_path):
    result = run_page(tmp_path, SETUP + """
    now += 900_000;
    await Promise.allSettled([first.request("GET", "/workspace"), second.signOutSession()]);
    report({ revoked, first: first.getToken(), second: second.getToken(),
      logout: calls.filter(c => c.path === "/auth/logout").length });
    """)
    assert result == {"revoked": True, "first": "", "second": "", "logout": 1}


def test_signout_after_lost_refresh_response_revokes_current_pair(tmp_path):
    result = run_page(tmp_path, SETUP + """
    now += 900_000;
    loseResponse = true;
    try { await first.request("GET", "/workspace"); } catch {}
    await second.signOutSession();
    report({ revoked, token: first.getToken(), logout: calls.filter(c => c.path === "/auth/logout").length });
    """)
    assert result == {"revoked": True, "token": "", "logout": 1}


def test_revoked_or_expired_session_is_cleared(tmp_path):
    result = run_page(tmp_path, SETUP + """
    revoked = true;
    let code;
    try { await second.request("GET", "/workspace"); } catch (e) { code = e.code; }
    report({ code, token: first.getToken(), refreshCalls: calls.filter(c => c.path === "/auth/refresh").length });
    """)
    assert result == {"code": "ACCESS_DENIED", "token": "", "refreshCalls": 1}


def test_legacy_tab_storage_migrates_and_grant_token_persists(tmp_path):
    result = run_page(tmp_path, SETUP + """
    first.clearToken();
    localStorage.removeItem("orcheo.console.sessionMigrated"); // Before the upgrade.
    sessionStorage.setItem("orcheo.console.session", JSON.stringify({ id: "old", access: "old-a", refresh: "old-r" }));
    await first.initializeSession();
    const migrated = second.getToken();
    const removed = sessionStorage.getItem("orcheo.console.session");
    first.setToken("grant");
    const shared = second.getToken();
    await second.signOutSession();
    report({ migrated, removed, shared, after: first.getToken(), logout: calls.length });
    """)
    assert result == {"migrated": "old-a", "removed": None, "shared": "grant", "after": "", "logout": 0}


def test_stale_legacy_tabs_cannot_restore_a_signed_out_session(tmp_path):
    result = run_page(tmp_path, SETUP + """
    localStorage.removeItem("orcheo.console.session");
    localStorage.removeItem("orcheo.console.sessionMigrated");
    sessionStorage.setItem("orcheo.console.session", JSON.stringify({ id: "first", access: "a", refresh: "r" }));
    await first.initializeSession();
    await second.signOutSession();
    // Simulate a different legacy tab, which was not present during migration.
    sessionStorage.setItem("orcheo.console.session", JSON.stringify({ id: "other", access: "other-a", refresh: "other-r" }));
    sessionStorage.setItem("orcheo.console.token", "old-grant");
    await second.initializeSession();
    report({ token: first.getToken(), session: sessionStorage.getItem("orcheo.console.session"),
      grant: sessionStorage.getItem("orcheo.console.token"), revoked });
    """)
    assert result == {"token": "", "session": None, "grant": None, "revoked": True}


def test_legacy_grant_cannot_reappear_after_explicit_signout(tmp_path):
    result = run_page(tmp_path, SETUP + """
    first.setToken("new-grant");
    await second.signOutSession();
    sessionStorage.setItem("orcheo.console.token", "old-grant");
    await first.initializeSession();
    report({ token: second.getToken(), old: sessionStorage.getItem("orcheo.console.token") });
    """)
    assert result == {"token": "", "old": None}


def test_first_legacy_grant_migrates(tmp_path):
    result = run_page(tmp_path, SETUP + """
    localStorage.removeItem("orcheo.console.session");
    localStorage.removeItem("orcheo.console.sessionMigrated");
    sessionStorage.setItem("orcheo.console.token", "legacy-grant");
    await first.initializeSession();
    report({ token: second.getToken(), old: sessionStorage.getItem("orcheo.console.token") });
    """)
    assert result == {"token": "legacy-grant", "old": None}


def test_existing_shared_signin_wins_over_legacy_tab(tmp_path):
    result = run_page(tmp_path, SETUP + """
    localStorage.removeItem("orcheo.console.sessionMigrated");
    sessionStorage.setItem("orcheo.console.token", "old-grant");
    await second.initializeSession();
    const shared = first.getToken();
    await first.signOutSession();
    sessionStorage.setItem("orcheo.console.token", "old-grant");
    await second.initializeSession();
    report({ shared, after: first.getToken(), old: sessionStorage.getItem("orcheo.console.token") });
    """)
    assert result == {"shared": "a", "after": "", "old": None}


def test_legacy_migration_waiting_for_signout_cannot_restore_credentials(tmp_path):
    result = run_page(tmp_path, SETUP + """
    sessionStorage.setItem("orcheo.console.token", "old-grant");
    const signout = first.signOutSession();
    const migration = second.initializeSession();
    await Promise.all([signout, migration]);
    report({ token: second.getToken(), old: sessionStorage.getItem("orcheo.console.token"), revoked });
    """)
    assert result == {"token": "", "old": None, "revoked": True}


def test_short_tokens_do_not_rotate_on_every_request(tmp_path):
    result = run_page(tmp_path, SETUP + """
    first.setSession(tokens("a", "r", 30), "session");
    await first.request("GET", "/workspace");
    now += 10_000;
    await second.request("GET", "/workspace");
    report({ rotations, calls: calls.length });
    """)
    assert result == {"rotations": 0, "calls": 2}


def test_late_refresh_cannot_replace_a_new_signin(tmp_path):
    result = run_page(tmp_path, SETUP + """
    now += 900_000;
    let resume, started;
    const ready = new Promise(resolve => started = resolve);
    const original = globalThis.fetch;
    globalThis.fetch = async (url, options) => {
      if (url.pathname.endsWith("/auth/refresh")) {
        started();
        await new Promise(resolve => resume = resolve);
      }
      return original(url, options);
    };
    const pending = first.request("GET", "/workspace").catch(e => e.code);
    await ready;
    second.setSession(tokens("new-access", "new-refresh"), "new-session");
    resume();
    const code = await pending;
    report({ code, token: second.getToken(), id: second.sessionIdentity() });
    """)
    assert result == {"code": "ABORTED", "token": "new-access", "id": "new-session"}


def test_denied_write_never_retries_as_a_different_identity(tmp_path):
    result = run_page(tmp_path, SETUP + """
    let resume, started;
    const ready = new Promise(resolve => started = resolve);
    globalThis.fetch = async (url, options) => {
      calls.push({ path: url.pathname.split("/").at(-1), auth: options.headers.Authorization });
      started();
      await new Promise(resolve => resume = resolve);
      return denied();
    };
    const pending = first.request("POST", "/runs", { body: {} }).catch(e => e.code);
    await ready;
    second.setSession(tokens("new-access", "new-refresh"), "new-session");
    resume();
    report({ code: await pending, calls, token: second.getToken() });
    """)
    assert result == {"code": "ABORTED", "calls": [{"path": "runs", "auth": "Bearer a"}],
                      "token": "new-access"}


def test_denied_grant_request_cannot_sign_out_replacement(tmp_path):
    result = run_page(tmp_path, SETUP + """
    first.setToken("old-grant");
    let resume, started;
    const ready = new Promise(resolve => started = resolve);
    globalThis.fetch = async () => {
      started();
      await new Promise(resolve => resume = resolve);
      return denied();
    };
    const pending = first.request("GET", "/workspace").catch(e => e.code);
    await ready;
    second.setToken("new-grant");
    resume();
    report({ code: await pending, token: second.getToken() });
    """)
    assert result == {"code": "ABORTED", "token": "new-grant"}


def test_denied_retry_cannot_sign_out_replacement(tmp_path):
    result = run_page(tmp_path, SETUP + """
    let resume, started, attempts = 0;
    const ready = new Promise(resolve => started = resolve);
    const original = globalThis.fetch;
    globalThis.fetch = async (url, options) => {
      if (url.pathname.endsWith("/workspace")) {
        if (++attempts === 1) return denied();
        started();
        await new Promise(resolve => resume = resolve);
        return denied();
      }
      return original(url, options);
    };
    const pending = first.request("GET", "/workspace").catch(e => e.code);
    await ready;
    second.setSession(tokens("new-access", "new-refresh"), "new-session");
    resume();
    report({ code: await pending, token: second.getToken(), attempts, rotations });
    """)
    assert result == {"code": "ABORTED", "token": "new-access", "attempts": 2, "rotations": 1}


def test_signout_bound_to_old_identity_keeps_replacement(tmp_path):
    result = run_page(tmp_path, SETUP + """
    const identity = first.sessionIdentity();
    second.setSession(tokens("new-access", "new-refresh"), "new-session");
    await first.signOutSession(identity);
    report({ token: second.getToken(), calls: calls.length });
    """)
    assert result == {"token": "new-access", "calls": 0}


def test_queued_proactive_renewal_never_uses_a_different_identity(tmp_path):
    result = run_page(tmp_path, SETUP + """
    let release, started;
    const ready = new Promise(resolve => started = resolve);
    const lock = navigator.locks.request("orcheo.console.session", () => {
      started();
      return new Promise(resolve => release = resolve);
    });
    await ready;
    now += 900_000;
    const pending = first.request("POST", "/runs", { body: {} }).catch(e => e.code);
    second.setSession(tokens("new-access", "new-refresh"), "new-session");
    release();
    await lock;
    report({ code: await pending, calls: calls.length, token: second.getToken() });
    """)
    assert result == {"code": "ABORTED", "calls": 0, "token": "new-access"}


def test_remembered_inputs_are_bound_to_the_signin(tmp_path):
    result = run_page(tmp_path, SETUP + """
    const identity = first.sessionIdentity();
    first.rememberInputs("run", { secret: "private" }, identity);
    const before = first.recallInputs("run");
    second.setSession(tokens("new-access", "new-refresh"), "new-session");
    const after = first.recallInputs("run");
    first.rememberInputs("late", { secret: "private" }, identity);
    const late = first.recallInputs("late");
    first.clearRememberedInputs();
    report({ before, after, late, stored: sessionStorage.getItem("orcheo.console.runInputs") });
    """)
    assert result == {"before": {"secret": '"private"'}, "after": None, "late": None, "stored": None}


def test_grant_identity_never_copies_token_to_remembered_inputs(tmp_path):
    result = run_page(tmp_path, SETUP + """
    first.setToken("sensitive-grant");
    const identity = first.sessionIdentity();
    first.rememberInputs("run", { value: "private" }, identity);
    const stored = sessionStorage.getItem("orcheo.console.runInputs");
    const before = second.recallInputs("run");
    await second.signOutSession();
    // A suspended tab can restore its own storage after another tab signs out.
    sessionStorage.setItem("orcheo.console.runInputs", stored);
    const after = first.recallInputs("run");
    first.rememberInputs("late", { value: "private" }, identity);
    second.setToken("sensitive-grant");
    report({ opaque: !identity.includes("sensitive-grant") && !stored.includes("sensitive-grant"),
      before, after, late: first.recallInputs("late"), same: identity === first.sessionIdentity(),
      old: first.recallInputs("run"), token: first.getToken() });
    """)
    assert result == {"opaque": True, "before": {"value": '"private"'}, "after": None,
                      "late": None, "same": False, "old": None, "token": "sensitive-grant"}


def test_shared_grant_upgrade_discards_legacy_input_records(tmp_path):
    result = run_page(tmp_path, SETUP + """
    first.clearToken();
    localStorage.setItem("orcheo.console.sessionMigrated", "1");
    localStorage.setItem("orcheo.console.token", "legacy-grant");
    sessionStorage.setItem("orcheo.console.runInputTexts", JSON.stringify([
      { run: "old", identity: "legacy-grant", inputs: { value: "private" } },
    ]));
    await first.initializeSession();
    const identity = second.sessionIdentity();
    await second.signOutSession();
    // A suspended tab may still have old input records and credentials.
    sessionStorage.setItem("orcheo.console.token", "legacy-grant");
    await first.initializeSession();
    report({ opaque: Boolean(identity) && !identity.includes("legacy-grant"),
      token: first.getToken(), old: sessionStorage.getItem("orcheo.console.runInputTexts"),
      legacy: localStorage.getItem("orcheo.console.token"), recalled: first.recallInputs("old") });
    """)
    assert result == {"opaque": True, "token": "", "old": None, "legacy": None, "recalled": None}


def test_missing_web_locks_does_not_send_or_discard_refresh(tmp_path):
    result = run_page(tmp_path, SETUP + """
    Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true });
    now += 900_000;
    let code;
    try { await first.request("GET", "/workspace"); } catch (e) { code = e.code; }
    report({ code, token: second.getToken(), calls: calls.length });
    """)
    assert result == {"code": "SERVICE_UNAVAILABLE", "token": "a", "calls": 0}
