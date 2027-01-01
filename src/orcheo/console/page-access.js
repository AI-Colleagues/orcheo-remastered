import { api, clearToken, sessionIdentity, setToken } from "./api.js";
import { PERMISSIONS } from "./messages.js";
import {
  button, callout, card, chip, confirmDialog, copyButton, errorCallout, h,
  kv, replace, spinner, table, timeAgo, toast, uid,
} from "./ui.js";

export function mountAccess(root, ctx, refresh, loadAudit) {
  const notice = h("div", { "aria-live": "polite" });
  const directory = h("div");
  let busy = false;
  replace(root, notice, directory);
  const options = () => ({ signal: ctx.signal });

  async function load() {
    try {
      const [grants, keys] = await Promise.all([api.grants(options()), api.apiKeys(options())]);
      if (!ctx.alive()) return;
      const form = h("div");
      const open = (element) => {
        replace(form, element);
        form.scrollIntoView({ block: "nearest" });
      };
      const people = grants.grants.filter((g) => g.kind === "user");
      const services = grants.grants.filter((g) => g.kind === "service");
      const actors = grants.grants;
      const actorCard = (title, rows, kind) => card({
        title,
        subtitle: kind === "user" ? "People who can sign in to this workspace." :
          "Identities for scripts and integrations that can own API keys.",
        actions: button(kind === "user" ? "Add user" : "Add service account", {
          size: "sm", onClick: () => open(actorForm(null, kind, actors, grants.signIn, () => replace(form))),
        }),
        body: table({
          caption: title, empty: h("p", { class: "muted" }, "No entries yet."),
          columns: [
            { label: "Name", render: (r) => h("code", null, r.actor) },
            ...(kind === "user" ? [{ label: "Email", render: (r) => r.email || "None" }] : []),
            { label: "Permissions", render: (r) => r.permissions.length ? r.permissions.map((p) => chip(p)) : "None" },
            { label: "Actions", render: (r) => button("Edit", {
              size: "sm", onClick: () => open(actorForm(r, kind, actors, grants.signIn, () => replace(form))),
            }) },
          ], rows,
        }),
      });
      replace(directory,
        actorCard("Users", people, "user"),
        actorCard("Service accounts", services, "service"),
        card({
          title: "API keys",
          subtitle: "Each key belongs to an actor and can use only its owner's permissions.",
          actions: button("Create API key", {
            size: "sm", iconName: "key", onClick: () => open(keyForm(actors, () => replace(form))),
          }),
          body: table({
            caption: "API keys", empty: h("p", { class: "muted" }, "No API keys."),
            columns: [
              { label: "Name", render: (r) => h("strong", null, r.name) },
              { label: "Owner", render: (r) => h("code", null, r.actor) },
              { label: "Permissions", render: (r) => r.permissions.length ? r.permissions.map((p) => chip(p)) : "None" },
              { label: "Created", render: (r) => timeAgo(r.created) },
              { label: "Last used", render: (r) => r.lastUsed ? timeAgo(r.lastUsed) : "Never" },
              { label: "Status", render: (r) => r.revoked ? "Revoked" : r.current ? "Current key" : "Active" },
              { label: "Actions", render: (r) => r.revoked ? null : [
                button("Rotate", { size: "sm", onClick: () => changeKey(r, false) }),
                button("Revoke", { size: "sm", onClick: () => changeKey(r, true) }),
              ] },
            ], rows: keys.keys,
          }),
        }), form);
    } catch (error) {
      if (ctx.alive()) replace(directory, card({ title: "Access", body: errorCallout(error, { retry: load }) }));
    }
  }

  function showKey(name, token) {
    replace(notice, callout("warning", "Copy the API key for " + name + " now",
      h("p", null, "Orcheo shows this key only once. Store it securely before closing this message."),
      kv([["API key", h("span", { class: "id-value" }, h("code", { class: "secret" }, token), copyButton(token, "Copy API key"))]]),
      button("I've stored it", { size: "sm", onClick: () => replace(notice) })));
    notice.scrollIntoView({ block: "nearest" });
  }

  async function saved() {
    await load();
    if (ctx.alive()) loadAudit();
  }

  function permissionBoxes(selected, allowed = Object.keys(PERMISSIONS)) {
    const boxes = Object.entries(PERMISSIONS).map(([name, description]) => {
      const box = h("input", { type: "checkbox", id: uid(name), class: "checkbox",
        checked: selected.includes(name), disabled: !allowed.includes(name) });
      return { name, box, element: h("label", { class: "checkbox-line", for: box.id }, box,
        h("span", null, h("code", null, name), " ", h("span", { class: "muted" }, description))) };
    });
    return { boxes, element: h("fieldset", { class: "permission-set" },
      h("legend", { class: "label" }, "Permissions"), boxes.map((b) => b.element)) };
  }

  function actorForm(row, kind, actors, signIn, close) {
    const name = h("input", { class: "input mono", value: row?.actor ?? "", readOnly: Boolean(row), autocomplete: "off" });
    const email = h("input", { class: "input", type: "email", value: row?.email ?? "", autocomplete: "off" });
    const permissions = permissionBoxes(row?.permissions ?? ["read"]);
    const feedback = h("div");
    const save = button("Save", { type: "submit", kind: "primary" });
    return h("form", { class: "input-form grant-form", on: { submit: async (event) => {
      event.preventDefault();
      const actor = name.value.trim();
      const address = kind === "user" ? email.value.trim().toLowerCase() : null;
      const selected = permissions.boxes.filter((b) => b.box.checked).map((b) => b.name);
      if (!actor || (!row && actors.some((a) => a.actor === actor)) || (kind === "user" && !address)) {
        replace(feedback, callout("danger", "Enter a unique name and, for a user, an email address."));
        return;
      }
      if (address && signIn?.domains?.length && !signIn.domains.includes(address.split("@").at(-1))) {
        replace(feedback, callout("danger", "Use an address at " + signIn.domains.join(", ") + "."));
        return;
      }
      if (row && actor === ctx.status.actor && (address !== (row.email ?? null) ||
          (row.permissions.includes("administer") && !selected.includes("administer")))) {
        if (!await confirmDialog({ title: "Change your own access?",
          body: h("p", null, "Changing your address ends your sign-ins. Removing administer access prevents you from managing this workspace."),
          confirmLabel: "Change access", tone: "danger" }) || !ctx.alive()) return;
      }
      save.disabled = true;
      try {
        const latest = (await api.grants(options())).grants.find((a) => a.actor === actor);
        const state = (a) => JSON.stringify(a ? [a.email, [...a.permissions].sort(), a.kind] : null);
        if (state(latest) !== state(row ?? undefined)) {
          replace(feedback, callout("warning", "Access changed. Refresh and reopen this form."));
          return;
        }
        await api.changeGrant({ actor, kind, email: address, permissions: selected }, options());
        if (!ctx.alive()) return;
        toast(row ? "Access changed" : "Account added", "success");
        if (actor === ctx.status.actor) await refresh();
        else await saved();
      } catch (error) {
        if (ctx.alive()) replace(feedback, errorCallout(error));
      } finally { save.disabled = false; }
    } } },
      h("h3", { class: "section-title" }, row ? "Edit " + row.actor : kind === "user" ? "Add user" : "Add service account"),
      h("label", { class: "field" }, "Name", name),
      kind === "user" ? h("label", { class: "field" }, "Email", email) : null,
      kind === "user" && signIn && !signIn.email ? callout("warning", "Email sign-in is not configured on this server.") : null,
      permissions.element, feedback,
      h("div", { class: "form-actions" }, save, button("Cancel", { onClick: close })));
  }

  function keyForm(actors, close) {
    if (!actors.length) return callout("warning", "Add a user or service account first.");
    const owner = h("select", { class: "input" }, actors.map((a) =>
      h("option", { value: a.actor }, a.actor + (a.kind === "service" ? " (service account)" : ""))));
    const name = h("input", { class: "input", required: true, maxLength: 100, autocomplete: "off" });
    const scopes = h("div");
    let permissions;
    function updateScopes() {
      const actor = actors.find((a) => a.actor === owner.value) ?? actors[0];
      permissions = permissionBoxes(["read"], actor.permissions);
      for (const b of permissions.boxes) if (b.box.disabled) b.box.checked = false;
      replace(scopes, permissions.element);
    }
    owner.addEventListener("change", updateScopes);
    updateScopes();
    const feedback = h("div");
    const save = button("Create API key", { type: "submit", kind: "primary" });
    return h("form", { class: "input-form grant-form", on: { submit: async (event) => {
      event.preventDefault();
      const selected = permissions.boxes.filter((b) => b.box.checked && !b.box.disabled).map((b) => b.name);
      if (!name.value.trim() || !selected.length) {
        replace(feedback, callout("danger", "Enter a key name and select at least one permission."));
        return;
      }
      save.disabled = true;
      try {
        const result = await api.createApiKey({ actor: owner.value, name: name.value.trim(), permissions: selected }, options());
        if (!ctx.alive()) return;
        showKey(result.name, result.token);
        await saved();
      } catch (error) {
        if (ctx.alive()) replace(feedback, errorCallout(error));
      } finally { save.disabled = false; }
    } } }, h("h3", { class: "section-title" }, "Create API key"),
      h("label", { class: "field" }, "Owner", owner), h("label", { class: "field" }, "Key name", name),
      scopes, feedback, h("div", { class: "form-actions" }, save, button("Cancel", { onClick: close })));
  }

  async function changeKey(row, revoke) {
    const action = revoke ? "Revoke" : "Rotate";
    if (!await confirmDialog({ title: action + " " + row.name + "?",
      body: h("p", null, "The current key and agent sessions approved with it stop working immediately.",
        row.current ? " This console is using the key." : ""),
      confirmLabel: action + " API key", tone: "danger" }) || !ctx.alive() || busy) return;
    busy = true;
    const identity = sessionIdentity();
    try {
      // Rotation revokes the old key immediately. Keep the request alive
      // across navigation so the replacement can be saved.
      const result = await (revoke ? api.revokeApiKey(row.id, options()) : api.rotateApiKey(row.id, {}));
      if (result.token) {
        if (sessionIdentity() !== identity) return;
        if (row.current) setToken(result.token);
        if (!ctx.alive()) {
          await confirmDialog({ title: "Copy the replacement API key",
            body: h("div", null, h("p", null, "Store this key securely before closing."),
              h("code", { class: "secret" }, result.token), copyButton(result.token, "Copy API key")),
            confirmLabel: "I've stored it" });
          return;
        }
        showKey(row.name, result.token);
      } else {
        if (!ctx.alive()) return;
        toast("API key revoked", "success");
        if (row.current) { clearToken(); await refresh(); return; }
      }
      await saved();
    } catch (error) {
      if (ctx.alive()) replace(notice, errorCallout(error));
    } finally { busy = false; }
  }
  return load;
}
