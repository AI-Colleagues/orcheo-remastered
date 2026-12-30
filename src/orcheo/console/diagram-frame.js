// Runs in a sandboxed frame with no access to the console session or network.
// Copy only known SVG elements and attributes from Mermaid's strict output.
const SVG = "http://www.w3.org/2000/svg";
const tags = new Set(["svg", "g", "path", "rect", "polygon", "circle", "ellipse", "line", "polyline", "text", "tspan", "defs", "marker", "title", "desc"]);
const attrs = new Set(["id", "class", "viewBox", "width", "height", "x", "y", "x1", "x2", "y1", "y2", "cx", "cy", "r", "rx", "ry", "d", "points", "transform", "text-anchor", "dominant-baseline", "dy", "dx", "markerWidth", "markerHeight", "refX", "refY", "orient", "markerUnits", "marker-end", "marker-start", "role", "aria-label", "aria-labelledby", "aria-describedby"]);
// Mermaid can split a decimal entity across tspans. Decode once across the
// text element, keeping each character in the span where its entity began.
function decodeSvgText(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  const raw = nodes.map((node) => node.data).join("");
  const output = nodes.map(() => "");
  const entity = /&#(\d{1,7});/y;
  let index = 0;
  let end = nodes[0]?.length ?? 0;
  let span = 0;
  while (index < raw.length) {
    while (index >= end) end += nodes[++span].length;
    entity.lastIndex = index;
    const match = entity.exec(raw);
    const point = match ? Number(match[1]) : -1;
    if (match && point <= 0x10ffff && !(point >= 0xd800 && point <= 0xdfff)) {
      output[span] += String.fromCodePoint(point);
      index += match[0].length;
    } else {
      output[span] += raw[index++];
    }
  }
  nodes.forEach((node, i) => { node.data = output[i]; });
}
function copySvg(node) {
  if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent);
  if (node.namespaceURI !== SVG || !tags.has(node.localName)) return null;
  const result = document.createElementNS(SVG, node.localName);
  for (const attr of node.attributes) {
    if (!attrs.has(attr.name)) continue;
    if (attr.name.startsWith("marker-") && !/^url\(#[\w-]+\)$/.test(attr.value)) continue;
    result.setAttribute(attr.name, attr.value);
  }
  for (const child of node.childNodes) {
    const safe = copySvg(child);
    if (safe) result.append(safe);
  }
  return result;
}

mermaid.initialize({
  startOnLoad: false,
  securityLevel: "strict",
  htmlLabels: false,
  fontFamily: "system-ui, sans-serif",
  themeVariables: { fontSize: "16px" },
  flowchart: { htmlLabels: false, curve: "linear", nodeSpacing: 48, rankSpacing: 64, padding: 16 },
  maxTextSize: 50000,
});

window.addEventListener("message", async (event) => {
  if (event.source !== window.parent || !event.ports[0]) return;
  const port = event.ports[0];
  const source = event.data?.source;
  try {
    if (typeof source !== "string" || !source.startsWith("flowchart TD\n") || source.length > 50000) throw new Error();
    const { svg } = await mermaid.render("workflow-diagram", source);
    const parsed = new DOMParser().parseFromString(svg, "image/svg+xml");
    if (parsed.documentElement.localName !== "svg") throw new Error();
    const safe = copySvg(parsed.documentElement);
    safe.querySelectorAll("text, title, desc").forEach(decodeSvgText);
    const box = safe.getAttribute("viewBox")?.trim().split(/\s+/).map(Number);
    if (!box || box.length !== 4 || !box.every(Number.isFinite) || box[2] <= 0 || box[3] <= 0) throw new Error();
    safe.setAttribute("width", String(Math.ceil(box[2])));
    safe.setAttribute("height", String(Math.ceil(box[3])));
    document.getElementById("diagram").replaceChildren(safe);
    port.postMessage({ height: Math.ceil(document.documentElement.scrollHeight) });
  } catch {
    document.getElementById("diagram").replaceChildren();
    port.postMessage({ error: true });
  }
});
