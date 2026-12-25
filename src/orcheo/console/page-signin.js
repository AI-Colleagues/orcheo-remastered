import { api, getToken, setSession } from "./api.js";
import { callout, errorCallout, h, icon, replace, spinner } from "./ui.js";

const NOTICE_KEY = "orcheo.console.notice";

export function mount(root, ctx) {
  ctx.setTitle("Sign in");
  const notice = sessionStorage.getItem(NOTICE_KEY);
  sessionStorage.removeItem(NOTICE_KEY);
  const consent = (ctx.query.get("next") || "").startsWith("/oauth/consent");
  const slot = h("div");
  const footer = h("p", { class: "signin-footer muted" });
  let emailEnabled = false;

  function busy(submit, label) {
    submit.disabled = true;
    replace(submit, spinner(label), `${label}…`);
    return () => {
      submit.disabled = false;
      replace(submit, submit.dataset.label);
    };
  }

  function submitButton(label) {
    return h("button", { type: "submit", class: "btn btn-primary btn-block", "data-label": label }, label);
  }

  function switchLink(label, onClick) {
    return h("button", { type: "button", class: "btn btn-ghost btn-sm signin-switch", on: { click: onClick } }, label);
  }

  async function finish(token) {
    const status = await api.workspace(token ? { token, signal: ctx.signal } : { signal: ctx.signal });
    ctx.signIn(token, status);
  }

  function emailStep(initial = "") {
    const input = h("input", {
      id: "email",
      name: "email",
      type: "email",
      class: "input",
      autocomplete: "email",
      spellcheck: false,
      required: true,
      value: initial,
      "aria-describedby": "email-help",
      placeholder: "you@example.com",
    });
    const feedback = h("div", { "aria-live": "polite" });
    const submit = submitButton("Email me a code");
    const form = h(
      "form",
      { class: "signin-form", novalidate: true },
      h("label", { class: "label", for: "email" }, "Email address"),
      input,
      h("p", { id: "email-help", class: "hint" }, "Use the address your operator added to your grant. We'll email you a 6-digit code."),
      feedback,
      submit,
      switchLink("Use an API token instead", () => tokenStep()),
    );
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const email = input.value.trim();
      if (!email || !input.checkValidity()) {
        replace(feedback, callout("warning", "Enter your email address."));
        input.focus();
        return;
      }
      const restore = busy(submit, "Sending");
      try {
        const started = await api.startEmail(email, { signal: ctx.signal });
        if (ctx.alive()) codeStep(email, started);
      } catch (error) {
        if (!ctx.alive()) return;
        replace(feedback, errorCallout(error));
        restore();
      }
    });
    replace(slot, form);
    replace(footer, "Ask your operator to add your email address to your grant, or for a token.");
    input.focus();
  }

  function codeStep(email, started) {
    const input = h("input", {
      id: "code",
      name: "code",
      type: "text",
      class: "input mono signin-code",
      inputmode: "numeric",
      autocomplete: "one-time-code",
      pattern: "[0-9]{6}",
      maxlength: 6,
      spellcheck: false,
      required: true,
      "aria-describedby": "code-help",
      placeholder: "000000",
    });
    const feedback = h("div", { "aria-live": "polite" });
    const submit = submitButton("Sign in");
    const minutes = Math.round(started.expiresIn / 60);
    const form = h(
      "form",
      { class: "signin-form", novalidate: true },
      h("label", { class: "label", for: "code" }, "Sign-in code"),
      input,
      h(
        "p",
        { id: "code-help", class: "hint" },
        "If ",
        h("strong", null, email),
        ` can sign in, a code is on its way. It expires in ${minutes} minutes and works once.`,
      ),
      feedback,
      submit,
      h(
        "div",
        { class: "signin-switches" },
        switchLink("Use a different email", () => emailStep(email)),
        switchLink("Send a new code", () => emailStep(email)),
      ),
    );
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const code = input.value.replace(/\s+/g, "");
      if (!/^[0-9]{6}$/.test(code)) {
        replace(feedback, callout("warning", "Enter the 6-digit code from the email."));
        input.focus();
        return;
      }
      const restore = busy(submit, "Signing in");
      try {
        const tokens = await api.verifyEmail(started.challenge, code, { signal: ctx.signal });
        setSession(tokens);
        await finish(null);
      } catch (error) {
        if (!ctx.alive()) return;
        const left = error.details?.attemptsLeft;
        replace(
          feedback,
          error.code === "INVALID_CODE" && left > 0
            ? callout("danger", "That code isn't right", h("p", null, `${left} ${left === 1 ? "try" : "tries"} left for this code.`))
            : errorCallout(error),
        );
        restore();
        input.select();
      }
    });
    replace(slot, form);
    input.focus();
  }

  function tokenStep() {
    const input = h("input", {
      id: "token",
      name: "token",
      type: "password",
      class: "input mono",
      autocomplete: "off",
      spellcheck: false,
      required: true,
      "aria-describedby": "token-help",
      placeholder: "Paste an operator-issued token",
    });
    const feedback = h("div", { "aria-live": "polite" });
    const submit = submitButton("Sign in");
    const form = h(
      "form",
      { class: "signin-form", novalidate: true },
      h("label", { class: "label", for: "token" }, "API token"),
      input,
      h(
        "p",
        { id: "token-help", class: "hint" },
        "The token stays in this browser tab's session storage and is sent only to ",
        h("code", null, location.origin),
        ". Closing the tab signs you out.",
      ),
      feedback,
      submit,
      emailEnabled ? switchLink("Email me a code instead", () => emailStep()) : null,
    );
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const token = input.value.trim();
      if (!token) {
        replace(feedback, callout("warning", "Enter a token to continue."));
        input.focus();
        return;
      }
      const restore = busy(submit, "Signing in");
      try {
        await finish(token);
      } catch (error) {
        if (!ctx.alive()) return;
        replace(feedback, errorCallout(error));
        restore();
        input.select();
      }
    });
    replace(slot, form);
    replace(
      footer,
      "Ask your operator for a token with the ",
      h("code", null, "read"),
      " permission. Running revisions also needs ",
      h("code", null, "execute"),
      ".",
    );
    input.focus();
  }

  root.append(
    h(
      "div",
      { class: "signin" },
      h(
        "div",
        { class: "signin-card" },
        h("div", { class: "brand brand-large" }, icon("logo", { size: 30 }), h("span", null, "Orcheo")),
        h("h1", { class: "signin-title", tabindex: "-1" }, consent ? "Sign in to connect an agent" : "Sign in to the console"),
        h(
          "p",
          { class: "muted" },
          consent
            ? "An AI agent asked to use this workspace on your behalf. Sign in to review its request."
            : "Review recipes, run approved revisions and inspect what happened.",
        ),
        notice ? callout("info", notice) : null,
        getToken() ? callout("info", "You're already signed in in this tab.", h("p", null, h("a", { href: "#/" }, "Go to the overview"))) : null,
        slot,
      ),
      footer,
    ),
  );

  replace(slot, h("div", { class: "signin-form" }, spinner("Loading")));
  api
    .authOptions({ signal: ctx.signal })
    .then((options) => {
      emailEnabled = Boolean(options.email);
    })
    .catch(() => {
      emailEnabled = false;
    })
    .finally(() => {
      if (!ctx.alive()) return;
      if (emailEnabled) emailStep();
      else tokenStep();
    });
}
