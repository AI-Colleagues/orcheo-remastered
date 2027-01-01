// Client for the Orcheo private API.
//
// Credentials belong to this browser origin and are sent only to the API
// that served the console. Web Locks serialize single-use refresh tokens
// across tabs. Run inputs remain in the tab's session storage.

const TOKEN_KEY = "orcheo.console.token";
const GRANT_KEY = "orcheo.console.grant";
const SESSION_KEY = "orcheo.console.session";
const MIGRATED_KEY = "orcheo.console.sessionMigrated";
const LEGACY_INPUTS_KEY = "orcheo.console.runInputTexts";
const INPUTS_KEY = "orcheo.console.runInputs";
const REMEMBERED_RUNS = 20;
const RENEW_MARGIN = 60_000;
const API_ROOT = new URL("../", import.meta.url);
const workspaceId = /^\/w\/([A-Za-z0-9_-]+)(?:\/|$)/.exec(API_ROOT.pathname)?.[1];
const storagePrefix = workspaceId ? `orcheo.workspace.${workspaceId}.` : "";

function scopedStorage(store) {
  if (!store) return null;
  return {
    getItem: (key) => store.getItem(storagePrefix + key),
    setItem: (key, value) => store.setItem(storagePrefix + key, value),
    removeItem: (key) => store.removeItem(storagePrefix + key),
  };
}

export function isSessionStorageKey(key) {
  return key === null || [SESSION_KEY, GRANT_KEY, TOKEN_KEY].some((name) => key === storagePrefix + name);
}

export function openWorkspace(id) {
  if (!/^[A-Za-z0-9_-]{1,64}$/.test(id)) return;
  // Grant tokens can be used in every workspace where they have a grant.
  // Email sessions stay scoped to the workspace that issued them.
  const grant = readGrant();
  if (grant) {
    try {
      const prefix = `orcheo.workspace.${id}.`;
      window.localStorage.setItem(prefix + GRANT_KEY, JSON.stringify(grant));
      window.localStorage.setItem(prefix + MIGRATED_KEY, "2");
      window.localStorage.removeItem(prefix + SESSION_KEY);
      window.localStorage.removeItem(prefix + TOKEN_KEY);
    } catch { /* The destination can ask for sign-in. */ }
  }
  window.location.assign(`/w/${encodeURIComponent(id)}/ui/`);
}

export class ApiError extends Error {
  constructor(code, { status = 0, details = {}, exitCode = null } = {}) {
    super(code);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.details = details;
    this.exitCode = exitCode;
  }
}

// JSON as someone typed it or the service wrote it, which a request body carries
// unchanged: JavaScript would write 1.0 back as 1, and to the service that is a
// different value.
export class Exact {
  constructor(text) {
    this.text = text.trim();
  }
  // For everything but a request body.
  toJSON() {
    return JSON.parse(this.text);
  }
}

export function encode(body) {
  const kept = [];
  // Stands in for each exact text while the rest is written.
  const mark = randomHex(16);
  const text = JSON.stringify(body, function (key, value) {
    return this[key] instanceof Exact ? `${mark}:${kept.push(this[key].text) - 1}` : value;
  });
  return text.replace(new RegExp(`"${mark}:(\\d+)"`, "g"), (_, index) => kept[index]);
}

function storage() {
  try {
    return scopedStorage(window.localStorage);
  } catch {
    return null;
  }
}

function tabStorage() {
  try {
    return scopedStorage(window.sessionStorage);
  } catch {
    return null;
  }
}

function parseSession(text) {
  try {
    const value = JSON.parse(text || "null");
    return value && typeof value.id === "string" && typeof value.access === "string" &&
      typeof value.refresh === "string" ? value : null;
  } catch {
    return null;
  }
}

function readSession() {
  return parseSession(storage()?.getItem(SESSION_KEY));
}

function readGrant() {
  try {
    const grant = JSON.parse(storage()?.getItem(GRANT_KEY) || "null");
    return grant && typeof grant.id === "string" && typeof grant.token === "string" ? grant : null;
  } catch {
    return null;
  }
}

function grantIdentity(grant) {
  return grant ? `grant:${grant.id}` : null;
}

function writeGrant(token) {
  write(GRANT_KEY, JSON.stringify({ id: randomHex(16), token }));
}

function write(key, value) {
  try {
    if (!storage()) throw new Error();
    storage().setItem(key, value);
  } catch {
    throw new ApiError("SERVICE_UNAVAILABLE");
  }
}

export function getToken() {
  return readSession()?.access || readGrant()?.token || "";
}

export function isSession() {
  return readSession() !== null;
}

export function sessionIdentity() {
  return readSession()?.id || grantIdentity(readGrant());
}

export function setToken(token) {
  write(MIGRATED_KEY, "2");
  writeGrant(token);
  storage().removeItem(SESSION_KEY);
  storage().removeItem(TOKEN_KEY);
}

function sessionValue(tokens, id) {
  const lifetime = tokens.expiresIn * 1000;
  const expiresAt = Date.now() + lifetime;
  return { id, access: tokens.accessToken, refresh: tokens.refreshToken, expiresAt,
    renewAt: lifetime > RENEW_MARGIN ? expiresAt - RENEW_MARGIN : null };
}

export function setSession(tokens, id = randomHex(16)) {
  write(MIGRATED_KEY, "2");
  write(SESSION_KEY, JSON.stringify(sessionValue(tokens, id)));
  storage().removeItem(GRANT_KEY);
  storage().removeItem(TOKEN_KEY);
}

function randomHex(length) {
  return Array.from(crypto.getRandomValues(new Uint8Array(length)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function randomToken() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// Migrate at most once per origin. Keep the marker after sign-out so an old
// tab cannot restore credentials after the shared sign-in has been cleared.
export async function initializeSession() {
  const old = tabStorage();
  // Older versions could put a grant token in the remembered input identity.
  // Discard those entries even when the shared sign-in has already migrated.
  old?.removeItem(LEGACY_INPUTS_KEY);
  if (!old?.getItem(SESSION_KEY) && !old?.getItem(TOKEN_KEY) &&
      storage()?.getItem(MIGRATED_KEY) === "2") return;
  const migrate = () => {
    const hasOld = old && (old.getItem(SESSION_KEY) || old.getItem(TOKEN_KEY));
    const marker = storage()?.getItem(MIGRATED_KEY);
    if (marker !== "2") {
      const sharedToken = storage()?.getItem(TOKEN_KEY);
      const alreadyShared = Boolean(getToken() || sharedToken);
      const session = parseSession(old?.getItem(SESSION_KEY));
      if (!getToken() && sharedToken) writeGrant(sharedToken);
      else if (!alreadyShared && !marker && session) write(SESSION_KEY, JSON.stringify(session));
      else if (!alreadyShared && !marker && old?.getItem(TOKEN_KEY)) writeGrant(old.getItem(TOKEN_KEY));
      if (hasOld || alreadyShared || marker) write(MIGRATED_KEY, "2");
      storage()?.removeItem(TOKEN_KEY);
    }
    if (old) {
      old.removeItem(SESSION_KEY);
      old.removeItem(TOKEN_KEY);
    }
  };
  if (globalThis.navigator?.locks) await withSessionLock(migrate);
  else migrate();
}

function withSessionLock(action) {
  const locks = globalThis.navigator?.locks;
  // Never send a single-use refresh token without cross-tab coordination.
  if (!locks) return Promise.reject(new ApiError("SERVICE_UNAVAILABLE"));
  return locks.request(storagePrefix + SESSION_KEY, action);
}

export function clearToken() {
  write(MIGRATED_KEY, "2");
  storage()?.removeItem(TOKEN_KEY);
  storage()?.removeItem(GRANT_KEY);
  storage()?.removeItem(SESSION_KEY);
  clearRememberedInputs();
}

export function clearRememberedInputs() {
  tabStorage()?.removeItem(INPUTS_KEY);
  tabStorage()?.removeItem(LEGACY_INPUTS_KEY);
}

// Clear the shared credentials under the same lock as renewal. If a refresh
// response was lost, either its proposed refresh or its old refresh is current.
export async function signOutSession(identity = sessionIdentity()) {
  const finish = async () => {
    if (sessionIdentity() !== identity) return;
    const session = readSession();
    clearToken();
    if (!session) return;
    const logout = (token) => send("POST", "/auth/logout", { token, body: {} });
    if (session.pending) {
      try { await logout(session.pending.refresh); return; }
      catch (error) { if (error.code !== "ACCESS_DENIED") throw error; }
    }
    await logout(session.refresh);
  };
  if (!globalThis.navigator?.locks) return finish();
  return withSessionLock(finish);
}

function rememberedInputs() {
  try {
    const value = JSON.parse(tabStorage()?.getItem(INPUTS_KEY) || "[]");
    return Array.isArray(value) ? value : [];
  } catch {
    return [];
  }
}

// The API never returns a run's inputs, so the console keeps the inputs of
// runs submitted from this tab, bound to an opaque identity, until sign-out.
// Each input is kept as the JSON text it was sent as.
export function rememberInputs(runId, inputs, identity = sessionIdentity()) {
  try {
    if (!identity || identity !== sessionIdentity()) return;
    const entries = rememberedInputs().filter((entry) => entry.run !== runId);
    const texts = Object.fromEntries(Object.entries(inputs).map(([name, value]) => [name, encode(value)]));
    entries.unshift({ run: runId, identity, inputs: texts });
    tabStorage()?.setItem(INPUTS_KEY, JSON.stringify(entries.slice(0, REMEMBERED_RUNS)));
  } catch {
    // Storage may be full or unavailable; the inputs just aren't offered later.
  }
}

export function recallInputs(runId) {
  const identity = sessionIdentity();
  return identity ? rememberedInputs().find((entry) => entry.run === runId && entry.identity === identity)?.inputs ?? null : null;
}

// Persist the proposed pair before sending. If the response is lost, the
// next attempt can recover the same rotation without replaying a token alone.
async function renewSession(identity, stale) {
  return withSessionLock(async () => {
    let current = readSession();
    if (!current || current.id !== identity) throw new ApiError("ABORTED");
    if (current.access !== stale && !current.pending) return current.access;
    for (let attempt = 0; attempt < 2; attempt++) {
      const pending = current.pending || { access: randomToken(), refresh: randomToken() };
      if (!current.pending) {
        current = { ...current, pending };
        write(SESSION_KEY, JSON.stringify(current));
      }
      try {
        const tokens = await send("POST", "/auth/refresh", { body: {
          refreshToken: current.refresh, nextAccessToken: pending.access, nextRefreshToken: pending.refresh,
        }, token: null });
        if (tokens.accessToken !== pending.access || tokens.refreshToken !== pending.refresh)
          throw new ApiError("INVALID_RESPONSE");
        // A new sign-in may have replaced this session while fetch was pending.
        if (readSession()?.id !== current.id || readSession()?.refresh !== current.refresh)
          throw new ApiError("ABORTED");
        current = sessionValue(tokens, current.id);
        write(SESSION_KEY, JSON.stringify(current));
        if (tokens.expiresIn > 0) return current.access;
        // A recovered response can have an expired access token.
      } catch (error) {
        if (readSession()?.id !== current.id) throw new ApiError("ABORTED");
        if (error.code === "ACCESS_DENIED" && readSession()?.id === current.id &&
            readSession()?.refresh === current.refresh) clearToken();
        throw error;
      }
    }
    throw new ApiError("ACCESS_DENIED");
  });
}

export async function request(method, path, options = {}) {
  if (options.token !== undefined) return send(method, path, options);
  const session = readSession();
  const grant = readGrant();
  const identity = session?.id ?? grantIdentity(grant);
  let token = session?.access ?? grant?.token ?? "";
  if (session && (session.pending || (Number.isFinite(session.renewAt) && Date.now() >= session.renewAt) ||
      (Number.isFinite(session.expiresAt) && Date.now() >= session.expiresAt))) {
    token = await renewSession(identity, token);
  }
  if (sessionIdentity() !== identity) throw new ApiError("ABORTED");
  const sendBound = async (access) => {
    try {
      return await send(method, path, { ...options, token: access });
    } finally {
      // Errors from an earlier sign-in must not affect its replacement either.
      if (sessionIdentity() !== identity) throw new ApiError("ABORTED");
    }
  };
  try {
    return await sendBound(token);
  } catch (error) {
    if (error.code !== "ACCESS_DENIED" || !session) throw error;
    const renewed = await renewSession(identity, token);
    if (sessionIdentity() !== identity) throw new ApiError("ABORTED");
    return sendBound(renewed);
  }
}

async function send(method, path, options = {}) {
  const { body, signal, token, timeout = 30_000 } = options;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  const forwardAbort = () => controller.abort();
  signal?.addEventListener("abort", forwardAbort, { once: true });
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  try {
    let response;
    try {
      response = await fetch(new URL(path.replace(/^\//, ""), API_ROOT), {
        method,
        headers,
        body: body === undefined ? undefined : encode(body),
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
        signal: controller.signal,
      });
    } catch {
      throw abortError(signal, controller) ?? new ApiError("SERVICE_UNAVAILABLE");
    }
    let envelope;
    try {
      envelope = await response.json();
    } catch {
      throw (
        abortError(signal, controller) ??
        new ApiError("INVALID_RESPONSE", { status: response.status })
      );
    }
    if (!envelope || envelope.version !== 1 || typeof envelope.ok !== "boolean") {
      throw new ApiError("INVALID_RESPONSE", { status: response.status });
    }
    if (!envelope.ok) {
      const [first] = Array.isArray(envelope.diagnostics) ? envelope.diagnostics : [];
      const { code = "OPERATIONAL_FAILURE", ...details } = first || {};
      throw new ApiError(code, {
        status: response.status,
        details,
        exitCode: envelope.exitCode ?? null,
      });
    }
    return envelope.data;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", forwardAbort);
  }
}

function abortError(signal, controller) {
  if (signal?.aborted) return new ApiError("ABORTED");
  if (controller.signal.aborted) return new ApiError("REQUEST_TIMEOUT");
  return null;
}

const segment = encodeURIComponent;

function query(params = {}) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

export const api = {
  authOptions: (options) => send("GET", "/auth/options", options),
  startEmail: (email, options) => send("POST", "/auth/email/start", { ...options, body: { email } }),
  verifyEmail: (challenge, code, options) =>
    send("POST", "/auth/email/verify", { ...options, body: { challenge, code } }),
  logout: (options) => send("POST", "/auth/logout", { token: getToken(), ...options, body: {} }),
  agents: (options) => request("GET", "/auth/agents", options),
  disconnectAgent: (id, options) =>
    request("POST", `/auth/agents/${segment(id)}/disconnect`, { ...options, body: {} }),
  consent: (id, options) => request("GET", `/oauth/requests/${segment(id)}`, options),
  decide: (id, decision, options) =>
    request("POST", `/oauth/requests/${segment(id)}/decision`, { ...options, body: decision }),
  workspace: (options) => request("GET", "/workspace", options),
  workspaces: (options) => request("GET", "/workspaces", options),
  createWorkspace: (id, options) => request("POST", "/workspaces", { ...options, body: { id } }),
  secrets: (options) => request("GET", "/workspace/secrets", options),
  createSecret: (name, value, options) => request("POST", "/workspace/secrets", { ...options, body: { name, value } }),
  rotateWorkspaceSecret: (id, value, options) => request("PUT", `/workspace/secrets/${segment(id)}`, { ...options, body: { value } }),
  removeSecret: (id, options) => request("DELETE", `/workspace/secrets/${segment(id)}`, { ...options, body: {} }),
  epoch: (options) => request("GET", "/workspace/epoch", options),
  pause: (options) => request("POST", "/workspace/pause", { ...options, body: {} }),
  resume: (options) => request("POST", "/workspace/resume", { ...options, body: {} }),
  runtimeCheck: (options) =>
    request("POST", "/runtime/check", { timeout: 15 * 60_000, ...options, body: {} }),
  packages: (options) => request("GET", "/packages", options),
  connections: (options) => request("GET", "/connections", options),
  bindConnectionSecret: (id, body, options) => request("POST", `/connections/${segment(id)}/secret`, { ...options, body }),
  probeRemote: (url, options) => request("POST", "/connections/remote/probe", { ...options, body: { url } }),
  addStalwart: (body, options) => request("POST", "/connections/stalwart", { ...options, body }),
  confirmStalwart: (body, options) => request("POST", "/connections/stalwart/confirm", { ...options, body }),
  addRemote: (body, options) => request("POST", "/connections/remote", { ...options, body }),
  remoteTools: (id, options) => request("GET", `/connections/${segment(id)}/tools`, options),
  beginSignIn: (id, options) => request("POST", `/connections/${segment(id)}/sign-in`, { ...options, body: {} }),
  finishSignIn: (answer, options) => request("POST", "/connections/oauth/callback", { ...options, body: answer }),
  replaceToken: (id, token, options) => request("POST", `/connections/${segment(id)}/token`, { ...options, body: { token } }),
  refreshRemote: (id, options) => request("POST", `/connections/${segment(id)}/refresh`, { ...options, body: {} }),
  updateRemote: (id, change, options) => request("PATCH", `/connections/${segment(id)}`, { ...options, body: change }),
  disconnectRemote: (id, body, options) => request("POST", `/connections/${segment(id)}/disconnect`, { ...options, body }),
  removeConnection: (id, body, options) => request("POST", `/connections/${segment(id)}/remove`, { ...options, body }),
  recipes: (options) => request("GET", "/workflows", options),
  workflows: (options) => request("GET", "/workflows", options),
  workflow: (recipe, options) => request("GET", `/workflows/${segment(recipe)}`, options),
  previewWorkflowDeletion: (recipe, options) => request("POST", `/workflows/${segment(recipe)}/delete-preview`, { ...options, body: {} }),
  deleteWorkflow: (recipe, confirmation, options) => request("DELETE", `/workflows/${segment(recipe)}`, { ...options, body: { confirmation } }),
  history: (recipe, options) =>
    request("GET", `/workflows/${segment(recipe)}/revisions`, options),
  revision: (recipe, revision, options) =>
    request("GET", `/workflows/${segment(recipe)}/revisions/${segment(revision)}`, options),
  // A revision with its lock and fixtures as text too, for editing and saving:
  // this page's own JSON would write 1.0 back as 1.
  revisionText: (recipe, revision, options) =>
    request("GET", `/workflows/${segment(recipe)}/revisions/${segment(revision)}?text=1`, options),
  // Without a recipe name, the server reads it from the source. The lock
  // comes back as text too, to publish exactly what was signed.
  resolve: (body, { recipe, ...options } = {}) =>
    request("POST", recipe ? `/workflows/${segment(recipe)}/resolve` : "/workflows/resolve", { timeout: 2 * 60_000, ...options, body: { ...body, lockText: true } }),
  publish: (recipe, body, options) =>
    request("POST", `/workflows/${segment(recipe)}/revisions`, { timeout: 2 * 60_000, ...options, body }),
  preview: (recipe, revision, inputs, options) =>
    request("POST", `/workflows/${segment(recipe)}/revisions/${segment(revision)}/preview`, {
      ...options,
      body: inputs === undefined ? {} : { inputs },
    }),
  runs: (params, options) => request("GET", `/runs${query(params)}`, options),
  run: (id, options) => request("GET", `/runs/${segment(id)}`, options),
  submit: (payload, options) => request("POST", "/runs", { ...options, body: payload }),
  cancel: (id, options) => request("POST", `/runs/${segment(id)}/cancel`, { ...options, body: {} }),
  triggers: (options) => request("GET", "/triggers", options),
  // With its fixed inputs and conditions as text too, for the forms that send
  // them back.
  trigger: (id, options) => request("GET", `/triggers/${segment(id)}?text=1`, options),
  createTrigger: (payload, options) => request("POST", "/triggers", { ...options, body: payload }),
  updateTrigger: (id, patch, options) => request("PATCH", `/triggers/${segment(id)}`, { ...options, body: patch }),
  promoteTrigger: (id, body, options) => request("POST", `/triggers/${segment(id)}/promote`, { ...options, body }),
  deleteTrigger: (id, options) => request("DELETE", `/triggers/${segment(id)}`, options),
  rotateTriggerSecret: (id, options) => request("POST", `/triggers/${segment(id)}/secret`, { ...options, body: {} }),
  mapDelivery: (id, delivery, options) => request("POST", `/triggers/${segment(id)}/map`, { ...options, body: { delivery } }),
  firings: (id, params, options) => request("GET", `/triggers/${segment(id)}/firings${query(params)}`, options),
  grants: (options) => request("GET", "/grants", options),
  changeGrant: (body, options) => request("POST", "/grants", { ...options, body }),
  apiKeys: (options) => request("GET", "/api-keys", options),
  createApiKey: (body, options) => request("POST", "/api-keys", { ...options, body }),
  rotateApiKey: (id, options) => request("POST", "/api-keys/" + encodeURIComponent(id) + "/rotate", { ...options, body: {} }),
  revokeApiKey: (id, options) => request("POST", "/api-keys/" + encodeURIComponent(id) + "/revoke", { ...options, body: {} }),
  audit: (params, options) => request("GET", `/audit${query(params)}`, options),
};

// The public URL a webhook sender posts to.
export function hookUrl(id, declaration) {
  const path = declaration ? `hooks/${segment(id)}/${segment(declaration)}` : `hooks/${segment(id)}`;
  return new URL(path, API_ROOT).href;
}

// A request key is bound to the current restore epoch. Retrying a submission
// with the same key and payload returns the original run.
export async function newRequestKey(options) {
  const { epoch } = await api.epoch(options);
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  const random = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${epoch}:${random}`;
}
