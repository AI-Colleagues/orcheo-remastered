import { api, encode, Exact, newRequestKey, recallInputs, rememberInputs, sessionIdentity } from "./api.js";
import { describe } from "./messages.js";
import {
  badge,
  button,
  callout,
  card,
  errorCallout,
  expressionView,
  h,
  icon,
  idValue,
  jsonView,
  kv,
  loading,
  pageHeader,
  parseExact,
  replace,
  roundedNumber,
  schemaConstraints,
  schemaType,
  shortId,
  spinner,
  toast,
  uid,
} from "./ui.js";
import { href, routeFlow, writeLabel, writePath } from "./views.js";

const MISSING = Symbol("missing");
// Errors after which the request may or may not have reached the service.
const UNCERTAIN = new Set(["SERVICE_UNAVAILABLE", "REQUEST_TIMEOUT", "INVALID_RESPONSE", "OPERATIONAL_FAILURE"]);

export function mount(root, ctx) {
  const { recipe, revision } = ctx.params;
  const from = ctx.query.get("from");
  ctx.setTitle(`Run ${recipe}`);
  replace(root, loading());

  const header = (head) =>
    pageHeader({
      eyebrow: "Run a revision",
      title: recipe,
      back: { href: href.revision(recipe, revision), label: "Back to the revision" },
      subtitle: [
        "Revision ",
        h("a", { class: "mono", href: href.revision(recipe, revision), title: revision }, shortId(revision, 12)),
        " ",
        head === undefined ? null : head ? badge("head", "accent") : badge("earlier revision", "neutral"),
      ],
    });

  async function load() {
    try {
      const base = await api.preview(recipe, revision, undefined, { signal: ctx.signal });
      if (ctx.alive()) render(base);
    } catch (error) {
      if (ctx.alive()) replace(root, header(), errorCallout(error, { retry: load }));
    }
  }

  function render(base) {
    const plan = base.plan;
    const properties = plan.inputs?.properties ?? {};
    const required = new Set(plan.inputs?.required ?? []);
    const fields = Object.entries(properties).map(([name, schema]) => inputField(name, schema, required.has(name)));
    const defaultTexts = base.defaultTexts ?? {};
    const resetDefaults = () => {
      for (const field of fields) {
        if (Object.hasOwn(defaultTexts, field.name)) field.setDefault(defaultTexts[field.name]);
        else field.clear();
        field.setError(null);
      }
    };
    resetDefaults();
    const resetButton = Object.keys(defaultTexts).length
      ? button("Reset to defaults", { onClick: () => { resetDefaults(); markEdited(); } })
      : null;
    const previous = from ? recallInputs(from) : null;
    if (previous) {
      for (const field of fields) {
        if (Object.hasOwn(previous, field.name)) field.setValue(previous[field.name]);
      }
    }
    const formFeedback = h("div", { "aria-live": "polite" });
    const reviewButton = h("button", { type: "submit", class: "btn btn-primary" }, icon("search", { size: 16 }), "Review run");
    const form = h(
      "form",
      { class: "input-form", novalidate: true },
      previous && fields.length ? h("p", { class: "hint" }, "Filled in from run ", h("a", { class: "mono", href: href.run(from) }, shortId(from, 12)), ". Review them before running again.") : null,
      fields.length ? fields.map((field) => field.element) : h("p", { class: "muted" }, "This workflow takes no inputs."),
      formFeedback,
      h("div", { class: "form-actions" }, reviewButton, resetButton),
    );
    const reviewSlot = h("div");
    const submitSlot = h("div");
    let review = null;
    // Counts edits, so a review requested before an edit is never shown.
    let edits = 0;
    // While a run is being submitted, nothing above it can change: an edit or
    // another review would replace the card that reports the reply.
    let submitting = false;
    let submissions = 0;
    // The request keys of submissions whose replies were lost, by their inputs.
    // Reviewing the same inputs again keeps the key, so that submitting them
    // can't start a second run.
    const unsettled = new Map();
    const setSubmitting = (value) => {
      submitting = value;
      if (value) submissions += 1;
      for (const control of [...fields.map((field) => field.control), reviewButton]) control.disabled = value;
      if (resetButton) resetButton.disabled = value;
    };
    const inputsChanged = () => {
      review = null;
      replace(reviewSlot, callout("info", "Inputs changed", h("p", null, "Review the run again before submitting.")));
      replace(submitSlot);
    };

    replace(
      root,
      header(base.head),
      blockers(base),
      card({ title: "1. Inputs", subtitle: "Provide the values this run uses. They're validated against the revision's input schema.", body: form }),
      reviewSlot,
      submitSlot,
    );

    function markEdited() {
      edits += 1;
      if (review) inputsChanged();
    }
    form.addEventListener("input", markEdited);

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      replace(formFeedback);
      const inputs = collect(fields, required);
      if (!inputs) return;
      const reviewed = edits;
      const submitted = submissions;
      reviewButton.disabled = true;
      replace(reviewButton, spinner("Reviewing"), "Reviewing…");
      try {
        const preview = await api.preview(recipe, revision, inputs, { signal: ctx.signal });
        let key = unsettled.get(encode(inputs)) ?? null;
        const repeat = key !== null;
        let keyError = null;
        if (!repeat && ctx.can("execute")) {
          try {
            key = await newRequestKey({ signal: ctx.signal });
          } catch (error) {
            keyError = error;
          }
        }
        // A submission started meanwhile keeps the review it was made from.
        if (!ctx.alive() || submissions !== submitted) return;
        if (edits !== reviewed) {
          inputsChanged();
          return;
        }
        review = { inputs, preview, key, keyError, repeat };
        renderReview(review);
        reviewSlot.querySelector("h2")?.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
      } catch (error) {
        if (!ctx.alive()) return;
        const field = error.code === "INVALID_INPUT" ? fieldForPath(fields, error.details.path) : null;
        if (field) {
          field.setError(`${describe(error.code).title}${error.details.path ? ` at ${error.details.path}` : ""}. Check this value against its constraints.`);
          field.control.focus();
        } else {
          replace(formFeedback, errorCallout(error));
        }
      } finally {
        if (ctx.alive()) {
          reviewButton.disabled = submitting;
          replace(reviewButton, icon("search", { size: 16 }), review ? "Review again" : "Review run");
        }
      }
    });

    function renderReview(current) {
      const { preview } = current;
      const values = Object.fromEntries(preview.calls.map((call) => [call.step, call.args]));
      replace(
        reviewSlot,
        card({
          title: "2. Review the plan",
          subtitle: "Arguments are shown with your inputs applied. References to earlier steps resolve while the run executes.",
          body: [routeFlow(preview.plan, { values }), h("details", { class: "details" }, h("summary", null, "Inputs as JSON"), jsonView(current.inputs, { label: "Run inputs" }))],
        }),
      );
      renderSubmit(current);
    }

    function renderSubmit(current) {
      const { preview, key, keyError } = current;
      const writes = preview.writeSet;
      const calls = Object.fromEntries(preview.calls.map((call) => [call.step, call]));
      const checks = writes.map((step) => {
        const call = calls[writePath(step)];
        const id = uid(`authorize-${step}`);
        const box = h("input", { type: "checkbox", id, class: "checkbox" });
        const literal = Object.entries(call.args).filter(([, value]) => !(value && typeof value === "object"));
        return {
          box,
          element: h(
            "div",
            { class: "authorize" },
            box,
            h(
              "label",
              { for: id },
              h("span", { class: "authorize-title" }, "Authorize ", h("code", null, writeLabel(step)), " to call ", h("code", null, call.tool), " via ", h("code", null, call.pin?.connection ?? "default")),
              literal.length
                ? h("span", { class: "authorize-detail" }, literal.map(([name, value], index) => [index ? " · " : "", h("span", { class: "muted" }, `${name} `), expressionView(value)]))
                : null,
            ),
          ),
        };
      });
      const feedback = h("div", { "aria-live": "polite" });
      const submit = h("button", { type: "button", class: "btn btn-primary" }, icon("play", { size: 16 }), "Submit run");
      const blockedReason = !ctx.can("execute")
        ? callout("warning", "Your token can't submit runs", h("p", null, "Submitting needs a grant with the execute permission."))
        : !preview.readiness.executable
          ? readinessCallout(preview.readiness.blocked)
          : null;
      const update = () => {
        submit.disabled = Boolean(blockedReason) || !current.key || checks.some((check) => !check.box.checked);
      };
      checks.forEach((check) => check.box.addEventListener("change", update));
      update();
      const freeze = (value) => {
        setSubmitting(value);
        for (const check of checks) check.box.disabled = value;
      };

      submit.addEventListener("click", async () => {
        submit.disabled = true;
        replace(submit, spinner("Submitting"), "Submitting…");
        replace(feedback);
        freeze(true);
        try {
          const identity = sessionIdentity();
          const run = await api.submit(
            {
              recipe,
              revision,
              inputs: current.inputs,
              writes,
              approval: writes.length ? preview.approval : null,
              key: current.key,
            },
            { signal: ctx.signal, timeout: 60_000 },
          );
          rememberInputs(run.id, current.inputs, identity);
          toast(`Run ${shortId(run.id)} submitted`, "success");
          location.hash = href.run(run.id);
        } catch (error) {
          if (!ctx.alive()) return;
          freeze(false);
          const uncertain = UNCERTAIN.has(error.code);
          if (uncertain) unsettled.set(encode(current.inputs), current.key);
          // A restore ended the key's epoch, so only a new key can be used.
          if (error.code === "REQUEST_EPOCH_LOST") unsettled.delete(encode(current.inputs));
          replace(
            feedback,
            errorCallout(error),
            uncertain
              ? callout("info", "The submission may have reached the service", h("p", null, "Submitting again with the same request key and inputs is safe. If the first attempt created a run, the service returns that run instead of starting another."))
              : null,
          );
          replace(submit, icon(uncertain ? "refresh" : "play", { size: 16 }), uncertain ? "Retry submission" : "Submit run");
          update();
        }
      });

      const keyRow = key
        ? idValue(key, { full: true })
        : keyError
          ? h("div", null, errorCallout(keyError, { kind: "warning", retry: retryKey }))
          : h("span", { class: "muted" }, "Not available");

      async function retryKey() {
        try {
          current.key = await newRequestKey({ signal: ctx.signal });
          current.keyError = null;
        } catch (error) {
          current.keyError = error;
        }
        if (ctx.alive() && review === current) renderSubmit(current);
      }

      replace(
        submitSlot,
        card({
          title: "3. Authorize and submit",
          subtitle: writes.length ? "A run must authorize every write step of the revision. The approval names this exact revision and plan." : "This revision is read-only, so no write approval is needed.",
          body: [
            blockedReason,
            current.repeat
              ? callout("info", "An earlier submission may have reached the service", h("p", null, "These are the same inputs, so this review keeps its request key: submitting returns that run if there is one, and starts no second run."))
              : null,
            checks.length ? h("fieldset", { class: "authorize-list" }, h("legend", { class: "visually-hidden" }, "Write authorization"), checks.map((check) => check.element)) : null,
            kv([
              writes.length ? ["Approval", h("span", { class: "cell-stack" }, h("span", null, "workspace ", h("code", null, preview.approval.workspace)), h("span", null, "plan ", idValue(preview.approval.planDigest, { length: 16 })))] : undefined,
              ["Request key", keyRow],
            ]),
            h("p", { class: "hint" }, "Keep the request key to retry this exact submission. Retrying with the same key and payload returns the original run instead of starting another."),
            feedback,
            h("div", { class: "form-actions" }, submit),
          ],
        }),
      );
    }
  }

  load();
}

function blockers(base) {
  const items = [];
  if (!base.readiness.executable) items.push(readinessCallout(base.readiness.blocked));
  return items;
}

function readinessCallout(diagnostic) {
  const { title, hint } = describe(diagnostic?.code);
  return callout(
    "danger",
    `This revision can't run right now: ${title.charAt(0).toLowerCase()}${title.slice(1)}`,
    hint ? h("p", null, hint) : null,
    h("p", { class: "callout-meta" }, h("code", null, diagnostic?.code ?? "UNKNOWN")),
  );
}

function inputField(name, schema, required) {
  const id = uid(`input-${name}`);
  const errorId = `${id}-error`;
  const hintId = `${id}-hint`;
  const type = schema?.type;
  const describedBy = `${hintId} ${errorId}`;
  let control;
  let read;
  let defaultText;
  let defaultControlValue;
  const controlValue = () => type === "boolean" ? control.checked : control.value;
  if (type === "boolean") {
    control = h("input", { type: "checkbox", id, name, class: "checkbox", "aria-describedby": describedBy });
    read = () => control.checked;
  } else if (type === "integer" || type === "number") {
    control = h("input", {
      // Number controls can sanitize very large published integers to an
      // empty value. Keep the text and validate it in read() instead.
      type: "text",
      id,
      name,
      class: "input",
      inputMode: type === "integer" ? "numeric" : "decimal",
      "aria-describedby": describedBy,
    });
    read = () => {
      const raw = control.value.trim();
      if (!raw) return MISSING;
      const value = Number(raw);
      const jsonNumber = /^-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?$/.test(raw);
      if (!jsonNumber || !Number.isFinite(value) || (type === "integer" && !Number.isInteger(value))) {
        throw new Error(type === "integer" ? "Enter a whole number." : "Enter a number.");
      }
      // A number input may hold a decimal that a float rounds, but no whole
      // number that would be.
      if (!Number.isSafeInteger(value) && (type === "integer" || /^-?\d+$/.test(raw))) throw roundedNumber(raw);
      // A decimal such as 1.0 is sent as typed, where it is JSON.
      return type === "number" ? new Exact(raw) : value;
    };
  } else if (type === "string") {
    control = h("input", {
      type: "text",
      id,
      name,
      class: "input",
      spellcheck: false,
      autocomplete: "off",
      "aria-describedby": describedBy,
    });
    // Length is checked here so every short field is flagged at once; the
    // service reports one error at a time. JSON Schema counts code points.
    read = () => {
      const value = control.value;
      const length = [...value].length;
      if (schema.minLength !== undefined && length < schema.minLength) {
        throw new Error(schema.minLength === 1 ? "Enter a value." : `Enter at least ${schema.minLength} characters.`);
      }
      if (schema.maxLength !== undefined && length > schema.maxLength) {
        throw new Error(`Enter at most ${schema.maxLength} characters.`);
      }
      return value;
    };
  } else {
    control = h("textarea", {
      id,
      name,
      class: "input mono",
      rows: 4,
      spellcheck: false,
      placeholder: type === "array" ? "[ ]" : "{ }",
      "aria-describedby": describedBy,
    });
    read = () => {
      const raw = control.value.trim();
      if (!raw) return MISSING;
      try {
        parseExact(raw);
        return new Exact(raw);
      } catch (error) {
        throw error instanceof SyntaxError ? new Error("Enter valid JSON.") : error;
      }
    };
  }
  const error = h("p", { class: "field-error", id: errorId, hidden: true });
  const hint = h("p", { class: "hint", id: hintId }, [schemaType(schema), ...schemaConstraints(schema)].join(" · "), type === "array" || type === "object" ? " · JSON" : "");
  const label = h("label", { class: "label", for: id }, h("code", null, name), required ? h("span", { class: "required", "aria-hidden": "true" }, " *") : null, required ? h("span", { class: "visually-hidden" }, " (required)") : null);
  const element =
    type === "boolean"
      ? h("div", { class: "field field-inline" }, control, label, hint, error)
      : h("div", { class: "field" }, label, control, hint, error);
  return {
    name,
    control,
    element,
    read() {
      // The service already validated this value. Preserve its JSON spelling:
      // converting it through Number would round large integers or turn 1.0 into 1.
      if (defaultText !== undefined && controlValue() === defaultControlValue) return new Exact(defaultText);
      return read();
    },
    clear() {
      if (type === "boolean") control.checked = false;
      else control.value = "";
    },
    // Takes the JSON text an earlier run was given.
    setValue(text) {
      const value = JSON.parse(text);
      if (type === "boolean") control.checked = value === true;
      else if (type === "string") control.value = typeof value === "string" ? value : "";
      else if (type === "integer" || type === "number") control.value = typeof value === "number" ? text : "";
      else control.value = text;
    },
    setDefault(text) {
      this.setValue(text);
      defaultText = text;
      defaultControlValue = controlValue();
    },
    setError(message) {
      error.hidden = !message;
      error.textContent = message ?? "";
      if (message) control.setAttribute("aria-invalid", "true");
      else control.removeAttribute("aria-invalid");
    },
  };
}

function collect(fields, required) {
  const inputs = {};
  let firstInvalid = null;
  for (const field of fields) {
    field.setError(null);
    try {
      const value = field.read();
      if (value === MISSING) {
        if (required.has(field.name)) throw new Error("This input is required.");
      } else {
        inputs[field.name] = value;
      }
    } catch (error) {
      field.setError(error.message);
      firstInvalid ??= field;
    }
  }
  if (firstInvalid) {
    firstInvalid.control.focus();
    return null;
  }
  return inputs;
}

function fieldForPath(fields, path) {
  const match = /^\/inputs\/([^/]+)/.exec(path ?? "");
  if (!match) return null;
  const name = match[1].replaceAll("~1", "/").replaceAll("~0", "~");
  return fields.find((field) => field.name === name) ?? null;
}
