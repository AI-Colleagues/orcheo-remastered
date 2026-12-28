// Convert the compiler's plan into Mermaid flowcharts. Only generated IDs and
// quoted, escaped labels enter Mermaid. Each child has its own diagram.
const NAME = /^[a-z][a-z0-9_]{0,63}$/;
const START = "__start__";
const END = "__end__";
const IDENTIFIER = /^[A-Za-z_][A-Za-z0-9_]*$/;
const KEYWORDS = new Set("False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield".split(" "));
const NUMBER = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/;
// Bound expanded connections separately from the visual rendering limit.
const MAX_CONNECTIONS = 10500;
const MAX_RENDER_CONNECTIONS = 300;
const MAX_RENDER_SOURCE = 50000;

function requireShape(condition) {
  if (!condition) throw new Error("Unsupported plan");
}

function object(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

// Mermaid's decimal entities keep punctuation and markup out of its grammar.
function label(value) {
  const chars = Array.from(String(value));
  const bounded = chars.length > 180 ? [...chars.slice(0, 179), "…"] : chars;
  return bounded.map((char) =>
    /[a-zA-Z0-9 _.-]/.test(char) ? char : `#${char.codePointAt(0)};`).join("");
}

// Parse a second view of the lock with number tokens kept as text. Matching
// strings first leaves quoted content untouched, including escaped quotes.
export function exactPlan(lockText) {
  if (typeof lockText !== "string") return null;
  try {
    const text = lockText.replace(/"(?:\\[\s\S]|[^"\\])*"|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/g,
      (token) => token.startsWith('"') ? token : JSON.stringify(token));
    return JSON.parse(text).plan ?? null;
  } catch {
    return null;
  }
}

function stateLabel(expr, exact) {
  requireShape(object(expr) && Array.isArray(expr.$state) && expr.$state.length > 0);
  requireShape(expr.$state.every((part) => typeof part === "string" ||
    (typeof part === "number" && part >= 0 && (Number.isInteger(part) || part === Infinity))));
  return "state" + expr.$state.map((part, i) => {
    if (typeof part === "string") {
      return IDENTIFIER.test(part) && !KEYWORDS.has(part) ? `.${part}` : `[${JSON.stringify(part)}]`;
    }
    const original = exact?.$state?.[i];
    const index = typeof original === "string" && /^(?:0|[1-9]\d*)$/.test(original)
      ? original : Number.isSafeInteger(part) ? String(part) : "index unavailable";
    return `[${index}]`;
  }).join("");
}

function literalLabel(value, exact) {
  if (typeof value === "number") {
    return typeof exact === "string" && NUMBER.test(exact) ? exact : "number unavailable";
  }
  if (Array.isArray(value)) return `[${value.map((item, i) => literalLabel(item, exact?.[i])).join(",")}]`;
  if (object(value)) {
    return `{${Object.entries(value).map(([key, item]) =>
      `${JSON.stringify(key)}:${literalLabel(item, exact?.[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

function testLabel(test, exact) {
  requireShape(object(test) && ["eq", "ne"].includes(test.op) && "right" in test);
  const right = literalLabel(test.right, exact?.right);
  requireShape(typeof right === "string");
  return `${stateLabel(test.left, exact?.left)} ${test.op === "eq" ? "==" : "!="} ${right}`;
}

export function planDiagrams(plan, exact = null) {
  let total = 0;
  let connections = 0;
  function build(current, depth, exactCurrent) {
    requireShape(depth <= 5 && object(current) && current.version === 1);
    requireShape(object(current.steps) && Array.isArray(current.route));
    const names = current.route;
    requireShape(names.length > 0 && names.length <= 100 && names.every((name) => typeof name === "string" && NAME.test(name)));
    requireShape(new Set(names).size === names.length && Object.keys(current.steps).length === names.length);
    total += names.length;
    requireShape(total <= 100);
    const ids = new Map([[START, "start"], [END, "finish"], ...names.map((name, i) => [name, `n${i}`])]);
    const lines = ["flowchart TD", '  start(["START"])', '  finish(["END"])'];
    const children = [];
    for (const name of names) {
      const step = current.steps[name];
      requireShape(object(step));
      let title = name;
      if ("each" in step) {
        const each = step.each;
        requireShape(object(each) && Number.isInteger(each.concurrency) && each.concurrency >= 1 && each.concurrency <= 100);
        const exactEach = exactCurrent?.steps?.[name]?.each;
        title += ` · each over ${stateLabel(each.over, exactEach?.over)} · max 100 items · ${each.concurrency} concurrent`;
        children.push({ name, diagram: build(each.plan, depth + 1, exactEach?.plan) });
      } else {
        requireShape(typeof step.tool === "string" && ["read", "write"].includes(step.effect));
        title += ` · ${step.tool} · ${step.effect}`;
      }
      lines.push(`  ${ids.get(name)}["${label(title)}"]`);
    }
    const graph = current.graph;
    requireShape(graph === undefined || (object(graph) && Array.isArray(graph.edges) && Array.isArray(graph.branches)));
    const edges = graph ? graph.edges : [START, ...names].map((from, i) => ({ from, to: [...names, END][i] }));
    const branches = graph?.branches ?? [];
    requireShape(edges.length <= MAX_CONNECTIONS && branches.length <= 8);
    const outgoing = new Map();
    const links = [];
    const endpoint = (name, source) => {
      requireShape(typeof name === "string" && ids.has(name) && name !== (source ? END : START));
      return ids.get(name);
    };
    function link(from, to) {
      endpoint(from, true);
      endpoint(to, false);
      requireShape(++connections <= MAX_CONNECTIONS);
      links.push([from, to]);
      outgoing.set(from, (outgoing.get(from) ?? 0) + 1);
    }
    for (const edge of edges) {
      requireShape(object(edge));
      const sources = Array.isArray(edge.from) ? edge.from : [edge.from];
      requireShape(sources.length > 0 && sources.length <= names.length && new Set(sources).size === sources.length);
      if (Array.isArray(edge.from)) requireShape(sources.length >= 2 && !sources.includes(START) && edge.to !== END);
      for (const from of sources) link(from, edge.to);
    }
    for (const branch of branches) {
      requireShape(object(branch) && branch.from !== START && !outgoing.has(branch.from));
      endpoint(branch.from, true);
      endpoint(branch.true, false);
      endpoint(branch.false, false);
      requireShape((connections += 2) <= MAX_CONNECTIONS);
      links.push([branch.from, branch.true], [branch.from, branch.false]);
      outgoing.set(branch.from, 1);
    }
    // Reject cycles and disconnected nodes before presenting a diagram.
    const visited = new Set();
    const visiting = new Set();
    const next = new Map();
    for (const [from, to] of links) {
      if (!next.has(from)) next.set(from, []);
      next.get(from).push(to);
    }
    function visit(name) {
      requireShape(!visiting.has(name));
      if (visited.has(name)) return;
      visiting.add(name);
      for (const target of next.get(name) ?? []) visit(target);
      visiting.delete(name);
      visited.add(name);
    }
    visit(START);
    requireShape(visited.size === ids.size && visited.has(END));
    requireShape([START, ...names].every((name) => next.has(name)));
    function arrow(from, target) {
      const annotation = outgoing.get(from) > 1 ? '|fork|' : "";
      lines.push(`  ${endpoint(from, true)} -->${annotation} ${target}`);
    }
    let join = 0;
    for (const edge of edges) {
      const sources = Array.isArray(edge.from) ? edge.from : [edge.from];
      const target = endpoint(edge.to, false);
      if (sources.length > 1) {
        const id = `join${join++}`;
        lines.push(`  ${id}{"Wait for all"}`);
        for (const from of sources) arrow(from, id);
        lines.push(`  ${id} --> ${target}`);
      } else {
        arrow(sources[0], target);
      }
    }
    branches.forEach((branch, i) => {
      const id = `branch${i}`;
      lines.push(`  ${id}{"${label(testLabel(branch.test, exactCurrent?.graph?.branches?.[i]?.test))}"}`);
      lines.push(`  ${endpoint(branch.from, true)} --> ${id}`);
      lines.push(`  ${id} -->|true| ${endpoint(branch.true, false)}`);
      lines.push(`  ${id} -->|false| ${endpoint(branch.false, false)}`);
    });
    const source = lines.join("\n");
    // Large layouts can block the browser for a long time. Keep every
    // connection available in a grouped, text-only description instead.
    let outline;
    if (links.length > MAX_RENDER_CONNECTIONS || source.length > MAX_RENDER_SOURCE) {
      const direct = new Map();
      const rows = [];
      for (const edge of edges) {
        if (Array.isArray(edge.from)) {
          rows.push(`Wait for all [${edge.from.join(", ")}] → ${edge.to}`);
        } else {
          if (!direct.has(edge.from)) direct.set(edge.from, []);
          direct.get(edge.from).push(edge.to);
        }
      }
      for (const [from, targets] of direct) rows.push(`${from} → ${targets.join(", ")}`);
      for (const [i, branch] of branches.entries()) {
        const test = Array.from(testLabel(branch.test, exactCurrent?.graph?.branches?.[i]?.test));
        const display = test.length > 180 ? test.slice(0, 179).join("") + "…" : test.join("");
        rows.push(`${branch.from}: ${display} → true: ${branch.true}, false: ${branch.false}`);
      }
      outline = rows.join("\n");
    }
    return { source, children, outline };
  }
  return build(plan, 0, exact);
}
