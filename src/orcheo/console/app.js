// Orcheo console: hash router, session and application shell.

import { api, clearRememberedInputs, getToken, initializeSession, sessionIdentity, setToken, signOutSession } from "./api.js";
import { brandMark, button, callout, errorCallout, h, icon, loading, pageHeader, poll, replace, statusPill } from "./ui.js";
import * as catalog from "./page-catalog.js";
import * as connections from "./page-connections.js";
import * as consent from "./page-consent.js";
import * as launch from "./page-launch.js";
import * as overview from "./page-overview.js";
import * as publish from "./page-publish.js";
import * as recipe from "./page-recipe.js";
import * as recipes from "./page-recipes.js";
import * as run from "./page-run.js";
import * as runs from "./page-runs.js";
import * as signin from "./page-signin.js";
import * as triggers from "./page-triggers.js";
import * as workspace from "./page-workspace.js";

const NAV = [
  { id: "overview", label: "Overview", href: "#/", icon: "overview" },
  { id: "recipes", label: "Workflows", href: "#/workflows", icon: "recipes" },
  { id: "runs", label: "Runs", href: "#/runs", icon: "runs" },
  { id: "triggers", label: "Triggers", href: "#/triggers", icon: "clock" },
  { id: "catalog", label: "Catalog", href: "#/catalog", icon: "catalog" },
  { id: "connections", label: "Connections", href: "#/connections", icon: "connections" },
  { id: "workspace", label: "Workspace", href: "#/workspace", icon: "workspace" },
];

const ROUTES = [
  ["/signin", signin, null, true],
  ["/oauth/consent", consent, null, false, true],
  ["/", overview, "overview"],
  ["/workflows", recipes, "recipes"],
  ["/recipes", recipes, "recipes"],
  ["/publish", publish, "recipes"],
  ["/workflows/:recipe/publish", publish, "recipes"],
  ["/recipes/:recipe/publish", publish, "recipes"],
  ["/workflows/:recipe", recipe, "recipes"],
  ["/recipes/:recipe", recipe, "recipes"],
  ["/workflows/:recipe/revisions/:revision", recipe, "recipes"],
  ["/recipes/:recipe/revisions/:revision", recipe, "recipes"],
  ["/workflows/:recipe/revisions/:revision/run", launch, "recipes"],
  ["/recipes/:recipe/revisions/:revision/run", launch, "recipes"],
  ["/runs", runs, "runs"],
  ["/runs/:id", run, "runs"],
  ["/triggers", triggers, "triggers"],
  ["/catalog", catalog, "catalog"],
  ["/catalog/:tool", catalog, "catalog"],
  ["/connections", connections, "connections"],
  ["/connections/callback", connections, "connections"],
  ["/workspace", workspace, "workspace"],
].map(([pattern, page, nav, isPublic = false, bare = false]) => {
  const keys = [];
  const source = pattern
    .split("/")
    .map((part) => {
      if (!part.startsWith(":")) return part;
      keys.push(part.slice(1));
      return "([^/]+)";
    })
    .join("/");
  return { page, nav, isPublic, bare, keys, regex: new RegExp(`^${source}$`) };
});

const appRoot = document.getElementById("app");
const state = { status: null, page: null, shell: null, stopStatusPoll: null, rendering: 0 };

function parseHash() {
  const raw = decodeHashPath(location.hash);
  const index = raw.indexOf("?");
  return index < 0 ? { path: raw, query: new URLSearchParams() } : { path: raw.slice(0, index), query: new URLSearchParams(raw.slice(index + 1)) };
}

// The current page as a `next` link for signing in again.
function currentRoute() {
  const { path, query } = parseHash();
  const search = query.toString();
  return search ? `${path}?${search}` : path;
}

function decodeHashPath(hash) {
  const value = hash.replace(/^#/, "");
  return value.startsWith("/") ? value : "/";
}

function matchRoute(path) {
  for (const route of ROUTES) {
    const found = route.regex.exec(path);
    if (!found) continue;
    try {
      return { route, params: Object.fromEntries(route.keys.map((key, index) => [key, decodeURIComponent(found[index + 1])])) };
    } catch {
      return null;
    }
  }
  return null;
}

function teardownPage() {
  if (!state.page) return;
  state.page.controller.abort();
  for (const cleanup of state.page.cleanups) {
    try {
      cleanup();
    } catch {
      // A failing cleanup must not block navigation.
    }
  }
  state.page = null;
}

function context(params, query) {
  const controller = new AbortController();
  const cleanups = [];
  state.page = { controller, cleanups };
  return {
    params,
    query,
    signal: controller.signal,
    get status() {
      return state.status;
    },
    can: (permission) => Boolean(state.status?.permissions?.includes(permission)),
    alive: () => !controller.signal.aborted,
    onCleanup: (cleanup) => cleanups.push(cleanup),
    poll: (callback, interval) => cleanups.push(poll(callback, interval)),
    setTitle: (title) => {
      document.title = title ? `${title} · Orcheo` : "Orcheo console";
    },
    // Update the URL's query without remounting the page.
    setQuery: (values) => {
      const { path, query: current } = parseHash();
      for (const [key, value] of Object.entries(values)) {
        if (value === null || value === undefined || value === "") current.delete(key);
        else current.set(key, value);
      }
      const search = current.toString();
      history.replaceState(null, "", `#${path}${search ? `?${search}` : ""}`);
    },
    refreshStatus,
    // A token signs in with that grant token; null keeps the session that
    // an emailed code started.
    signIn: (token, status) => {
      if (token) setToken(token);
      if (activeIdentity !== sessionIdentity()) clearRememberedInputs();
      activeIdentity = sessionIdentity();
      state.status = status;
      const next = query.get("next");
      location.hash = next && next.startsWith("/") && !next.startsWith("/signin") ? `#${next}` : "#/";
    },
  };
}

async function render() {
  const ticket = ++state.rendering;
  teardownPage();
  const { path, query } = parseHash();
  const matched = matchRoute(path);
  if (matched?.route.isPublic) {
    destroyShell();
    const page = h("div", { class: "page" });
    replace(appRoot, page);
    matched.route.page.mount(page, context(matched.params, query));
    return;
  }
  if (!getToken()) {
    redirectToSignIn(currentRoute());
    return;
  }
  if (!state.status) {
    replace(appRoot, h("div", { class: "boot" }, loading("Connecting to the workspace…")));
    const ready = await loadStatus();
    if (!ready || ticket !== state.rendering) return;
  }
  if (matched?.route.bare) {
    // A focused page without the console's navigation.
    destroyShell();
    const page = h("div", { class: "page" });
    replace(appRoot, page);
    matched.route.page.mount(page, context(matched.params, query));
    return;
  }
  const shell = ensureShell();
  for (const item of shell.nav) {
    const current = item.id === matched?.route.nav;
    item.link.classList.toggle("active", current);
    if (current) item.link.setAttribute("aria-current", "page");
    else item.link.removeAttribute("aria-current");
  }
  const page = h("div", { class: "page" });
  replace(shell.main, page);
  const ctx = context(matched?.params ?? {}, query);
  if (matched) matched.route.page.mount(page, ctx);
  else notFound(page, ctx);
  window.scrollTo(0, 0);
  shell.main.focus({ preventScroll: true });
}

function redirectToSignIn(path, message) {
  const next = path && path !== "/" && !path.startsWith("/signin") ? `?next=${encodeURIComponent(path)}` : "";
  if (message) sessionStorage.setItem("orcheo.console.notice", message);
  location.hash = `#/signin${next}`;
}

async function loadStatus() {
  const identity = sessionIdentity();
  try {
    const status = await api.workspace();
    if (sessionIdentity() !== identity) return false;
    state.status = status;
    return true;
  } catch (error) {
    if (!isCurrentStatusError(identity, error)) return false;
    handleSessionError(error, identity);
    return false;
  }
}

function isCurrentStatusError(identity, error) {
  const current = sessionIdentity();
  // A refused refresh clears its own session before reporting ACCESS_DENIED.
  return current === identity || (current === null && error.code === "ACCESS_DENIED");
}

function handleSessionError(error, identity) {
  if (error.code === "ACCESS_DENIED") {
    // Signing in again returns to this page. A second refused request finds
    // the sign-in page already there, holding the link.
    const { path, query } = parseHash();
    signOut("Your token is no longer accepted. Sign in again.", path === "/signin" ? query.get("next") : currentRoute(), identity);
    return;
  }
  destroyShell();
  replace(
    appRoot,
    h(
      "div",
      { class: "boot" },
      h(
        "div",
        { class: "boot-card" },
        h("div", { class: "brand brand-large" }, brandMark(28), h("span", null, "Orcheo")),
        errorCallout(error, { retry: () => render() }),
        h("p", null, button("Sign out", { iconName: "logout", onClick: () => signOut() })),
      ),
    ),
  );
}

async function refreshStatus() {
  const identity = sessionIdentity();
  try {
    const status = await api.workspace();
    if (sessionIdentity() !== identity) return state.status;
    state.status = status;
    updateShellStatus();
  } catch (error) {
    if (!isCurrentStatusError(identity, error)) return state.status;
    if (error.code === "ACCESS_DENIED" || error.code === "HISTORY_UNVERIFIED") {
      teardownPage();
      handleSessionError(error, identity);
    }
  }
  return state.status;
}

function signedOut(message, next = null) {
  clearRememberedInputs();
  state.status = null;
  teardownPage();
  destroyShell();
  redirectToSignIn(next, message);
}

async function signOut(message, next = null, identity = sessionIdentity()) {
  try {
    await signOutSession(identity);
  } catch {
    message = "Signed out in this browser. Server sign-out could not be confirmed.";
  }
  if (sessionIdentity() !== null && sessionIdentity() !== identity) return;
  activeIdentity = sessionIdentity();
  signedOut(message, next);
}

function ensureShell() {
  if (state.shell) {
    updateShellStatus();
    return state.shell;
  }
  const nav = NAV.map((item) => ({
    ...item,
    link: h("a", { href: item.href, class: "nav-link" }, icon(item.icon, { size: 18 }), h("span", null, item.label)),
  }));
  const main = h("main", { id: "main", class: "main", tabindex: "-1" });
  const workspaceName = h("strong", { class: "mono" });
  const statusSlot = h("span", { class: "topbar-status" });
  const actor = h("span", { class: "actor" });
  const banner = h("div", { class: "banner-slot" });
  const root = h(
    "div",
    { class: "shell" },
    h("a", { class: "skip-link", href: "#main", on: { click: skipToContent } }, "Skip to content"),
    h(
      "aside",
      { class: "sidebar" },
      h("a", { class: "brand", href: "#/" }, brandMark(22), h("span", null, "Orcheo"), h("span", { class: "brand-tag" }, "console")),
      h("nav", { class: "nav", "aria-label": "Primary" }, h("ul", null, nav.map((item) => h("li", null, item.link)))),
      h("p", { class: "sidebar-footer" }, "Private workspace"),
    ),
    h(
      "div",
      { class: "main-column" },
      h(
        "header",
        { class: "topbar" },
        h("div", { class: "topbar-left" }, h("span", { class: "muted" }, "Workspace"), workspaceName, statusSlot),
        h("div", { class: "topbar-right" }, actor, button("Sign out", { kind: "ghost", size: "sm", iconName: "logout", onClick: () => signOut() })),
      ),
      banner,
      main,
    ),
  );
  replace(appRoot, root);
  state.shell = { root, main, nav, workspaceName, statusSlot, actor, banner };
  state.stopStatusPoll = poll(refreshStatus, 30_000);
  updateShellStatus();
  return state.shell;
}

function skipToContent(event) {
  event.preventDefault();
  state.shell?.main.focus();
}

function destroyShell() {
  state.stopStatusPoll?.();
  state.stopStatusPoll = null;
  state.shell = null;
}

function updateShellStatus() {
  const shell = state.shell;
  const status = state.status;
  if (!shell || !status) return;
  shell.workspaceName.textContent = status.workspace;
  replace(
    shell.statusSlot,
    !status.verified ? statusPill("failed", "History unverified") : status.paused ? statusPill("warning", "Execution paused") : statusPill("succeeded", "Execution active"),
  );
  replace(shell.actor, icon("key", { size: 14 }), h("span", { class: "mono" }, status.actor), h("span", { class: "muted" }, ` · ${status.permissions.join(", ")}`));
  const admin = status.permissions.includes("administer");
  if (!status.verified) {
    replace(
      shell.banner,
      callout(
        "danger",
        "Workspace history is unverified",
        h("p", null, "The database may have been restored from a backup. Execution is blocked and inspection is limited to administrators until the history is recovered or its loss is acknowledged on the host."),
        h("p", null, h("a", { href: "#/workspace" }, "Review recovery steps")),
      ),
    );
  } else if (status.paused) {
    replace(
      shell.banner,
      callout(
        "warning",
        "Execution is paused",
        h("p", null, "Queued runs wait and new runs can't be submitted until an administrator resumes execution.", admin ? [" ", h("a", { href: "#/workspace" }, "Manage execution")] : null),
      ),
    );
  } else {
    replace(shell.banner);
  }
}

function notFound(root, ctx) {
  ctx.setTitle("Not found");
  replace(root, pageHeader({ title: "Page not found" }), h("p", null, "This page doesn't exist. ", h("a", { href: "#/" }, "Go to the overview"), "."));
}

await initializeSession();
let activeIdentity = sessionIdentity();
window.addEventListener("hashchange", () => render());
window.addEventListener("storage", (event) => {
  if (event.key !== null && !["orcheo.console.session", "orcheo.console.grant", "orcheo.console.token"].includes(event.key)) return;
  const identity = sessionIdentity();
  if (identity === activeIdentity) return;
  clearRememberedInputs();
  activeIdentity = identity;
  if (!identity) signedOut("You signed out in another tab.", currentRoute());
  else {
    state.status = null;
    teardownPage();
    destroyShell();
    render();
  }
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && state.shell) refreshStatus();
});
window.addEventListener("pageshow", (event) => {
  if (event.persisted && sessionIdentity() !== activeIdentity) {
    clearRememberedInputs();
    activeIdentity = sessionIdentity();
    state.status = null;
    teardownPage();
    destroyShell();
    render();
  }
});
render();
