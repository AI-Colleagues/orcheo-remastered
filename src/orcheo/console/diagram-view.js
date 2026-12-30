import { exactPlan, planDiagrams } from "./plan-diagram.js";
import { h, replace } from "./ui.js";

const unavailable = () => h("p", { class: "muted", role: "status" }, "The diagram is unavailable for this plan. The revision details remain available below.");

// Each revision owns its frames and message ports. Disposing closes every
// channel before another tab or revision can display a result.
export function diagramView(plan, signal, lockText) {
  const cleanups = [];
  let diagram;
  try {
    diagram = planDiagrams(plan, exactPlan(lockText));
  } catch {
    return { element: unavailable(), dispose() {} };
  }
  function dispose() {
    for (const cleanup of cleanups.splice(0)) cleanup();
    signal?.removeEventListener("abort", dispose);
  }
  signal?.addEventListener("abort", dispose, { once: true });

  function view(part, title) {
    const source = h("details", { class: "details" }, h("summary", null, "Mermaid source"),
      h("pre", { class: "diagram-source" }, part.source));
    const details = h("details", { class: "details diagram-details" },
      h("summary", null, "Step and route details"),
      h("dl", null, part.details.map(({ name, description }) => [
        h("dt", null, name), h("dd", null, description),
      ])));
    const children = part.children.map(({ name, diagram: child }) => {
      const details = h("details", { class: "details diagram-child" }, h("summary", null, `Child graph for ${name}`));
      let mounted = false;
      details.addEventListener("toggle", () => {
        if (details.open && !mounted) {
          mounted = true;
          details.append(view(child, `Child graph for ${name}`));
        }
      });
      return details;
    });
    if (part.outline !== undefined) {
      return h("div", { class: "plan-diagram" },
        h("p", { class: "muted", role: "status" }, "This graph is too large to draw. Its connections are listed below."),
        h("pre", { class: "diagram-source" }, part.outline), details, source, children);
    }
    const status = h("p", { class: "muted", role: "status" }, "Rendering diagram…");
    const frame = h("iframe", { class: "plan-diagram-frame diagram-loading", title, "aria-hidden": "true", tabindex: "-1" });
    frame.setAttribute("sandbox", "allow-scripts");
    let port;
    let timer;
    let finished = false;
    const finish = (error) => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      port?.close();
      if (error) {
        frame.remove();
        replace(status, "Unable to render this diagram. The Mermaid source and revision details remain available.");
      }
    };
    frame.addEventListener("load", () => {
      if (finished || signal?.aborted) return;
      try {
        const channel = new MessageChannel();
        port = channel.port1;
        port.onmessage = ({ data }) => {
          if (finished || signal?.aborted) return;
          if (!Number.isFinite(data?.height) || data.height <= 0 || data.height > 10000) {
            finish(true);
            return;
          }
          frame.height = String(Math.max(200, Math.min(4000, data.height)));
          frame.className = "plan-diagram-frame";
          frame.removeAttribute("aria-hidden");
          frame.removeAttribute("tabindex");
          status.remove();
          finish(false);
        };
        frame.contentWindow.postMessage({ source: part.source }, "*", [channel.port2]);
      } catch {
        finish(true);
      }
    }, { once: true });
    frame.addEventListener("error", () => finish(true), { once: true });
    // Start the timeout when the frame loads, so an unattached view has no timer.
    frame.addEventListener("load", () => {
      if (!finished) timer = setTimeout(() => finish(true), 15000);
    }, { once: true });
    frame.src = "diagram-frame.html";
    cleanups.push(() => {
      finished = true;
      clearTimeout(timer);
      port?.close();
      frame.remove();
    });
    return h("div", { class: "plan-diagram" }, status, frame,
      h("p", { class: "muted diagram-scroll-hint" }, "Scroll inside the diagram to see wider routes."),
      details, source, children);
  }
  return { element: view(diagram, "Selected revision workflow diagram"), dispose };
}
