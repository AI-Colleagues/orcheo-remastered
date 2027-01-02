// DOM helpers and shared components.
//
// Everything rendered from API data goes through text nodes or properties.
// The console never assigns HTML strings, and the page's content security
// policy forbids inline scripts and styles.

import { Exact } from "./api.js";
import { describe } from "./messages.js";

const SVG_NS = "http://www.w3.org/2000/svg";

export function h(tag, props = null, ...children) {
  const element = document.createElement(tag);
  if (props) setProps(element, props);
  return append(element, children);
}

function setProps(element, props) {
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") {
      element.className = Array.isArray(value) ? value.filter(Boolean).join(" ") : value;
    } else if (key === "on") {
      for (const [type, listener] of Object.entries(value)) element.addEventListener(type, listener);
    } else if (key === "dataset") {
      Object.assign(element.dataset, value);
    } else if (key === "text") {
      element.textContent = value;
    } else if (/^(aria-|data-|role$|for$|tabindex$|form$|list$)/.test(key) || !(key in element)) {
      element.setAttribute(key, value === true ? "" : String(value));
    } else {
      element[key] = value;
    }
  }
}

export function append(parent, children) {
  for (const child of [children].flat(Infinity)) {
    if (child === null || child === undefined || child === false || child === true) continue;
    parent.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return parent;
}

export function replace(element, ...children) {
  element.replaceChildren();
  return append(element, children);
}

let uniqueCounter = 0;
export function uid(prefix = "id") {
  uniqueCounter += 1;
  return `${prefix}-${uniqueCounter}`;
}

// Icons ---------------------------------------------------------------------

/* The workflow icon is from Lucide (https://lucide.dev/icons/workflow).
   ISC License

Copyright (c) 2026 Lucide Icons and Contributors

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
*/

const circle = (cx, cy, r) => `M${cx - r} ${cy}a${r} ${r} 0 1 0 ${2 * r} 0a${r} ${r} 0 1 0 ${-2 * r} 0`;

const ICONS = {
  overview: ["M4 4h6v7H4zM14 4h6v4h-6zM14 12h6v8h-6zM4 15h6v5H4z"],
  recipes: ["M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z", "M14 3v5h5M9 13h6M9 17h4"],
  workflow: [
    "M5 3h4a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z",
    "M7 11v4a4 4 0 0 0 4 4h2",
    "M15 13h4a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2h-4a2 2 0 0 1-2-2v-4a2 2 0 0 1 2-2z",
    "M17 13V9a4 4 0 0 0-4-4h-2",
  ],
  runs: [circle(12, 12, 9), "M10 8.5v7l6-3.5z"],
  catalog: ["M12 3 3 7.5l9 4.5 9-4.5z", "M3 12l9 4.5 9-4.5M3 16.5 12 21l9-4.5"],
  connections: ["M9 3v4M15 3v4M6 7h12v3a6 6 0 0 1-12 0zM12 16v5"],
  workspace: ["M4 7h9M17 7h3M4 17h3M11 17h9", circle(15, 7, 2), circle(9, 17, 2)],
  copy: ["M9 9h10a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H9a1 1 0 0 1-1-1V10a1 1 0 0 1 1-1z", "M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"],
  check: ["M5 12.5l4.5 4.5L19 7.5"],
  x: ["M6 6l12 12M18 6 6 18"],
  alert: ["M12 3.5 2.5 20h19z", "M12 10v4.5M12 17.5v.01"],
  info: [circle(12, 12, 9), "M12 11v5.5M12 7.5v.01"],
  clock: [circle(12, 12, 9), "M12 7v5l3 2"],
  refresh: ["M20 12a8 8 0 1 1-2.34-5.66L20 8.5", "M20 3.5v5h-5"],
  play: ["M8 5.5v13l10-6.5z"],
  stop: ["M7 7h10v10H7z"],
  pause: ["M9 5v14M15 5v14"],
  back: ["M19 12H5M11 6l-6 6 6 6"],
  search: [circle(11, 11, 7), "M20 20l-4-4"],
  logout: ["M9 4H5a1 1 0 0 0-1 1v14a1 1 0 0 0 1 1h4", "M15 16l4-4-4-4M19 12H9"],
  key: [circle(8, 15, 4), "M11 12l8.5-8.5M16 7l3 3"],
  shield: ["M12 3l8 3v6c0 4.5-3.4 8-8 9-4.6-1-8-4.5-8-9V6z"],
  commit: [circle(12, 12, 3), "M12 3v6M12 15v6"],
  write: ["M4 20h4L19 9l-4-4L4 16z"],
  read: ["M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z", circle(12, 12, 3)],
  chevron: ["M9 6l6 6-6 6"],
  minus: ["M6 12h12"],
};

// The Orcheo mark, beside its name.
export function brandMark(size) {
  return h("img", { class: "brand-mark", src: "favicon.svg", width: size, height: size, alt: "" });
}

export function icon(name, { size = 16, label } = {}) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("class", "icon");
  if (label) {
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", label);
  } else {
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
  }
  for (const d of ICONS[name] ?? []) {
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}

// Formatting ------------------------------------------------------------------

export function parseTime(value) {
  if (!value) return null;
  // The service stores microseconds; Date accepts milliseconds everywhere.
  const time = Date.parse(String(value).replace(/(\.\d{3})\d+/, "$1"));
  return Number.isNaN(time) ? null : new Date(time);
}

const dateTimeFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const relativeFormat = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });

export function formatDateTime(value) {
  const date = value instanceof Date ? value : parseTime(value);
  return date ? dateTimeFormat.format(date) : "—";
}

export function relativeTime(value) {
  const date = value instanceof Date ? value : parseTime(value);
  if (!date) return "—";
  const seconds = Math.round((date.getTime() - Date.now()) / 1000);
  const abs = Math.abs(seconds);
  if (abs < 10) return "just now";
  if (abs < 60) return relativeFormat.format(seconds, "second");
  if (abs < 3600) return relativeFormat.format(Math.round(seconds / 60), "minute");
  if (abs < 86_400) return relativeFormat.format(Math.round(seconds / 3600), "hour");
  if (abs < 7 * 86_400) return relativeFormat.format(Math.round(seconds / 86_400), "day");
  return dateFormat.format(date);
}

export function formatDuration(milliseconds) {
  if (milliseconds === null || milliseconds === undefined || Number.isNaN(milliseconds)) return "—";
  const ms = Math.max(0, milliseconds);
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(seconds < 10 ? 1 : 0)} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${Math.round(seconds % 60)}s`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

export function durationBetween(start, end) {
  const from = parseTime(start);
  if (!from) return null;
  const to = end ? parseTime(end) : new Date();
  return to ? to.getTime() - from.getTime() : null;
}

// The service keeps whole numbers of any size; a browser rounds those beyond
// ±2⁵³, so they're refused instead of being sent changed.
export const roundedNumber = (text) => new Error(`The console would round ${text}. An agent or the API can send it exactly.`);

// JSON.parse for what someone typed, refusing a whole number it would round.
export function parseExact(text) {
  const value = JSON.parse(text);
  // Strings go first, so digits inside them aren't read as numbers.
  for (const [number] of text.replace(/"[^"\\]*(?:\\.[^"\\]*)*"/g, '""').matchAll(/-?\d[\d.eE+-]*/g)) {
    if (/^-?\d+$/.test(number) && !Number.isSafeInteger(Number(number))) throw roundedNumber(number);
  }
  return value;
}

export function shortId(value, length = 8) {
  if (typeof value !== "string") return "—";
  // Connection IDs share their epoch prefix, so their tail distinguishes them.
  const connection = /^conn_[0-9a-f]+_([0-9a-f]+)$/.exec(value);
  if (connection) return `conn_…${connection[1].slice(-length)}`;
  const [, prefix = "", rest] = /^([a-z]+_)?(.*)$/s.exec(value);
  return rest.length > length + 1 ? `${prefix}${rest.slice(0, length)}…` : value;
}

export function plural(count, singular, pluralForm = `${singular}s`) {
  return `${count} ${count === 1 ? singular : pluralForm}`;
}

// Small components -----------------------------------------------------------

const STATE_LABELS = {
  queued: "Queued",
  running: "Running",
  succeeded: "Succeeded",
  failed: "Failed",
  cancelled: "Cancelled",
  unknown: "Unknown outcome",
  dispatching: "Dispatching",
  skipped: "Skipped",
};

export function statePill(state) {
  return h(
    "span",
    { class: ["pill", `pill-${STATE_LABELS[state] ? state : "neutral"}`] },
    h("span", { class: "pill-dot", "aria-hidden": "true" }),
    STATE_LABELS[state] ?? String(state ?? "—"),
  );
}

export function statusPill(kind, label) {
  return h("span", { class: ["pill", `pill-${kind}`] }, h("span", { class: "pill-dot", "aria-hidden": "true" }), label);
}

export function effectBadge(effect) {
  const write = effect === "write";
  return h(
    "span",
    { class: ["badge", write ? "badge-write" : "badge-read"], title: write ? "Changes external state" : "Reads only" },
    icon(write ? "write" : "read", { size: 12 }),
    write ? "write" : "read",
  );
}

export function badge(text, kind = "neutral", title) {
  return h("span", { class: ["badge", `badge-${kind}`], title }, text);
}

export function chip(text, { mono = true, title } = {}) {
  return h("span", { class: ["chip", mono && "mono"], title }, text);
}

export function link(href, ...children) {
  return h("a", { href }, ...children);
}

export function timeAgo(value) {
  const date = parseTime(value);
  if (!date) return h("span", { class: "muted" }, "—");
  return h("time", { dateTime: date.toISOString(), title: formatDateTime(date) }, relativeTime(date));
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const area = h("textarea", { class: "visually-hidden", readOnly: true, value: text });
    document.body.append(area);
    area.select();
    let copied = false;
    try {
      copied = document.execCommand("copy");
    } catch {
      copied = false;
    }
    area.remove();
    return copied;
  }
}

export function copyButton(text, label = "Copy") {
  const button = h(
    "button",
    { type: "button", class: "btn btn-ghost btn-icon", title: label, "aria-label": label },
    icon("copy", { size: 14 }),
  );
  button.addEventListener("click", async (event) => {
    event.preventDefault();
    event.stopPropagation();
    const copied = await copyText(text);
    replace(button, icon(copied ? "check" : "x", { size: 14 }));
    toast(copied ? "Copied to clipboard" : "Couldn't copy to the clipboard", copied ? "success" : "danger");
    setTimeout(() => replace(button, icon("copy", { size: 14 })), 1500);
  });
  return button;
}

// A button that saves text as a file. `load` returns the text once clicked.
export function downloadButton(name, load, label = "Download") {
  const element = button(label, { size: "sm", title: `Download ${name}` });
  element.addEventListener("click", async () => {
    element.disabled = true;
    try {
      const url = URL.createObjectURL(new Blob([await load()], { type: "text/plain" }));
      h("a", { href: url, download: name }).click();
      setTimeout(() => URL.revokeObjectURL(url), 10_000);
    } catch (error) {
      toast(`Couldn't download ${name}: ${error.message}`, "danger");
    }
    element.disabled = false;
  });
  return element;
}

// An identifier shown abbreviated, with its full value in a tooltip and a copy button.
export function idValue(value, { href, length = 8, full = false } = {}) {
  if (typeof value !== "string" || !value) return h("span", { class: "muted" }, "—");
  const text = full ? value : shortId(value, length);
  const className = ["mono", full && "id-full"];
  const label = href ? h("a", { class: className, href, title: value }, text) : h("span", { class: className, title: value }, text);
  return h("span", { class: "id-value" }, label, copyButton(value, `Copy ${value}`));
}

// Rows are [term, value] pairs; a missing row or an undefined value is skipped.
export function kv(rows) {
  const list = h("dl", { class: "kv" });
  for (const row of rows) {
    if (!row) continue;
    const [term, value] = row;
    if (value === undefined) continue;
    list.append(h("dt", null, term), h("dd", null, value ?? h("span", { class: "muted" }, "—")));
  }
  return list;
}

export function card({ title, subtitle, actions, body, footer, className, headingLevel = 2 } = {}) {
  const header =
    title || actions
      ? h(
          "div",
          { class: "card-header" },
          h("div", null, title ? h(`h${headingLevel}`, { class: "card-title" }, title) : null, subtitle ? h("p", { class: "card-subtitle" }, subtitle) : null),
          actions ? h("div", { class: "card-actions" }, actions) : null,
        )
      : null;
  return h("section", { class: ["card", className] }, header, h("div", { class: "card-body" }, body), footer ? h("div", { class: "card-footer" }, footer) : null);
}

export function callout(kind, title, ...body) {
  const icons = { info: "info", success: "check", warning: "alert", danger: "alert" };
  return h(
    "div",
    { class: ["callout", `callout-${kind}`], role: kind === "danger" ? "alert" : null },
    h("span", { class: "callout-icon" }, icon(icons[kind] ?? "info", { size: 18 })),
    h("div", { class: "callout-content" }, title ? h("p", { class: "callout-title" }, title) : null, ...body),
  );
}

export function errorCallout(error, { retry, kind = "danger" } = {}) {
  const code = error?.code ?? "OPERATIONAL_FAILURE";
  const { title, hint } = describe(code);
  const details = Object.entries(error?.details ?? {}).filter(([, value]) => value !== null && value !== undefined && typeof value !== "object");
  return callout(
    kind,
    title,
    hint ? h("p", null, hint) : null,
    h(
      "p",
      { class: "callout-meta" },
      h("code", null, code),
      ...details.map(([key, value]) => h("span", { class: "callout-detail" }, `${key}: `, h("code", null, String(value)))),
    ),
    retry ? h("p", null, h("button", { type: "button", class: "btn btn-sm", on: { click: retry } }, icon("refresh", { size: 14 }), "Try again")) : null,
  );
}

export function diagnosticLine(diagnostic) {
  if (!diagnostic) return null;
  const { code, step, path } = diagnostic;
  const { title } = describe(code);
  return h(
    "div",
    { class: "diagnostic" },
    h("span", { class: "diagnostic-title" }, title),
    h("code", null, code),
    step ? h("span", { class: "muted" }, "step ", h("code", null, step)) : null,
    path ? h("span", { class: "muted" }, "at ", h("code", null, path)) : null,
  );
}

export function spinner(label = "Loading") {
  return h("span", { class: "spinner", role: "status", "aria-label": label });
}

export function loading(text = "Loading…") {
  return h("div", { class: "loading" }, spinner(text), h("span", null, text));
}

export function emptyState({ icon: name = "info", title, body, action } = {}) {
  return h(
    "div",
    { class: "empty" },
    h("span", { class: "empty-icon" }, icon(name, { size: 22 })),
    title ? h("p", { class: "empty-title" }, title) : null,
    body ? h("p", { class: "empty-body" }, body) : null,
    action ?? null,
  );
}

export function button(label, { kind = "default", iconName, onClick, type = "button", disabled, size, title, href } = {}) {
  const classes = ["btn", kind !== "default" && `btn-${kind}`, size && `btn-${size}`];
  const content = [iconName ? icon(iconName, { size: size === "sm" ? 14 : 16 }) : null, label];
  if (href && !disabled) return h("a", { class: classes, href, title }, ...content);
  return h("button", { type, class: classes, disabled, title, on: onClick ? { click: onClick } : undefined }, ...content);
}

export function table({ columns, rows, empty, caption, rowClass }) {
  if (!rows.length && empty) return empty;
  const head = h("thead", null, h("tr", null, columns.map((column) => h("th", { scope: "col", class: column.className }, column.label))));
  const body = h(
    "tbody",
    null,
    // One wrapper per cell keeps multi-part content together when narrow
    // screens stack each row into label and value columns.
    rows.map((row) => h("tr", { class: rowClass?.(row) }, columns.map((column) => h("td", { class: column.className, "data-label": column.label }, h("div", { class: "cell" }, column.render(row)))))),
  );
  return h("div", { class: "table-wrap" }, h("table", { class: "table" }, caption ? h("caption", { class: "visually-hidden" }, caption) : null, head, body));
}

export function pageHeader({ title, eyebrow, subtitle, actions, back }) {
  return h(
    "header",
    { class: "page-header" },
    h(
      "div",
      { class: "page-heading" },
      back ? h("a", { class: "back-link", href: back.href }, icon("back", { size: 14 }), back.label) : null,
      eyebrow ? h("p", { class: "eyebrow" }, eyebrow) : null,
      h("h1", { class: "page-title", tabindex: "-1" }, title),
      subtitle ? h("div", { class: "page-subtitle" }, subtitle) : null,
    ),
    actions ? h("div", { class: "page-actions" }, actions) : null,
  );
}

// Tabs that switch a panel in place. Selection updates without rebuilding the
// buttons, so keyboard focus stays on the tab list.
export function tabs(items, active, onSelect, { label = "Sections" } = {}) {
  const list = h("div", { class: "tabs", role: "tablist", "aria-label": label });
  const buttons = items.map((item) =>
    h(
      "button",
      {
        type: "button",
        role: "tab",
        id: `tab-${item.id}`,
        class: "tab",
        dataset: { tab: item.id },
        "aria-selected": String(item.id === active),
        tabindex: item.id === active ? "0" : "-1",
        on: { click: () => select(item.id) },
      },
      item.label,
      item.count !== undefined ? h("span", { class: "tab-count" }, String(item.count)) : null,
    ),
  );
  function select(id) {
    for (const tab of buttons) {
      const selected = tab.dataset.tab === id;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    }
    onSelect(id);
  }
  list.addEventListener("keydown", (event) => {
    const index = buttons.indexOf(document.activeElement);
    if (index < 0) return;
    const delta = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
    if (!delta) return;
    event.preventDefault();
    const next = buttons[(index + delta + buttons.length) % buttons.length];
    next.focus();
    select(next.dataset.tab);
  });
  return append(list, buttons);
}

// Feedback -------------------------------------------------------------------

let toastRegion;
export function toast(message, kind = "info", timeout = 3500) {
  if (!toastRegion || !toastRegion.isConnected) {
    toastRegion = h("div", { class: "toast-region", role: "status", "aria-live": "polite" });
    document.body.append(toastRegion);
  }
  const names = { success: "check", danger: "alert", warning: "alert" };
  const item = h("div", { class: ["toast", `toast-${kind}`] }, icon(names[kind] ?? "info", { size: 16 }), h("span", null, message));
  toastRegion.append(item);
  setTimeout(() => {
    item.classList.add("toast-leave");
    setTimeout(() => item.remove(), 250);
  }, timeout);
}

export function confirmDialog({ title, body, confirmLabel = "Confirm", cancelLabel = "Cancel", tone = "primary", wide = false }) {
  return new Promise((resolve) => {
    const titleId = uid("dialog-title");
    const cancel = h("button", { type: "button", class: "btn" }, cancelLabel);
    const confirm = h("button", { type: "button", class: ["btn", tone === "danger" ? "btn-danger" : "btn-primary"] }, confirmLabel);
    const dialog = h(
      "dialog",
      { class: wide ? "dialog dialog-wide" : "dialog", "aria-labelledby": titleId },
      h("h2", { id: titleId, class: "dialog-title" }, title),
      h("div", { class: "dialog-body" }, body),
      h("div", { class: "dialog-actions" }, cancel, confirm),
    );
    let settled = false;
    const close = (value) => {
      if (settled) return;
      settled = true;
      dialog.close();
      dialog.remove();
      resolve(value);
    };
    cancel.addEventListener("click", () => close(false));
    confirm.addEventListener("click", () => close(true));
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      close(false);
    });
    document.body.append(dialog);
    dialog.showModal();
    cancel.focus();
  });
}

// Code, JSON and diff views --------------------------------------------------

const PY_KEYWORDS = new Set(
  "False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield match case".split(" "),
);
const PY_NAMES = new Set("tool Input StateGraph state START END str int float bool dict list".split(" "));
const PY_TOKEN =
  /(#[^\n]*)|([rRbBuUfF]{0,2}(?:"""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?))|(\b\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?\b)|([A-Za-z_][A-Za-z0-9_]*)|(\s+)|([\s\S])/gy;

function pythonTokens(source) {
  const tokens = [];
  PY_TOKEN.lastIndex = 0;
  let match;
  while (PY_TOKEN.lastIndex < source.length && (match = PY_TOKEN.exec(source))) {
    const [text, comment, string, number, name] = match;
    let type = null;
    if (comment) type = "com";
    else if (string) type = "str";
    else if (number) type = "num";
    else if (name) {
      if (PY_KEYWORDS.has(name)) type = "kw";
      else if (PY_NAMES.has(name)) type = "name";
      else if (source[PY_TOKEN.lastIndex] === "(") type = "fn";
    }
    tokens.push({ type, text });
  }
  return tokens;
}

function tokenLines(tokens) {
  const lines = [[]];
  for (const token of tokens) {
    const parts = token.text.split("\n");
    parts.forEach((part, index) => {
      if (index > 0) lines.push([]);
      if (part) lines[lines.length - 1].push({ type: token.type, text: part });
    });
  }
  return lines;
}

export function codeView(source, { language = "python", label = "Source code" } = {}) {
  const text = String(source ?? "");
  const lines = tokenLines(language === "python" ? pythonTokens(text) : [{ type: null, text }]);
  if (lines.length > 1 && lines[lines.length - 1].length === 0) lines.pop();
  return h(
    "div",
    { class: "code", role: "region", "aria-label": label, tabindex: "0" },
    lines.map((tokens, index) =>
      h(
        "div",
        { class: "code-line" },
        h("span", { class: "code-gutter", "aria-hidden": "true" }, String(index + 1)),
        h("span", { class: "code-text" }, tokens.map((token) => (token.type ? h("span", { class: `tok-${token.type}` }, token.text) : token.text))),
      ),
    ),
  );
}

export function jsonView(value, { label = "JSON value" } = {}) {
  const pre = h("pre", { class: "json", tabindex: "0", role: "region", "aria-label": label });
  const text = JSON.stringify(value, null, 2) ?? "undefined";
  if (text.length > 200_000) {
    pre.textContent = text;
    return pre;
  }
  renderJson(pre, value, 0);
  return pre;
}

function renderJson(parent, value, depth) {
  const indent = "  ".repeat(depth);
  // Shown as it will be sent.
  if (value instanceof Exact) return parent.append(h("span", { class: typeof value.toJSON() === "number" ? "j-num" : null }, value.text));
  if (Array.isArray(value)) {
    if (!value.length) return parent.append("[]");
    parent.append("[\n");
    value.forEach((item, index) => {
      parent.append(`${indent}  `);
      renderJson(parent, item, depth + 1);
      parent.append(index < value.length - 1 ? ",\n" : "\n");
    });
    return parent.append(`${indent}]`);
  }
  if (value && typeof value === "object") {
    const entries = Object.entries(value);
    if (!entries.length) return parent.append("{}");
    parent.append("{\n");
    entries.forEach(([key, item], index) => {
      parent.append(`${indent}  `, h("span", { class: "j-key" }, JSON.stringify(key)), ": ");
      renderJson(parent, item, depth + 1);
      parent.append(index < entries.length - 1 ? ",\n" : "\n");
    });
    return parent.append(`${indent}}`);
  }
  const kinds = { string: "j-str", number: "j-num", boolean: "j-bool" };
  return parent.append(h("span", { class: value === null ? "j-null" : kinds[typeof value] }, JSON.stringify(value)));
}

// Line diff using a longest common subsequence over the changed middle.
export function lineDiff(before, after) {
  const a = before.split("\n");
  const b = after.split("\n");
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start += 1;
  let endA = a.length;
  let endB = b.length;
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA -= 1;
    endB -= 1;
  }
  const x = a.slice(start, endA);
  const y = b.slice(start, endB);
  const n = x.length;
  const m = y.length;
  if (n * m > 4_000_000) return null;
  const width = m + 1;
  const lcs = new Uint32Array((n + 1) * width);
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      lcs[i * width + j] = x[i] === y[j] ? lcs[(i + 1) * width + j + 1] + 1 : Math.max(lcs[(i + 1) * width + j], lcs[i * width + j + 1]);
    }
  }
  const ops = [];
  for (let k = 0; k < start; k += 1) ops.push({ type: "eq", a: k + 1, b: k + 1, text: a[k] });
  let i = 0;
  let j = 0;
  while (i < n || j < m) {
    if (i < n && j < m && x[i] === y[j]) {
      ops.push({ type: "eq", a: start + i + 1, b: start + j + 1, text: x[i] });
      i += 1;
      j += 1;
    } else if (i < n && (j === m || lcs[(i + 1) * width + j] >= lcs[i * width + j + 1])) {
      ops.push({ type: "del", a: start + i + 1, text: x[i] });
      i += 1;
    } else {
      ops.push({ type: "add", b: start + j + 1, text: y[j] });
      j += 1;
    }
  }
  for (let k = 0; endA + k < a.length; k += 1) {
    ops.push({ type: "eq", a: endA + k + 1, b: endB + k + 1, text: a[endA + k] });
  }
  return ops;
}

export function diffView(before, after, { context = 3 } = {}) {
  const ops = lineDiff(String(before ?? ""), String(after ?? ""));
  if (!ops) return callout("info", "These sources are too large to compare here.");
  const changed = ops.filter((op) => op.type !== "eq");
  if (!changed.length) return emptyState({ icon: "check", title: "The source is identical to the parent revision." });
  const visible = new Array(ops.length).fill(false);
  ops.forEach((op, index) => {
    if (op.type === "eq") return;
    for (let k = Math.max(0, index - context); k <= Math.min(ops.length - 1, index + context); k += 1) visible[k] = true;
  });
  const added = changed.filter((op) => op.type === "add").length;
  const removed = changed.length - added;
  const container = h("div", { class: "diff", role: "region", "aria-label": "Source changes", tabindex: "0" });
  let hidden = 0;
  const flush = () => {
    if (!hidden) return;
    container.append(h("div", { class: "diff-skip" }, `${plural(hidden, "unchanged line")}`));
    hidden = 0;
  };
  ops.forEach((op, index) => {
    if (!visible[index]) {
      hidden += 1;
      return;
    }
    flush();
    const sign = op.type === "add" ? "+" : op.type === "del" ? "−" : " ";
    const spoken = op.type === "add" ? "Added: " : op.type === "del" ? "Removed: " : "";
    container.append(
      h(
        "div",
        { class: ["diff-line", `diff-${op.type}`] },
        h("span", { class: "diff-num", "aria-hidden": "true" }, op.a ?? ""),
        h("span", { class: "diff-num", "aria-hidden": "true" }, op.b ?? ""),
        h("span", { class: "diff-sign", "aria-hidden": "true" }, sign),
        h("span", { class: "diff-text" }, spoken ? h("span", { class: "visually-hidden" }, spoken) : null, op.text),
      ),
    );
  });
  flush();
  return h(
    "div",
    null,
    h("p", { class: "diff-summary" }, h("span", { class: "diff-added" }, `+${added}`), " ", h("span", { class: "diff-removed" }, `−${removed}`), ` ${plural(changed.length, "changed line")}`),
    container,
  );
}

// Recipe expressions ---------------------------------------------------------

export function isReference(expr) {
  return Boolean(expr) && typeof expr === "object" && !Array.isArray(expr) && Object.keys(expr).length === 1 && Array.isArray(expr.$state);
}

export function referenceText(expr) {
  return expr.$state.reduce((text, part) => (typeof part === "number" ? `${text}[${part}]` : `${text}.${part}`), "state");
}

// Render a compiled argument as recipe-like code, highlighting state references.
export function expressionView(expr) {
  const out = h("code", { class: "expr" });
  writeExpression(out, expr);
  return out;
}

function writeExpression(out, expr) {
  if (isReference(expr)) {
    out.append(h("span", { class: "expr-ref", title: "Resolved at run time" }, referenceText(expr)));
  } else if (Array.isArray(expr)) {
    out.append("[");
    expr.forEach((item, index) => {
      if (index) out.append(", ");
      writeExpression(out, item);
    });
    out.append("]");
  } else if (expr && typeof expr === "object") {
    const entries = Object.entries(expr.$object && Object.keys(expr).length === 1 ? expr.$object : expr);
    out.append("{");
    entries.forEach(([key, value], index) => {
      if (index) out.append(", ");
      out.append(h("span", { class: "j-key" }, JSON.stringify(key)), ": ");
      writeExpression(out, value);
    });
    out.append("}");
  } else {
    out.append(h("span", { class: typeof expr === "string" ? "j-str" : "j-num" }, JSON.stringify(expr)));
  }
}

// JSON Schema summaries --------------------------------------------------------

export function schemaType(schema) {
  if (!schema || typeof schema !== "object") return "any";
  if (schema.type === "array") return `list[${schemaType(schema.items)}]`;
  if (Array.isArray(schema.type)) return schema.type.join(" | ");
  const names = { string: "string", integer: "integer", number: "number", boolean: "boolean", object: "object", null: "null" };
  return names[schema.type] ?? (schema.enum ? "enum" : "any");
}

export function schemaConstraints(schema) {
  if (!schema || typeof schema !== "object") return [];
  const parts = [];
  const add = (key, label) => {
    if (schema[key] !== undefined) parts.push(`${label} ${typeof schema[key] === "string" ? schema[key] : JSON.stringify(schema[key])}`);
  };
  add("minLength", "min length");
  add("maxLength", "max length");
  add("minimum", "≥");
  add("exclusiveMinimum", ">");
  add("maximum", "≤");
  add("exclusiveMaximum", "<");
  add("minItems", "min items");
  add("maxItems", "max items");
  add("pattern", "matches");
  add("format", "format");
  if (schema.enum) parts.push(`one of ${schema.enum.map((value) => JSON.stringify(value)).join(", ")}`);
  if (schema.const !== undefined) parts.push(`equals ${JSON.stringify(schema.const)}`);
  if (schema["x-nonblank"]) parts.push("not blank");
  if (schema["x-export-path"]) parts.push("export path");
  if (schema["x-literal"]) parts.push("literal value only");
  return parts;
}

export function schemaTable(schema, { empty = "No fields." } = {}) {
  if (!schema || schema.type !== "object" || !schema.properties) {
    return h("p", null, h("span", { class: "muted" }, "Type "), h("code", null, schemaType(schema)), ...schemaConstraints(schema).map((part) => [" · ", h("span", { class: "muted" }, part)]));
  }
  const required = new Set(schema.required ?? []);
  const rows = Object.entries(schema.properties).map(([name, property]) => ({ name, property }));
  return table({
    columns: [
      { label: "Name", render: (row) => h("code", null, row.name) },
      { label: "Type", render: (row) => h("code", { class: "muted-code" }, schemaType(row.property)) },
      { label: "Required", render: (row) => (required.has(row.name) ? "Yes" : h("span", { class: "muted" }, "No")) },
      {
        label: "Constraints",
        render: (row) => {
          const constraints = schemaConstraints(row.property);
          return constraints.length ? constraints.map((part) => chip(part, { mono: false })) : h("span", { class: "muted" }, "—");
        },
      },
    ],
    rows,
    empty: h("p", { class: "muted" }, empty),
  });
}

// Polls while the page is visible, never overlapping requests.
export function poll(callback, interval) {
  let stopped = false;
  let timer = null;
  const tick = async () => {
    if (stopped) return;
    if (document.visibilityState === "visible") {
      try {
        await callback();
      } catch {
        // Each page reports its own errors; polling continues.
      }
    }
    if (!stopped) timer = setTimeout(tick, interval);
  };
  timer = setTimeout(tick, interval);
  return () => {
    stopped = true;
    clearTimeout(timer);
  };
}
