// Enough of a browser for node to run the console's page modules: elements with
// the properties and events those modules use. Nothing is laid out or drawn.

import { webcrypto } from "node:crypto";

class Node {
  parent = null;
  remove() {
    if (!this.parent) return;
    this.parent.childNodes.splice(this.parent.childNodes.indexOf(this), 1);
    this.parent = null;
  }
  get isConnected() {
    return this === document.body || Boolean(this.parent?.isConnected);
  }
}

class Text extends Node {
  constructor(data) {
    super();
    this.data = String(data);
  }
  get textContent() {
    return this.data;
  }
}

class Element extends Node {
  childNodes = [];
  attributes = {};
  listeners = {};
  dataset = {};
  className = "";
  id = "";
  title = "";
  type = "";
  name = "";
  href = "";
  checked = false;
  disabled = false;
  hidden = false;
  readOnly = false;
  files = [];
  #value;

  constructor(tag) {
    super();
    this.tagName = tag.toUpperCase();
  }

  // As a browser does: a textarea starts with its text, and a select holds one
  // of its options, the first unless another was chosen.
  get value() {
    if (this.tagName === "SELECT") {
      const options = this.children.map((option) => option.value);
      return options.includes(this.#value) ? this.#value : (options[0] ?? "");
    }
    if (this.#value !== undefined) return this.#value;
    if (this.tagName === "TEXTAREA") return this.textContent;
    return this.attributes.value ?? "";
  }
  set value(value) {
    this.#value = this.tagName === "TEXTAREA" ? String(value).replace(/\r\n?/g, "\n") : String(value);
  }

  get children() {
    return this.childNodes.filter((node) => node instanceof Element);
  }
  get textContent() {
    return this.childNodes.map((node) => node.textContent).join("");
  }
  set textContent(value) {
    this.replaceChildren(value);
  }
  get classList() {
    return {
      add: (name) => (this.className = `${this.className} ${name}`.trim()),
      remove: (name) => (this.className = this.className.split(" ").filter((each) => each !== name).join(" ")),
      contains: (name) => this.className.split(" ").includes(name),
      toggle: (name, on) => (on ? this.classList.add(name) : this.classList.remove(name)),
    };
  }

  append(...nodes) {
    for (const each of nodes) {
      const node = each instanceof Node ? each : new Text(each);
      node.remove();
      node.parent = this;
      this.childNodes.push(node);
    }
  }
  replaceChildren(...nodes) {
    for (const node of [...this.childNodes]) node.remove();
    this.append(...nodes);
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  getAttribute(name) {
    return this.attributes[name] ?? null;
  }
  removeAttribute(name) {
    delete this.attributes[name];
  }
  addEventListener(type, listener) {
    (this.listeners[type] ??= []).push(listener);
  }
  dispatch(type, props = {}) {
    const event = { type, target: this, preventDefault() {}, stopPropagation() {}, ...props };
    for (const listener of this.listeners[type] ?? []) listener(event);
  }
  click() {
    if (this.disabled) return;
    this.dispatch("click");
    let form = this.tagName === "BUTTON" && this.type === "submit" ? this.parent : null;
    while (form && form.tagName !== "FORM") form = form.parent;
    form?.dispatch("submit");
  }
  contains(node) {
    return node === this || Boolean(node?.parent && this.contains(node.parent));
  }
  focus() { document.activeElement = this; }
  select() {}
  scrollIntoView() {}
  showModal() {}
  close() {}
  querySelector() {
    return null;
  }
}

const body = new Element("body");
globalThis.Node = Node;
globalThis.document = {
  body,
  title: "",
  createElement: (tag) => new Element(tag),
  createElementNS: (_, tag) => new Element(tag),
  createTextNode: (data) => new Text(data),
  addEventListener() {},
};
globalThis.location = { hash: "#/", href: "http://localhost/ui/" };
globalThis.window = globalThis;
globalThis.crypto ??= webcrypto;
globalThis.matchMedia = () => ({ matches: false });
const stored = new Map();
globalThis.sessionStorage = {
  getItem: (key) => stored.get(key) ?? null,
  setItem: (key, value) => stored.set(key, String(value)),
  removeItem: (key) => stored.delete(key),
};
const shared = new Map();
globalThis.localStorage = {
  getItem: (key) => shared.get(key) ?? null,
  setItem: (key, value) => shared.set(key, String(value)),
  removeItem: (key) => shared.delete(key),
};
const locks = new Map();
Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
  locks: {
    request(name, action) {
      const previous = locks.get(name) ?? Promise.resolve();
      const next = previous.catch(() => {}).then(action);
      locks.set(name, next);
      return next;
    },
  },
} });

// Lets every pending reply and handler finish. Toasts set long timers, so the
// harness ends the process itself once the scenario is done.
export const settle = (milliseconds = 20) => new Promise((resolve) => setTimeout(resolve, milliseconds));

// Wait for an observable UI change, with a bound so failures terminate.
export async function waitFor(match, what, timeout = 5000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const result = match();
    if (result) return result;
    await settle(10);
  }
  throw new Error(`Timed out waiting for ${what}`);
}

export function all(match, root = body) {
  const found = [];
  const visit = (node) => {
    if (!(node instanceof Element)) return;
    if (match(node)) found.push(node);
    node.childNodes.forEach(visit);
  };
  visit(root);
  return found;
}

export function one(match, what = "element", root = body) {
  const found = all(match, root);
  if (found.length !== 1) throw new Error(`Expected one ${what}, found ${found.length} in: ${root.textContent}`);
  return found[0];
}

export const buttons = (label, root) => all((node) => node.tagName === "BUTTON" && node.textContent.trim() === label, root);

export async function press(label, root) {
  one((node) => node.tagName === "BUTTON" && node.textContent.trim() === label, `“${label}” button`, root).click();
  await settle();
}

// The control a label names.
export function labelled(text, root) {
  const label = one((node) => node.tagName === "LABEL" && node.textContent.trim() === text, `“${text}” label`, root);
  const id = label.getAttribute("for");
  return one((node) => node.id === id, `control labelled “${text}”`);
}

// Types into a control, or chooses from it, as a person would.
export function type(control, value) {
  control.value = value;
  control.dispatch("input");
  control.dispatch("change");
}

export const text = () => body.textContent;

// Mounts a page as the router does. The returned function leaves it.
export function mount(page, { params = {}, query = {}, permissions = ["read", "publish", "execute", "administer"], paused = false } = {}) {
  const controller = new AbortController();
  const root = document.createElement("div");
  document.body.replaceChildren(root);
  page.mount(root, {
    params,
    query: new URLSearchParams(query),
    signal: controller.signal,
    status: { workspace: "default", actor: "operator", permissions, verified: true, paused },
    can: (permission) => permissions.includes(permission),
    alive: () => !controller.signal.aborted,
    onCleanup() {},
    poll() {},
    setTitle() {},
    setQuery() {},
    refreshStatus: async () => {},
  });
  return () => controller.abort();
}
