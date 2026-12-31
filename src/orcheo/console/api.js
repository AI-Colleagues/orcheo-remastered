// Client for the Orcheo private API.
//
// The console authenticates every request with a bearer token: a grant's
// access token, exactly like the CLI, or a short-lived session
// token from signing in with an emailed code. Session tokens are renewed with
// their refresh token shortly before they expire. Both are kept in this tab's
// session storage only and are sent only to the API that served the console.

const TOKEN_KEY = "orcheo.console.token";
const SESSION_KEY = "orcheo.console.session";
// Inputs of runs submitted from this tab, so "Run again" can offer them.
const INPUTS_KEY = "orcheo.console.runInputTexts";
const REMEMBERED_RUNS = 20;
// Renew a session token this long before it expires.
const RENEW_MARGIN = 60_000;
// The console lives at <api>/ui/, so the API root is its parent directory.
const API_ROOT = new URL("../", import.meta.url);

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
    return window.sessionStorage;
  } catch {
    return null;
  }
}

function readSession() {
  try {
    const value = JSON.parse(storage()?.getItem(SESSION_KEY) || "null");
    return value && typeof value.access === "string" && typeof value.refresh === "string" ? value : null;
  } catch {
    return null;
  }
}

export function getToken() {
  return readSession()?.access || storage()?.getItem(TOKEN_KEY) || "";
}

// Sign in with a grant's access token.
export function setToken(token) {
  storage()?.removeItem(SESSION_KEY);
  storage()?.setItem(TOKEN_KEY, token);
}

// Sign in with the tokens from an emailed code. A renewal keeps the session's
// id, which names the lock this tab holds for it.
export function setSession(tokens, id = randomHex(16)) {
  storage()?.removeItem(TOKEN_KEY);
  const lifetime = tokens.expiresIn * 1000;
  const expiresAt = Date.now() + lifetime;
  storage()?.setItem(
    SESSION_KEY,
    JSON.stringify({
      id,
      access: tokens.accessToken,
      refresh: tokens.refreshToken,
      expiresAt,
      // Near the absolute deadline a new token can already be inside the
      // margin. Use it until refused instead of rotating on every request.
      renewAt: lifetime > RENEW_MARGIN ? expiresAt - RENEW_MARGIN : null,
    }),
  );
  claimSession();
}

function randomHex(length) {
  return Array.from(crypto.getRandomValues(new Uint8Array(length)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

// A duplicated tab gets a copy of the session storage, and so a refresh token
// that works once: the second tab to renew would end the session for both. So
// a tab holds a lock named after its session while it's open, and a tab that
// finds the lock taken holds only a copy.
const CLAIM_WAIT = 1000;
let claim = null;

// Returns false after dropping a copied session. Browsers without Web Locks
// can't tell, and keep it.
export async function claimSession() {
  const id = readSession()?.id;
  const locks = globalThis.navigator?.locks;
  if (!id || !locks) return true;
  if (claim?.id !== id) {
    releaseSession();
    let release;
    const released = new Promise((resolve) => (release = resolve));
    // A reloading tab may ask before its old page has let go, so wait a
    // moment before taking the lock to be another tab's.
    const granted = new Promise((resolve) => {
      const waiting = new AbortController();
      const timer = setTimeout(() => waiting.abort(), CLAIM_WAIT);
      locks
        .request(`${SESSION_KEY}.${id}`, { signal: waiting.signal }, () => {
          clearTimeout(timer);
          resolve(true);
          return released;
        })
        .catch((error) => {
          clearTimeout(timer);
          resolve(error.name !== "AbortError");
        });
    });
    claim = { id, granted, release };
  }
  const mine = claim;
  if (await mine.granted) return true;
  if (claim === mine) claim = null;
  // Nothing is sent: the session belongs to the other tab.
  if (readSession()?.id === id) clearToken();
  return false;
}

export function releaseSession() {
  claim?.release();
  claim = null;
}

export function isSession() {
  return readSession() !== null;
}

export function clearToken() {
  try {
    storage()?.removeItem(TOKEN_KEY);
    storage()?.removeItem(SESSION_KEY);
    storage()?.removeItem(INPUTS_KEY);
  } catch {
    // Storage may be unavailable; nothing to clear.
  }
}

function rememberedInputs() {
  try {
    const value = JSON.parse(storage()?.getItem(INPUTS_KEY) || "[]");
    return Array.isArray(value) ? value : [];
  } catch {
    return [];
  }
}

// The API never returns a run's inputs, so the console keeps the inputs of
// runs submitted from this tab, alongside its token, until sign-out.
// Each input is kept as the JSON text it was sent as.
export function rememberInputs(runId, inputs) {
  try {
    const entries = rememberedInputs().filter((entry) => entry.run !== runId);
    const texts = Object.fromEntries(Object.entries(inputs).map(([name, value]) => [name, encode(value)]));
    entries.unshift({ run: runId, inputs: texts });
    storage()?.setItem(INPUTS_KEY, JSON.stringify(entries.slice(0, REMEMBERED_RUNS)));
  } catch {
    // Storage may be full or unavailable; the inputs just aren't offered later.
  }
}

export function recallInputs(runId) {
  return rememberedInputs().find((entry) => entry.run === runId)?.inputs ?? null;
}

let renewing = null;

// Exchange the refresh token for new tokens. Concurrent callers share one
// exchange, since each refresh token works once.
function renewSession(stale) {
  if (!renewing) {
    renewing = (async () => {
      const current = readSession();
      if (!current) throw new ApiError("ACCESS_DENIED");
      if (current.access !== stale) return current.access;
      try {
        const tokens = await send("POST", "/auth/refresh", { body: { refreshToken: current.refresh }, token: null });
        setSession(tokens, current.id);
        return tokens.accessToken;
      } catch (error) {
        if (error.code === "ACCESS_DENIED") clearToken();
        throw error;
      }
    })().finally(() => {
      renewing = null;
    });
  }
  return renewing;
}

export async function request(method, path, options = {}) {
  if (options.token !== undefined) return send(method, path, options);
  let session = readSession();
  // Older stored sessions have no renewAt. Wait for a refusal rather than
  // guessing their original lifetime from the time remaining.
  if (session && Number.isFinite(session.renewAt) && Date.now() >= session.renewAt) {
    await renewSession(session.access);
    session = readSession();
  }
  const token = getToken();
  try {
    return await send(method, path, { ...options, token });
  } catch (error) {
    // The session may have expired in the meantime: renew once and retry.
    if (error.code !== "ACCESS_DENIED" || !session) throw error;
    const renewed = await renewSession(token);
    return send(method, path, { ...options, token: renewed });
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
  epoch: (options) => request("GET", "/workspace/epoch", options),
  pause: (options) => request("POST", "/workspace/pause", { ...options, body: {} }),
  resume: (options) => request("POST", "/workspace/resume", { ...options, body: {} }),
  runtimeCheck: (options) =>
    request("POST", "/runtime/check", { timeout: 15 * 60_000, ...options, body: {} }),
  packages: (options) => request("GET", "/packages", options),
  connections: (options) => request("GET", "/connections", options),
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
  workflows: (includeDeleted, options) => request("GET", `/workflows${includeDeleted ? "?include_deleted=1" : ""}`, options),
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
  deleteTrigger: (id, options) => request("DELETE", `/triggers/${segment(id)}`, options),
  rotateSecret: (id, options) => request("POST", `/triggers/${segment(id)}/secret`, { ...options, body: {} }),
  mapDelivery: (id, delivery, options) => request("POST", `/triggers/${segment(id)}/map`, { ...options, body: { delivery } }),
  firings: (id, params, options) => request("GET", `/triggers/${segment(id)}/firings${query(params)}`, options),
  grants: (options) => request("GET", "/grants", options),
  changeGrant: (body, options) => request("POST", "/grants", { ...options, body }),
  audit: (params, options) => request("GET", `/audit${query(params)}`, options),
};

// The public URL a webhook sender posts to.
export function hookUrl(id) {
  return new URL(`hooks/${segment(id)}`, API_ROOT).href;
}

// A request key is bound to the current restore epoch. Retrying a submission
// with the same key and payload returns the original run.
export async function newRequestKey(options) {
  const { epoch } = await api.epoch(options);
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  const random = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${epoch}:${random}`;
}
