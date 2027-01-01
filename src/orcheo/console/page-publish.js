// Write or paste a recipe, check the plan it compiles to, and publish it with
// its fixtures: a new recipe, or a new revision of one.

import { api } from "./api.js";
import { fixtureSkeleton, plannedArgs, plannedOutputs, targetFor } from "./fixtures.js";
import { describe } from "./messages.js";
import {
  badge,
  button,
  callout,
  card,
  chip,
  confirmDialog,
  diagnosticLine,
  errorCallout,
  h,
  idValue,
  jsonView,
  kv,
  loading,
  pageHeader,
  replace,
  schemaTable,
  shortId,
  spinner,
  table,
  toast,
  uid,
} from "./ui.js";
import { href, routeFlow, writePath, writeSet, writeSetChips } from "./views.js";

// Unpublished work, so that looking something up in the catalog doesn't lose
// it. Held in this page's memory only, for the actor who wrote it. A draft
// keeps the revision it builds on, so that a publication made meanwhile is
// refused as stale instead of overwritten.
const drafts = new Map();

// What a draft holds, to tell whether anyone has changed it.
const contents = ({ source, pins, defaults, fixtures }) => JSON.stringify([source, pins, defaults, fixtures.map(({ name, text }) => [name, text])]);

const EXAMPLE = `from orcheo import END, START, Input, StateGraph, state, tool

read = tool("package.tool_name", version="1.0.0", connection="alias")

graph = StateGraph(inputs={"value": Input(str, min_length=1)})
graph.add_node("read", read(value=state.value))
graph.add_edge(START, "read")
graph.add_edge("read", END)

workflow = graph.compile(name="my-workflow", output={"result": state.read})
`;

const PIN_MODES = [
  ["keep", "Keep this revision's pins"],
  ["policies", "Take each connection's current policy"],
  ["all", "Take current tool versions and policies"],
];

export function mount(root, ctx) {
  const recipe = ctx.params.recipe ?? null;
  const from = ctx.query.get("from");
  ctx.setTitle(recipe ? `New revision of ${recipe}` : "New workflow");
  const header = pageHeader({
    eyebrow: recipe ? "Workflow" : null,
    title: recipe ? `New revision of ${recipe}` : "New workflow",
    back: recipe ? { href: href.recipe(recipe), label: recipe } : { href: "#/workflows", label: "Workflows" },
    subtitle: "Check the plan the workflow compiles to, then publish it with fixtures that show what it does. Neither step calls a tool.",
  });
  if (!ctx.can("publish")) {
    root.append(header, callout("warning", "Publishing needs the publish permission", h("p", null, "Ask an administrator of this workspace.")));
    return;
  }

  const keyFor = (name, copied = "") => [ctx.status.workspace, ctx.status.actor, name ?? "", copied].join("\n");
  const key = keyFor(recipe, from ?? "");

  async function load() {
    replace(root, header, loading());
    try {
      // A new revision builds on the head, whichever one it copies.
      const history = recipe ? await api.history(recipe, { signal: ctx.signal }) : [];
      const head = history[0]?.revision ?? "new";
      let draft = drafts.get(key);
      // Nothing is lost by reading an unchanged draft again once the head moves.
      if (draft && draft.base !== head && contents(draft) === draft.loaded) draft = undefined;
      if (!draft) {
        draft = { source: "", defaults: "", fixtures: [], pins: "keep", base: head };
        if (head !== "new") {
          const record = await api.revisionText(recipe, from ?? head, { signal: ctx.signal });
          draft.source = record.source;
          draft.defaults = record.defaultsText && record.defaultsText !== "{}" ? record.defaultsText : "";
          draft.fixtures = Object.entries(record.fixtureTexts ?? {}).map(([name, text]) => ({ name, text }));
        }
        draft.loaded = contents(draft);
      }
      if (!ctx.alive()) return;
      drafts.set(key, draft);
      editor(draft, head);
    } catch (error) {
      if (ctx.alive()) replace(root, header, errorCallout(error, { retry: load }));
    }
  }

  function editor(draft, head) {
    let checked = null;
    let checking = false;
    let accepted = false;
    // Counts edits, so a reply for text that has since changed is never shown.
    let edits = 0;

    const source = h("textarea", { class: "input mono code-editor", rows: 22, spellcheck: "false", placeholder: EXAMPLE, "aria-label": "Workflow source" });
    source.value = draft.source;
    const defaults = h("textarea", { class: "input mono", rows: 5, spellcheck: "false", "aria-label": "Input defaults JSON", placeholder: '{ "limit": 300 }' });
    defaults.value = draft.defaults ?? "";
    const pins = h("select", { class: "select" }, PIN_MODES.map(([value, label]) => h("option", { value }, label)));
    pins.value = draft.pins;
    const review = h("div", { "aria-live": "polite" });
    const fixtureList = h("div", { class: "fixture-editors" });
    const fixtureNote = h("div", { "aria-live": "polite" });
    const outcome = h("div", { "aria-live": "polite" });
    const notice = h("div", { "aria-live": "polite" });
    const pinsField = h("div", { class: "field" }, h("label", { class: "label", for: (pins.id = uid("pins")) }, "Tool versions and policies"), pins);
    const catalogHint = h("p", { class: "hint" }, "Look up tools and their arguments in the ", h("a", { href: "#/catalog" }, "catalog"), ". Each connection's name is its alias.");
    const check = button("Check workflow", { kind: "primary", onClick: runCheck });
    const publishButton = button("Publish revision", { kind: "primary", iconName: "commit", onClick: publish, disabled: true });
    const addStarting = button("Add a starting fixture", { onClick: addFixture, disabled: true });

    function ready() {
      publishButton.disabled = !checked || (checked.pinChanges.length > 0 && !accepted);
      addStarting.disabled = !checked;
    }

    function changed() {
      edits += 1;
      draft.source = source.value;
      draft.defaults = defaults.value;
      draft.pins = pins.value;
      if (checked || checking) replace(review, callout("info", "The workflow changed", h("p", null, "Check it again before publishing.")));
      checked = null;
      checking = false;
      accepted = false;
      replace(outcome);
      ready();
    }
    source.addEventListener("input", changed);
    defaults.addEventListener("input", changed);
    pins.addEventListener("change", changed);

    // Which fields a new recipe or a new revision of one takes.
    function showBase() {
      pinsField.hidden = draft.base === "new";
      catalogHint.hidden = !pinsField.hidden;
    }

    function buildOn(revision) {
      draft.base = revision;
      showBase();
      replace(notice);
    }

    const revisionLink = (revision, text) => (revision === "new" ? text : h("a", { href: href.revision(recipe, revision) }, text));

    function headMoved() {
      return callout(
        "warning",
        "The workflow's head changed since you started this draft",
        h("p", null, "Your text is unchanged and still builds on ", revisionLink(draft.base, "what you started from"), ". Compare it with ", revisionLink(head, "the new head"), " before building on that."),
        button("Build on the new head", {
          size: "sm",
          onClick: () => {
            changed();
            buildOn(head);
          },
        }),
      );
    }

    async function discardDraft() {
      if (contents(draft) !== draft.loaded) {
        const confirmed = await confirmDialog({
          title: "Discard this draft?",
          body: h("p", null, "Its unpublished workflow text and fixtures are lost."),
          confirmLabel: "Discard",
          tone: "danger",
        });
        if (!confirmed || !ctx.alive()) return;
      }
      drafts.delete(key);
      load();
    }

    async function runCheck() {
      if (!source.value.trim()) {
        replace(review, callout("danger", "Write or paste a workflow first"));
        return;
      }
      changed();
      const call = edits;
      checking = true;
      check.disabled = true;
      replace(review, spinner("Checking"));
      const { base } = draft;
      const body = { source: source.value, base };
      if (defaults.value.trim()) body.defaults = defaults.value;
      if (base !== "new" && pins.value === "policies") body.refreshPolicies = true;
      if (base !== "new" && pins.value === "all") body.refresh = ["*"];
      try {
        const result = await api.resolve(body, { recipe, signal: ctx.signal });
        if (!ctx.alive() || call !== edits) return;
        // Publication names the base that the plan was checked against.
        checked = { ...result, base };
        replace(review, planCards(checked));
      } catch (error) {
        if (ctx.alive() && call === edits) replace(review, problem(error));
      } finally {
        if (call === edits) checking = false;
        check.disabled = false;
        ready();
      }
    }

    // Why the server refused the recipe, with where in the source when it says.
    function problem(error) {
      if (error.code === "STALE_BASE") return staleBase(error.details?.currentRevision);
      const { title, hint } = describe(error.code);
      const details = error.details ?? {};
      const shown = details.hint ?? hint;
      const line = details.source?.line;
      const rest = Object.entries(details).filter(([name, value]) => !["hint", "severity"].includes(name) && value !== null && typeof value !== "object");
      return callout(
        "danger",
        title,
        line ? h("p", null, `Line ${line}: `, h("code", null, source.value.split("\n")[line - 1]?.trim() ?? "")) : null,
        shown ? h("p", null, shown) : null,
        h("p", { class: "callout-meta" }, h("code", null, error.code), rest.map(([name, value]) => h("span", { class: "callout-detail" }, `${name}: `, h("code", null, String(value))))),
      );
    }

    function staleBase(current) {
      if (recipe) {
        return callout(
          "warning",
          "Someone published a newer revision",
          h("p", null, "Your text is unchanged. Compare it with ", revisionLink(current, "the new head"), ", then check again to build on it."),
          button("Build on the new head", {
            size: "sm",
            onClick: () => {
              buildOn(current);
              runCheck();
            },
          }),
        );
      }
      const name = /\bname\s*=\s*["']([a-z0-9][a-z0-9-]*)["']/.exec(source.value)?.[1];
      return callout(
        "warning",
        "A workflow with this name already exists",
        h("p", null, "Change the name in compile(...), or publish this as a new revision of it."),
        name ? button(`Continue as a revision of ${name}`, { size: "sm", onClick: () => continueAs(name, current) }) : null,
      );
    }

    async function continueAs(name, head) {
      const other = drafts.get(keyFor(name));
      if (other && contents(other) !== other.loaded) {
        const confirmed = await confirmDialog({
          title: `Replace your draft of ${name}?`,
          body: h("p", null, "This tab holds an unpublished revision of it. Continuing replaces that draft with this text."),
          confirmLabel: "Replace draft",
          tone: "danger",
        });
        if (!confirmed || !ctx.alive()) return;
      }
      // It builds on the head that the refusal named. Never read again by itself.
      drafts.set(keyFor(name), { ...draft, base: head, loaded: "" });
      drafts.delete(key);
      location.hash = href.publish(name);
    }

    function planCards(result) {
      const { lock, pinChanges, base } = result;
      const plan = lock.plan;
      const notes = lock.diagnostics ?? [];
      const accept = h("input", { type: "checkbox", id: uid("accept"), class: "checkbox" });
      accept.addEventListener("change", () => {
        accepted = accept.checked;
        ready();
      });
      return [
        card({
          title: "Plan",
          subtitle: "What this workflow compiles to against the workspace's connections and tools.",
          body: [
            kv([
              ["Workflow", h("code", null, lock.recipe)],
              ["Builds on", base === "new" ? h("span", { class: "muted" }, "Nothing, this creates the workflow") : idValue(base, { href: href.revision(lock.recipe, base) })],
              ["Plan digest", idValue(result.planDigest, { length: 16 })],
              ["Write steps", writeSetChips(writeSet(plan))],
            ]),
            notes.length ? callout("info", "Compiler notes", h("ul", { class: "plain-list" }, notes.map((note) => h("li", null, diagnosticLine(note), describe(note.code).hint ? h("p", { class: "hint" }, describe(note.code).hint) : null)))) : null,
            h("h3", { class: "section-title" }, "Inputs"),
            schemaTable(plan.inputs, { empty: "This workflow takes no inputs." }),
            Object.keys(plan.defaults ?? {}).length ? [h("h3", { class: "section-title" }, "Input defaults"), h("pre", { class: "mono" }, draft.defaults)] : null,
            Object.keys(plan.triggers ?? {}).length
              ? [h("h3", { class: "section-title" }, "Trigger declarations"), jsonView(plan.triggers),
                  h("p", { class: "hint" }, "Publishing leaves live triggers unchanged. Activate or promote them from the revision's Triggers tab.")]
              : null,
            h("h3", { class: "section-title" }, "Route"),
            routeFlow(plan),
          ],
        }),
        pinChanges.length
          ? card({
              title: base === "new" ? "Pins" : "Pins that change",
              subtitle: "Every run of the revision calls exactly these connections, tool versions and policies.",
              body: [
                table({
                  caption: "Pins",
                  columns: [
                    { label: "Step", render: (row) => h("code", null, row.step) },
                    ...(base === "new" ? [] : [{ label: "Before", render: (row) => pinText(row.before, lock) }]),
                    { label: base === "new" ? "Pin" : "After", render: (row) => pinText(row.after, lock) },
                  ],
                  rows: pinChanges,
                }),
                h("label", { class: "checkbox-line", for: accept.id }, accept, h("span", null, "I accept these pins")),
              ],
            })
          : null,
      ];
    }

    function pinText(pin, lock) {
      if (!pin) return h("span", { class: "muted" }, "—");
      const connection = lock.connections?.[pin.connectionId];
      return h(
        "span",
        { class: "cell-stack" },
        h("span", null, h("code", null, pin.connection), connection?.package ? [" · ", connection.package] : null, pin.version ? [" ", h("span", { class: "muted" }, `v${pin.version}`)] : null),
        pin.connectionId ? h("span", { class: "muted mono", title: pin.connectionId }, shortId(pin.connectionId)) : null,
        pin.policyVersion ? h("span", { class: "muted" }, "policy ", h("code", { title: pin.policyVersion }, shortId(pin.policyVersion))) : null,
      );
    }

    function renderFixtures() {
      replace(
        fixtureList,
        draft.fixtures.length
          ? draft.fixtures.map(fixtureEditor)
          : h("p", { class: "muted" }, "No fixtures yet. Check the workflow, then add a starting fixture and correct it."),
      );
    }

    function fixtureEditor(fixture) {
      const name = h("input", { class: "input mono", value: fixture.name, spellcheck: "false", "aria-label": "Fixture file name" });
      const text = h("textarea", { class: "input mono code-editor", rows: 14, spellcheck: "false", "aria-label": `Fixture ${fixture.name}` });
      text.value = fixture.text;
      name.addEventListener("input", () => {
        fixture.name = name.value;
      });
      text.addEventListener("input", () => {
        fixture.text = text.value;
      });
      return h(
        "div",
        { class: "fixture-editor" },
        h(
          "div",
          { class: "fixture-bar" },
          name,
          button("Remove", {
            size: "sm",
            onClick: () => {
              draft.fixtures.splice(draft.fixtures.indexOf(fixture), 1);
              renderFixtures();
            },
          }),
        ),
        text,
      );
    }

    // Adds a fixture, replacing one of the same name.
    function keep(name, text) {
      const found = draft.fixtures.find((fixture) => fixture.name === name);
      if (found) found.text = text;
      else draft.fixtures.push({ name, text });
    }

    function addFixture() {
      const taken = new Set(draft.fixtures.map((fixture) => fixture.name));
      let name = "success.json";
      for (let number = 2; taken.has(name); number += 1) name = `fixture-${number}.json`;
      keep(name, JSON.stringify(fixtureSkeleton(checked.lock), null, 2));
      renderFixtures();
      // A starting fixture is read and written by this page, which drops a
      // trailing .0 from a number.
      replace(
        fixtureNote,
        /[:,[]-?\d+\.0[,}\]]/.test(checked.lockText)
          ? callout("warning", "This workflow has a decimal such as 1.0", h("p", null, "A starting fixture writes it as 1, which doesn't match. Put the .0 back where a fixture asserts it."))
          : callout("info", "Read every value before publishing", h("p", null, "The sample values are placeholders. Change them to what each call should really receive and return.")),
      );
    }

    function fileButton(label, accept, multiple, take) {
      const input = h("input", { type: "file", accept, multiple, hidden: true });
      input.addEventListener("change", async () => {
        const files = await Promise.all([...input.files].map(async (file) => ({ name: file.name, text: await file.text() })));
        input.value = "";
        if (ctx.alive() && files.length) take(files);
      });
      return [button(label, { onClick: () => input.click() }), input];
    }

    // What is wrong with the fixtures before they are sent, or null.
    function fixtureProblem() {
      if (!draft.fixtures.length) return "Publication needs at least one fixture that succeeds.";
      const names = new Set();
      for (const { name, text } of draft.fixtures) {
        if (!/^[a-zA-Z0-9_.-]+\.json$/.test(name)) return `Name each fixture like success.json, not “${name}”.`;
        if (names.has(name)) return `Two fixtures are named ${name}.`;
        names.add(name);
        try {
          JSON.parse(text);
        } catch (error) {
          return `${name} isn't valid JSON: ${error.message}`;
        }
      }
      return null;
    }

    async function publish() {
      const wrong = fixtureProblem();
      if (wrong) {
        replace(outcome, callout("danger", wrong));
        return;
      }
      const call = edits;
      const result = checked;
      const sent = contents(draft);
      const fixtures = Object.fromEntries(draft.fixtures.map(({ name, text }) => [name, text]));
      publishButton.disabled = true;
      replace(outcome, spinner("Publishing"));
      try {
        const published = await api.publish(
          result.lock.recipe,
          {
            source: source.value,
            base: result.base,
            // Sent as the text the server signed, and as typed, so that no
            // number changes on the way.
            lock: result.lockText,
            accepted: accepted ? result.planDigest : null,
            fixtures,
            planDigest: result.planDigest,
          },
          { signal: ctx.signal },
        );
        // What was sent is published now. A draft that holds more than that,
        // or that the user may have come back to, is kept on the new revision.
        const more = contents(draft) !== sent;
        if (!more && ctx.alive()) {
          drafts.delete(key);
        } else {
          draft.base = published.revision;
          draft.loaded = sent;
          // Where "New revision" looks for it, unless that would replace work.
          const next = keyFor(published.recipe);
          const other = drafts.get(next);
          if (next !== key && (!other || contents(other) === other.loaded)) {
            drafts.delete(key);
            drafts.set(next, draft);
          }
        }
        if (!ctx.alive()) return;
        toast(`Published ${shortId(published.revision)}${more ? ". Your later edits are kept as a draft" : ""}`, "success");
        location.hash = href.revision(published.recipe, published.revision);
      } catch (error) {
        if (!ctx.alive() || call !== edits) return;
        ready();
        if (error.code === "PUBLICATION_FIXTURES_FAILED") replace(outcome, fixtureResults(result.lock, fixtures, error.details?.fixtures ?? []));
        else replace(outcome, problem(error));
      }
    }

    function fixtureResults(lock, fixtures, results) {
      const passing = results.filter((item) => item.ok && item.workflowOutcome === "succeeded");
      const reached = new Set(passing.flatMap((item) => item.observedCalls).map((key) =>
        key.startsWith("[") ? JSON.parse(key).filter((part) => typeof part === "string").join("/") : key));
      const missed = writeSet(lock.plan).filter((step) => !reached.has(writePath(step)));
      return callout(
        "danger",
        "Nothing was published: the fixtures didn't pass",
        !passing.length ? h("p", null, "At least one fixture must succeed.") : missed.length ? h("p", null, "No successful fixture reaches the write step ", missed.map((step) => chip(step)), ".") : null,
        h(
          "ul",
          { class: "plain-list" },
          results.map((item) =>
            h(
              "li",
              null,
              h("p", null, h("strong", { class: "mono" }, item.file), " ", badge(item.ok ? "passed" : "failed", item.ok ? "success" : "danger")),
              item.ok ? null : fixtureFailure(lock, fixtures, item),
            ),
          ),
        ),
      );
    }

    function fixtureFailure(lock, fixtures, item) {
      // As it was sent: the editor may hold something else by now.
      const fixture = JSON.parse(fixtures[item.file] ?? "null");
      const shown = (title, value) => (value === undefined ? null : [h("p", { class: "hint" }, title), jsonView(value, { label: title })]);
      // A failed assertion is both the workflow's failure and the fixture's.
      const found = new Map([...item.workflowDiagnostics, ...item.diagnostics].map((each) => [JSON.stringify(each), each]));
      return [...found.values()].map((problemFound) => {
        const step = /^\/steps\/([^/]+)\//.exec(problemFound.path ?? "")?.[1];
        const planned = step && lock.plan.steps[step];
        return h(
          "div",
          null,
          diagnosticLine(problemFound),
          problemFound.code === "FIXTURE_ASSERTION" && planned
            ? problemFound.path.endsWith("/expectTarget")
              ? shown("This plan calls", targetFor(lock, step))
              : problemFound.path.endsWith("/expectArgs")
                ? shown("This plan would send", plannedArgs(lock, step, fixture))
                : h("p", { class: "hint" }, "Each step needs expectTarget, expectArgs and returns.")
            : null,
          problemFound.code === "FIXTURE_OUTPUT_MISMATCH" ? shown("This plan would output", plannedOutputs(lock, fixture)) : null,
        );
      });
    }

    replace(
      root,
      header,
      card({
        title: "Workflow",
        body: h(
          "div",
          { class: "input-form input-form-wide" },
          notice,
          source,
          h("div", { class: "field" }, h("label", { class: "label", for: (defaults.id = uid("defaults")) }, "Input defaults (optional JSON)"), defaults, h("p", { class: "hint" }, "Top-level values are validated against the workflow's input declarations and saved with this revision.")),
          catalogHint,
          pinsField,
          h(
            "div",
            { class: "form-actions" },
            check,
            fileButton("Open a file", ".py,text/x-python,text/plain", false, ([file]) => {
              source.value = file.text;
              changed();
            }),
            button("Discard draft", { onClick: discardDraft }),
          ),
          review,
        ),
      }),
      card({
        title: "Fixtures",
        subtitle: "Publication runs each against the plan without calling a server. A fixture asserts every call's target and arguments, supplies its result and states the output. Successful ones must reach every write step.",
        body: h(
          "div",
          { class: "input-form input-form-wide" },
          fixtureList,
          fixtureNote,
          h(
            "div",
            { class: "form-actions" },
            addStarting,
            fileButton("Open files", ".json,application/json", true, (files) => {
              for (const file of files) keep(file.name, file.text);
              renderFixtures();
            }),
          ),
        ),
      }),
      card({ body: h("div", { class: "input-form input-form-wide" }, outcome, h("div", { class: "form-actions" }, publishButton)) }),
    );
    showBase();
    if (draft.base !== head) replace(notice, headMoved());
    renderFixtures();
  }

  load();
}
