"""What the console's pages keep and send, run in node with the API stood in
for: an unpublished recipe, a check in flight, and forms filled from settings
that someone else has changed since."""

import json

from console_page import needs_node, run_page

pytestmark = needs_node

# A recipe whose head another person can move, and a server that refuses a
# publication or a check built on any other revision, as the service does.
PUBLISH = """
const sources = { rev_1: "# r1\\n" };
let head = "rev_1";
let revisions = 1;
const sent = { resolve: [], publish: [] };
const stale = () => new ApiError("STALE_BASE", { details: { currentRevision: head } });
const plan = { inputs: {}, route: [], steps: {}, output: {} };
const moveHead = (source) => {
  head = `rev_${++revisions}`;
  sources[head] = source;
  return head;
};
api.history = async () => (head === "new" ? [] : [{ revision: head }]);
api.revisionText = async (recipe, revision) => ({ source: sources[revision], fixtureTexts: { "success.json": "{}" } });
api.resolve = async (body) => {
  sent.resolve.push(body.base);
  if (body.base !== head) throw stale();
  return { lock: { recipe: "notes", plan }, lockText: "{}", planDigest: "digest", pinChanges: [] };
};
api.publish = async (recipe, body) => {
  sent.publish.push({ base: body.base, source: body.source });
  if (body.base !== head) throw stale();
  return { recipe, revision: moveHead(body.source) };
};
const publishPage = await import("./console/page-publish.js");
const open = async (recipe = "notes") => {
  const leave = dom.mount(publishPage, { params: recipe ? { recipe } : {} });
  await dom.settle();
  return leave;
};
const source = () => dom.one((node) => node.getAttribute("aria-label") === "Workflow source", "recipe source");
const edit = (value) => dom.type(source(), value);
const publishDisabled = () => dom.buttons("Publish revision")[0].disabled;
const spinners = () => dom.all((node) => node.className === "spinner").length;
"""


def publish_page(tmp_path, scenario):
    return run_page(tmp_path, PUBLISH + scenario)


def test_publish_without_fixtures(tmp_path):
    result = publish_page(
        tmp_path,
        """
        head = "new";
        const answer = api.publish;
        let fixtures;
        api.publish = async (recipe, body) => {
          fixtures = body.fixtures;
          return answer(recipe, body);
        };
        await open(null);
        edit("# new workflow\\n");
        await dom.press("Check workflow");
        await dom.press("Publish revision");
        report({ fixtures, published: sent.publish.length });
        """,
    )
    assert result == {"fixtures": {}, "published": 1}


def test_an_unchanged_draft_is_read_again_once_the_head_moves(tmp_path):
    result = publish_page(
        tmp_path,
        """
        (await open())();
        moveHead("# r2, by someone else\\n");
        await open();
        const shown = source().value;
        edit(shown + "# mine\\n");
        await dom.press("Check workflow");
        await dom.press("Publish revision");
        report({ shown, sent });
        """,
    )
    assert result["shown"] == "# r2, by someone else\n"
    assert result["sent"]["publish"] == [
        {"base": "rev_2", "source": "# r2, by someone else\n# mine\n"}
    ]


def test_an_edited_draft_keeps_the_revision_it_was_built_on(tmp_path):
    result = publish_page(
        tmp_path,
        """
        let leave = await open();
        edit("# r1, edited\\n");
        leave();
        moveHead("# r2, by someone else\\n");
        await open();
        const shown = source().value;
        const warned = dom.text().includes("head changed since you started");
        await dom.press("Check workflow");
        const refused = dom.text().includes("Someone published a newer revision");
        const blocked = publishDisabled();
        const checkedOn = [...sent.resolve];
        // Building on the new head is the user's decision.
        await dom.press("Build on the new head", dom.one((node) => node.className.includes("callout-warning") && node.textContent.includes("Someone published"), "refusal"));
        const warnedAfter = dom.text().includes("head changed since you started");
        await dom.press("Publish revision");
        report({ shown, warned, refused, blocked, checkedOn, warnedAfter, sent });
        """,
    )
    assert result["shown"] == "# r1, edited\n"
    assert result["warned"] and result["refused"] and result["blocked"]
    assert result["checkedOn"] == ["rev_1"]
    assert not result["warnedAfter"]
    assert result["sent"]["resolve"] == ["rev_1", "rev_2"]
    assert result["sent"]["publish"] == [{"base": "rev_2", "source": "# r1, edited\n"}]


def test_a_draft_can_be_discarded(tmp_path):
    result = publish_page(
        tmp_path,
        """
        await open();
        edit("# unwanted\\n");
        moveHead("# r2\\n");
        await dom.press("Discard draft");
        // Changes are lost only once confirmed.
        const dialog = () => dom.all((node) => node.tagName === "DIALOG");
        await dom.press("Cancel", dialog()[0]);
        const kept = source().value;
        await dom.press("Discard draft");
        await dom.press("Discard", dialog()[0]);
        const discarded = source().value;
        // An unchanged draft has nothing to lose, so nothing is asked.
        await dom.press("Discard draft");
        report({ kept, discarded, dialogs: dialog().length, warned: dom.text().includes("head changed since you started") });
        """,
    )
    assert result == {
        "kept": "# unwanted\n",
        "discarded": "# r2\n",
        "dialogs": 0,
        "warned": False,
    }


def test_an_edit_during_a_check_ends_the_checking_state(tmp_path):
    result = publish_page(
        tmp_path,
        """
        const answer = api.resolve;
        let release;
        api.resolve = async (body) => {
          await new Promise((resolve) => (release = resolve));
          return answer(body);
        };
        await open();
        await dom.press("Check workflow");
        const during = spinners();
        edit("# changed while it was checked\\n");
        const afterEdit = spinners();
        release();
        await dom.settle();
        report({ during, afterEdit, after: spinners(), says: dom.text().includes("The workflow changed"), blocked: publishDisabled() });
        """,
    )
    assert result == {
        "during": 1,
        "afterEdit": 0,
        "after": 0,
        "says": True,
        "blocked": True,
    }


def test_edits_made_while_publishing_are_not_lost(tmp_path):
    result = publish_page(
        tmp_path,
        """
        const answer = api.publish;
        let release;
        api.publish = async (recipe, body) => {
          await new Promise((resolve) => (release = resolve));
          return answer(recipe, body);
        };
        const leave = await open();
        edit("# published\\n");
        await dom.press("Check workflow");
        await dom.press("Publish revision");
        edit("# published\\n# and then some\\n");
        release();
        await dom.settle();
        leave();
        await open();
        report({ shown: source().value, warned: dom.text().includes("head changed since you started"), sent: sent.publish });
        """,
    )
    assert result["sent"] == [{"base": "rev_1", "source": "# published\n"}]
    assert result["shown"] == "# published\n# and then some\n"
    # The kept draft builds on the revision that was just published.
    assert not result["warned"]


def test_a_published_draft_is_not_offered_again(tmp_path):
    result = publish_page(
        tmp_path,
        """
        const leave = await open();
        edit("# published\\n");
        await dom.press("Check workflow");
        await dom.press("Publish revision");
        leave();
        moveHead("# r3\\n");
        await open();
        report({ shown: source().value });
        """,
    )
    assert result == {"shown": "# r3\n"}


def test_a_new_recipe_continued_as_a_revision_builds_on_the_head_it_was_told_of(tmp_path):
    result = publish_page(
        tmp_path,
        """
        const named = '# mine\\nworkflow = graph.compile(name="notes")\\n';
        const leave = await open(null);
        edit(named);
        await dom.press("Check workflow");
        await dom.press("Continue as a revision of notes");
        leave();
        await open();
        const shown = source().value;
        await dom.press("Check workflow");
        report({ shown: shown === named, sent: sent.resolve, warned: dom.text().includes("head changed since you started") });
        """,
    )
    assert result == {"shown": True, "sent": ["new", "rev_1"], "warned": False}


def test_continuing_as_a_revision_asks_before_replacing_another_draft(tmp_path):
    result = publish_page(
        tmp_path,
        """
        let leave = await open();
        edit("# an unpublished revision\\n");
        leave();
        leave = await open(null);
        edit('workflow = graph.compile(name="notes")\\n');
        await dom.press("Check workflow");
        await dom.press("Continue as a revision of notes");
        const asked = dom.all((node) => node.tagName === "DIALOG").length;
        await dom.press("Cancel", dom.all((node) => node.tagName === "DIALOG")[0]);
        leave();
        await open();
        report({ asked, shown: source().value });
        """,
    )
    assert result == {"asked": 1, "shown": "# an unpublished revision\n"}


def test_fixture_results_read_the_fixtures_that_were_sent(tmp_path):
    result = publish_page(
        tmp_path,
        """
        let refuse;
        api.publish = () => new Promise((_, reject) => (refuse = reject));
        await open();
        await dom.press("Check workflow");
        await dom.press("Publish revision");
        dom.type(dom.one((node) => node.getAttribute("aria-label") === "Fixture success.json", "fixture"), "{ unfinished");
        const failed = { file: "success.json", ok: false, workflowDiagnostics: [], diagnostics: [], observedCalls: [], workflowOutcome: "failed" };
        refuse(new ApiError("PUBLICATION_FIXTURES_FAILED", { details: { fixtures: [failed] } }));
        await dom.settle();
        report({ spinners: spinners(), shown: dom.text().includes("success.json failed") });
        """,
    )
    assert result == {"spinners": 0, "shown": True}


def test_later_edits_are_offered_under_the_published_recipe(tmp_path):
    result = publish_page(
        tmp_path,
        """
        head = "new";
        const answer = api.publish;
        let release;
        api.publish = async (recipe, body) => {
          await new Promise((resolve) => (release = resolve));
          return answer(recipe, body);
        };
        const leave = await open(null);
        edit("# first\\n");
        await dom.press("Check workflow");
        await dom.press("Add a starting fixture");
        await dom.press("Publish revision");
        edit("# first, continued\\n");
        // The reply arrives after the user has left the page.
        leave();
        release();
        await dom.settle();
        (await open(null))();
        const offeredAsNew = source().value.includes("continued");
        await open();
        report({ offeredAsNew, shown: source().value });
        """,
    )
    assert result == {"offeredAsNew": False, "shown": "# first, continued\n"}


def test_exact_json_is_sent_as_it_was_written(tmp_path):
    result = run_page(
        tmp_path,
        """
        const { encode, Exact } = await import("./console/api.js");
        const body = { a: new Exact(' {"/x": 1.0, "y": "1.0"} '), b: [new Exact("2.50e1"), "z"] };
        report({ sent: encode(body), elsewhere: JSON.stringify(body) });
        """,
    )
    assert result == {
        "sent": '{"a":{"/x": 1.0, "y": "1.0"},"b":[2.50e1,"z"]}',
        "elsewhere": '{"a":{"/x":1,"y":"1.0"},"b":[25,"z"]}',
    }


def test_run_inputs_are_sent_as_typed_and_offered_again(tmp_path):
    result = run_page(
        tmp_path,
        """
        const { encode } = await import("./console/api.js");
        setToken("test-grant");
        const properties = { ratio: { type: "number" }, options: { type: "object" } };
        const plan = { inputs: { properties }, route: [], steps: {}, output: {} };
        const sent = [];
        api.preview = async (recipe, revision, inputs) => {
          if (inputs) sent.push(encode(inputs));
          return { plan, calls: [], writeSet: [], approval: null, readiness: { executable: true } };
        };
        api.epoch = async () => ({ epoch: "epoch" });
        api.submit = async (body) => {
          sent.push(encode(body.inputs));
          return { id: "run_1" };
        };
        const launch = await import("./console/page-launch.js");
        const open = async (query) => {
          const leave = dom.mount(launch, { params: { recipe: "notes", revision: "rev_1" }, query });
          await dom.settle();
          return leave;
        };
        const leave = await open({});
        dom.type(dom.labelled("ratio"), "2.0");
        dom.type(dom.labelled("options"), '{"version": 1.0}');
        await dom.press("Review run");
        const shown = dom.one((node) => node.className === "json", "inputs preview").textContent;
        await dom.press("Submit run");
        leave();
        await open({ from: "run_1" });
        report({ sent, shown, again: [dom.labelled("ratio").value, dom.labelled("options").value] });
        """,
    )
    exact = '{"ratio":2.0,"options":{"version": 1.0}}'
    assert result["sent"] == [exact, exact]
    assert "2.0" in result["shown"] and "1.0" in result["shown"]
    assert result["again"] == ["2.0", '{"version": 1.0}']


def test_saving_tools_does_not_undo_a_change_made_meanwhile(tmp_path):
    result = run_page(
        tmp_path,
        """
        let disabled = [];
        const sent = [];
        const connection = () => ({ id: "conn_1", alias: "tracker", package: "tracker", kind: "remote", url: "https://mcp.example.com/mcp", auth: "none", signIn: null, enabled: true, snapshot: null, disabledTools: [...disabled] });
        const tools = ["create_issue", "get_issue"].map((tool) => ({ tool, title: "", summary: "", effect: "write", revisions: [], fingerprint: "f" }));
        api.connections = async () => [connection()];
        api.remoteTools = async () => ({ connection: connection(), tools: tools.map((t) => ({ ...t, disabled: disabled.includes(t.tool) })) });
        api.updateRemote = async (id, change) => {
          sent.push(change);
          return { blocked: [] };
        };
        dom.mount(await import("./console/page-connections.js"));
        await dom.settle();
        await dom.press("Tools");
        // Someone else turns a tool off while the table is open.
        disabled = ["create_issue"];
        await dom.press("Save enabled tools");
        const refused = dom.text().includes("changed since you opened them");
        const sentThen = sent.length;
        await dom.press("Save enabled tools");
        report({ refused, sentThen, sent });
        """,
    )
    assert result["refused"] and result["sentThen"] == 0
    assert result["sent"][-1] == {"disabledTools": ["create_issue"]}


def test_saving_access_does_not_restore_what_was_taken_away(tmp_path):
    result = run_page(
        tmp_path,
        """
        let grant = { actor: "sam", kind: "user", permissions: ["read", "execute"], email: "sam@example.com", token: false };
        const sent = [];
        api.grants = async () => ({ grants: [{ ...grant }], signIn: { email: true, domains: [] } });
        api.apiKeys = async () => ({ keys: [] });
        api.audit = async () => ({ events: [], next: null });
        api.agents = async () => ({ agents: [] });
        api.changeGrant = async (body) => (sent.push(body), {});
        dom.mount(await import("./console/page-workspace.js"));
        await dom.settle();
        await dom.press("Edit");
        // Someone else ends this person's access while the form is open.
        grant = { ...grant, permissions: [] };
        dom.one((node) => node.tagName === "FORM", "grant form").dispatch("submit");
        await dom.settle();
        const refused = dom.text().includes("Access changed. Refresh and reopen this form.");
        await dom.press("Cancel");
        report({ refused, sent, stillOpen: dom.all((node) => node.tagName === "FORM").length });
        """,
    )
    assert result == {"refused": True, "sent": [], "stillOpen": 0}


def test_create_api_key_opens_a_token_grant_form(tmp_path):
    result = run_page(
        tmp_path,
        """
        const sent = [];
        api.grants = async () => ({ grants: [{ actor: "integration", kind: "service", permissions: ["read"] }], signIn: { email: true, domains: [] } });
        api.apiKeys = async () => ({ keys: [] });
        api.audit = async () => ({ events: [], next: null });
        api.agents = async () => ({ agents: [] });
        api.createApiKey = async (body) => (sent.push(body), { name: body.name, token: "test-key" });
        dom.mount(await import("./console/page-workspace.js"));
        await dom.settle();
        await dom.press("Create API key");
        const form = dom.one((node) => node.tagName === "FORM", "token form");
        const name = dom.one((node) => node.tagName === "INPUT" && node.className.includes("input"), "key name");
        name.value = "integration key";
        form.dispatch("submit");
        await dom.settle();
        report(sent);
        """,
    )
    assert result == [{
        "actor": "integration", "permissions": ["read"], "name": "integration key",
    }]


def test_rotating_current_key_survives_leaving_the_page(tmp_path):
    result = run_page(tmp_path, """
        const { getToken } = await import("./console/api.js");
        setToken("old-key");
        api.grants = async () => ({ grants: [], signIn: {} });
        api.apiKeys = async () => ({ keys: [{
          id: "key", name: "Operator", actor: "operator", permissions: ["administer"],
          current: true, created: "2027-01-01T00:00:00Z",
        }] });
        let finish;
        api.rotateApiKey = () => new Promise((resolve) => { finish = resolve; });
        const leave = dom.mount(await import("./console/page-workspace.js"));
        await dom.settle();
        await dom.press("Rotate");
        await dom.press("Rotate API key");
        leave();
        finish({ token: "new-key" });
        await dom.settle();
        report({ token: getToken(), visible: dom.text().includes("Copy the replacement API key") });
    """)
    assert result == {"token": "new-key", "visible": True}


def test_the_built_in_server_is_listed_locally_and_cannot_be_removed(tmp_path):
    result = run_page(
        tmp_path,
        """
        const same = { enabled: true, policyVersion: "1", policy: {}, allowedTools: [] };
        api.connections = async () => [
          { ...same, id: "builtin_browser", alias: "browser", package: "browser", kind: "builtin" },
          { ...same, id: "conn_1", alias: "files", package: "filesystem" },
        ];
        dom.mount(await import("./console/page-connections.js"));
        await dom.settle();
        const menus = dom.all((node) => node.getAttribute("aria-label")?.startsWith("More actions for"));
        report({ shown: dom.text(), removes: dom.buttons("Remove").length, menus: menus.length });
        """,
    )
    shown = result["shown"]
    assert shown.index("Local servers") < shown.index("builtin_browser")
    assert shown.index("builtin_browser") < shown.index("conn_1")
    assert shown.count("builtin_browser") == 1 and result["removes"] == 0
    assert result["menus"] == 0


def test_a_check_says_why_the_browser_did_not_start(tmp_path):
    result = run_page(
        tmp_path,
        """
        api.grants = async () => ({ grants: [], signIn: { email: false, domains: [] } });
        api.audit = async () => ({ events: [], next: null });
        api.agents = async () => ({ agents: [] });
        api.runtimeCheck = async () => ({
          runtime: "0".repeat(64),
          blocked: ["rev_1"],
          checkedRevisions: ["rev_1"],
          contractTestsPassed: false,
          browser: "BROWSER_NOT_INSTALLED",
        });
        dom.mount(await import("./console/page-workspace.js"), { paused: true });
        await dom.settle();
        await dom.press("Run compatibility check");
        report({ shown: dom.text() });
        """,
    )
    assert "The browser isn't installed" in result["shown"]
    assert "BROWSER_NOT_INSTALLED" in result["shown"]


def test_run_defaults_can_be_overridden_and_reset(tmp_path):
    result = run_page(
        tmp_path,
        """
        const { encode } = await import("./console/api.js");
        const plan = {
          inputs: { properties: { owner: { type: "string" }, limit: { type: "integer" } }, required: [] },
          route: [], steps: {}, output: {},
        };
        const sent = [];
        api.preview = async (recipe, revision, inputs) => {
          if (inputs) sent.push(encode(inputs));
          return { plan, defaultTexts: { owner: '"acme"', limit: "300" },
            calls: [], writeSet: [], readiness: { executable: true } };
        };
        api.epoch = async () => ({ epoch: "epoch" });
        const launch = await import("./console/page-launch.js");
        dom.mount(launch, { params: { recipe: "notes", revision: "rev_1" } });
        await dom.settle();
        const initial = [dom.labelled("owner").value, dom.labelled("limit").value];
        dom.type(dom.labelled("owner"), "other");
        await dom.press("Review run");
        await dom.press("Reset to defaults");
        const reset = [dom.labelled("owner").value, dom.labelled("limit").value];
        await dom.press("Review again");
        report({ initial, reset, sent });
        """,
    )
    assert result["initial"] == ["acme", "300"]
    assert result["reset"] == ["acme", "300"]
    assert [json.loads(value) for value in result["sent"]] == [
        {"owner": "other", "limit": 300}, {"owner": "acme", "limit": 300},
    ]


def test_publish_preserves_and_checks_input_defaults(tmp_path):
    result = publish_page(
        tmp_path,
        """
        api.revisionText = async () => ({
          source: "# synthetic workflow", defaultsText: '{"limit": 1.0}',
          fixtureTexts: { "success.json": "{}" },
        });
        let defaults;
        api.resolve = async (body) => {
          defaults = body.defaults;
          return { lock: { recipe: "notes", plan }, lockText: "{}", planDigest: "digest", pinChanges: [] };
        };
        await open();
        const field = dom.labelled("Input defaults (optional JSON)");
        const initial = field.value;
        dom.type(field, '{"limit": 2.0}');
        await dom.press("Check workflow");
        report({ initial, defaults });
        """,
    )
    assert result == {"initial": '{"limit": 1.0}', "defaults": '{"limit": 2.0}'}


def test_run_preserves_exact_numeric_defaults(tmp_path):
    result = run_page(
        tmp_path,
        """
        const { encode } = await import("./console/api.js");
        const plan = {
          inputs: { properties: { large: { type: "integer" }, huge: { type: "integer" }, decimal: { type: "integer" },
            options: { type: "object" } }, required: [] }, route: [], steps: {}, output: {},
        };
        const sent = [];
        api.preview = async (recipe, revision, inputs) => {
          if (inputs) sent.push(encode(inputs));
          return { plan, defaultTexts: { large: "9007199254740993", huge: "9".repeat(400), decimal: "1.0",
            options: '{"nested":9007199254740993}' },
            calls: [], writeSet: [], readiness: { executable: true } };
        };
        api.epoch = async () => ({ epoch: "epoch" });
        dom.mount(await import("./console/page-launch.js"), { params: { recipe: "notes", revision: "rev_1" } });
        await dom.settle();
        const initial = [dom.labelled("large").value, dom.labelled("huge").value, dom.labelled("decimal").value];
        await dom.press("Review run");
        dom.type(dom.labelled("decimal"), "2");
        await dom.press("Review again");
        await dom.press("Reset to defaults");
        await dom.press("Review again");
        report({ initial, sent });
        """,
    )
    original = ('{"large":9007199254740993,"huge":' + "9" * 400
                + ',"decimal":1.0,"options":{"nested":9007199254740993}}')
    assert result["initial"] == ["9007199254740993", "9" * 400, "1.0"]
    assert result["sent"] == [original, original.replace('"decimal":1.0', '"decimal":2'), original]


def test_workspace_secret_remove_requires_confirmation_and_refreshes(tmp_path):
    result = run_page(tmp_path, """
      let secrets = [{ id: "secret_1", name: "sample", revoked: false }];
      const calls = [];
      let confirmed = false;
      globalThis.confirm = () => confirmed;
      api.secrets = async () => ({ secrets });
      api.grants = async () => ({ grants: [], signIn: { email: true, domains: [] } });
      api.audit = async () => ({ events: [], next: null });
      api.agents = async () => ({ agents: [] });
      api.removeSecret = async (id) => { calls.push(id); secrets = []; };
      dom.mount(await import("./console/page-workspace.js"));
      await dom.settle();
      await dom.press("Remove");
      const cancelled = calls.length === 0;
      confirmed = true;
      await dom.press("Remove");
      await dom.settle();
      report({ cancelled, calls, gone: !dom.text().includes("sample"), revoke: dom.buttons("Revoke").length });
    """)
    assert result == {"cancelled": True, "calls": ["secret_1"], "gone": True, "revoke": 0}


def test_local_secret_binding_reviews_impact_before_applying(tmp_path):
    result = run_page(tmp_path, """
      const calls = [];
      api.connections = async () => [{ id: "local", alias: "inference", package: "inference",
        enabled: true, policy: {}, allowedTools: [], policyVersion: "v1",
        secretBindable: true, secretId: null, secretMigrationRequired: true }];
      api.secrets = async () => ({ secrets: [{ id: "secret_1", name: "sample", revoked: false },
        { id: "secret_2", name: "revoked", revoked: true }] });
      api.bindConnectionSecret = async (id, body) => {
        calls.push({ id, body });
        return { blocked: [{ recipe: "notes", revision: "rev_123456", head: true }], impactDigest: "impact" };
      };
      dom.mount(await import("./console/page-connections.js"));
      await dom.settle();
      await dom.press("Bind secrets");
      const select = dom.one((n) => n.tagName === "SELECT", "secret select");
      const options = dom.all((n) => n.tagName === "OPTION", select).length;
      select.value = "secret_1";
      await dom.press("Review bindings");
      const warning = dom.text().includes("notes");
      await dom.press("Apply bindings");
      report({ calls, options, warning });
    """)
    assert result == {"calls": [
        {"id": "local", "body": {"secretId": "secret_1", "dryRun": True}},
        {"id": "local", "body": {"secretId": "secret_1", "acceptImpact": "impact"}},
    ], "options": 2, "warning": True}


def test_multiple_secret_bindings_share_one_dialog_and_impact_review(tmp_path):
    result = run_page(tmp_path, """
      const calls = [];
      api.connections = async () => [{ id: "local", alias: "demo", package: "demo",
        enabled: true, policy: {}, allowedTools: [], secretBindable: true,
        secretRequirements: [
          { env: "API_KEY", required: true, secretId: "secret_1" },
          { env: "API_TOKEN", required: true, secretId: null },
        ] }];
      api.secrets = async () => ({ secrets: [
        { id: "secret_1", name: "key" }, { id: "secret_2", name: "token" },
        { id: "secret_3", name: "revoked", revoked: true },
      ] });
      api.bindConnectionSecret = async (id, body) => {
        calls.push({ id, body });
        return { blocked: [], impactDigest: "impact" };
      };
      dom.mount(await import("./console/page-connections.js"));
      await dom.settle();
      const buttons = dom.buttons("Bind secrets").length;
      await dom.press("Bind secrets");
      const dialog = dom.one((n) => n.tagName === "DIALOG", "binding dialog");
      const headers = dom.all((n) => n.tagName === "TH", dialog).map((n) => n.textContent);
      const selects = dom.all((n) => n.tagName === "SELECT", dialog);
      const initial = selects.map((n) => n.value);
      const options = selects.map((n) => dom.all((o) => o.tagName === "OPTION", n).length);
      selects[1].value = "secret_2";
      await dom.press("Review bindings");
      await dom.press("Apply bindings");
      report({ buttons, headers, initial, options, calls });
    """)
    assert result == {
        "buttons": 1, "headers": ["Required secrets", "Workspace secrets", "API_KEY", "API_TOKEN"],
        "initial": ["secret_1", ""], "options": [3, 3],
        "calls": [
            {"id": "local", "body": {"bindings": {"API_TOKEN": "secret_2"}, "dryRun": True}},
            {"id": "local", "body": {"bindings": {"API_TOKEN": "secret_2"}, "acceptImpact": "impact"}},
        ],
    }
