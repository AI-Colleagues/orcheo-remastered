// OAuth consent: a signed-in person lets an AI agent use the MCP endpoint
// as them, with no more than the permissions they choose here.

import { api } from "./api.js";
import { PERMISSIONS } from "./messages.js";
import { callout, errorCallout, h, icon, loading, replace, spinner, uid } from "./ui.js";

export function mount(root, ctx) {
  ctx.setTitle("Connect an agent");
  const requestId = ctx.query.get("request") || "";
  const body = h("div", { class: "consent-body" }, loading("Loading the request…"));
  root.append(
    h(
      "div",
      { class: "signin" },
      h(
        "div",
        { class: "signin-card consent-card" },
        h("div", { class: "brand brand-large" }, icon("logo", { size: 30 }), h("span", null, "Orcheo")),
        h("h1", { class: "signin-title", tabindex: "-1" }, "Connect an agent"),
        body,
      ),
      h("p", { class: "signin-footer muted" }, "Signed in as ", h("code", null, ctx.status?.actor ?? ""), " · ", h("a", { href: "#/" }, "Open the console")),
    ),
  );

  api
    .consent(requestId, { signal: ctx.signal })
    .then((request) => ctx.alive() && render(request))
    .catch((error) => ctx.alive() && replace(body, errorCallout(error)));

  function render(request) {
    const name = request.client.name || "An unnamed agent";
    const checks = request.requested.map((scope) => {
      const grantable = request.grantable.includes(scope);
      const id = uid(`scope-${scope}`);
      const input = h("input", { id, type: "checkbox", class: "checkbox", checked: grantable, disabled: !grantable, value: scope });
      return {
        scope,
        input,
        element: h(
          "div",
          { class: ["consent-scope", !grantable && "consent-scope-unavailable"] },
          input,
          h(
            "label",
            { for: id },
            h("span", { class: "consent-scope-title" }, h("code", null, scope)),
            h("span", { class: "consent-scope-detail" }, PERMISSIONS[scope] ?? scope, grantable ? null : ". Your grant doesn't include this."),
          ),
        ),
      };
    });
    const feedback = h("div", { "aria-live": "polite" });
    const allow = h("button", { type: "submit", class: "btn btn-primary" }, "Allow");
    const deny = h("button", { type: "button", class: "btn" }, "Deny");
    const form = h(
      "form",
      { class: "consent-form", novalidate: true },
      h(
        "p",
        null,
        h("strong", null, name),
        " wants to use the workspace ",
        h("code", null, ctx.status?.workspace ?? ""),
        " as ",
        h("code", null, request.actor),
        ".",
      ),
      h(
        "dl",
        { class: "consent-facts" },
        h("dt", null, "Returns to"),
        h("dd", null, returnsTo(request.redirect)),
        h("dt", null, "Client ID"),
        h("dd", null, h("code", null, request.client.id)),
      ),
      callout(
        "warning",
        "Only allow an agent you are connecting right now",
        h("p", null, "The agent supplied its own name, so Orcheo can't verify it. If you didn't just start connecting an agent, deny this request."),
      ),
      h(
        "fieldset",
        { class: "consent-scopes" },
        h("legend", { class: "label" }, "Allow it to"),
        checks.map((check) => check.element),
      ),
      request.grantable.length
        ? h("p", { class: "hint" }, "The agent keeps access until you or an administrator disconnect it on the Workspace page, or your grant's email or token changes. It never gets more than your grant allows.")
        : callout("info", "Your grant includes none of the requested permissions", h("p", null, "Deny the request, or ask an administrator to change your grant.")),
      feedback,
      h("div", { class: "consent-actions" }, deny, allow),
    );
    allow.disabled = !request.grantable.length;

    async function decide(approve) {
      const scopes = checks.filter((check) => check.input.checked).map((check) => check.scope);
      if (approve && !scopes.length) {
        replace(feedback, callout("warning", "Choose at least one permission, or deny the request."));
        return;
      }
      allow.disabled = deny.disabled = true;
      const pressed = approve ? allow : deny;
      const label = pressed.textContent;
      replace(pressed, spinner(label), `${label}…`);
      try {
        const { redirect } = await api.decide(requestId, approve ? { approve, scopes } : { approve }, { signal: ctx.signal });
        if (!ctx.alive()) return;
        replace(
          body,
          callout(
            approve ? "success" : "info",
            approve ? "Agent connected" : "Request denied",
            h("p", null, approve ? "Returning you to the agent. You can close this tab once it confirms." : "The agent was told that you denied access."),
            h("p", null, h("a", { href: redirect }, "Return to the agent")),
          ),
        );
        location.assign(redirect);
      } catch (error) {
        if (!ctx.alive()) return;
        replace(feedback, errorCallout(error));
        replace(pressed, label);
        allow.disabled = !request.grantable.length;
        deny.disabled = false;
      }
    }

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      decide(true);
    });
    deny.addEventListener("click", () => decide(false));
    replace(body, form);
  }
}

// Only a web URI's host names a website. Another scheme opens whatever app
// claims it, and that app chooses the rest of the URI.
function returnsTo({ scheme, host }) {
  if (scheme === "https" || scheme === "http") return h("code", null, host);
  return [h("code", null, `${scheme}:`), " (opens an app on this device)"];
}
