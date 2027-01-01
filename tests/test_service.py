"""Acceptance checks against a disposable PostgreSQL instance.

Set ORCHEO_TEST_DSN to an empty or dedicated test database. Each case creates
an isolated workspace and external execution state, with controlled MCP peers.
"""

import copy
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from fixture_assertions import publish_checked
from cryptography.fernet import Fernet
from jsonschema import Draft202012Validator
from psycopg.types.json import Jsonb, set_json_loads

from orcheo.compatibility import runtime_check
from orcheo.compiler import approval, compile_locked, preview
from orcheo.core import Diagnostic, new_id, read_json
from orcheo.mcp import build_digest, fingerprint
from orcheo.service import Service, token_hash
from orcheo.storage import Storage
from orcheo.worker import Worker

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "project/examples/release.py"
SOURCE = EXAMPLE.read_text().replace(
    'tool("github_oauth.get_latest_release", connection=',
    'tool("sample.get_latest_release", version="1.0.0", connection=',
)
TOKEN = "operator-token-for-isolated-tests"
RECIPE = "release-notes"
INPUTS = {"owner": "acme", "repo": "widget"}
FAKE = Path(__file__).with_name("fake_mcp.py")
pytestmark = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)


def tool_schema(package):
    name = "get_latest_release" if package == "sample" else "write_file"
    keys = ["owner", "repo"] if package == "sample" else ["path", "content"]
    return {
        "name": name,
        "inputSchema": {
            "type": "object",
            "properties": {key: {"type": "string"} for key in keys},
            "required": keys,
            "additionalProperties": False,
        },
    }


def environment(tmp_path, *, mode="normal", external_dir=None, key=None, sample_profile="sample"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    storage = Storage(
        os.environ["ORCHEO_TEST_DSN"],
        "test_" + new_id(),
        external_dir or tmp_path / "external",
    )
    storage.initialize(
        "operator", token_hash(TOKEN), ["read", "publish", "execute", "administer"]
    )
    with storage.transaction() as (conn, state, _):
        epoch = state["committed"]["epoch"]
    exports = tmp_path / "exports"
    exports.mkdir()
    tests = tmp_path / "test-exports"
    tests.mkdir()
    profiles = {}
    connections = []
    for package, alias in [("sample", "source"), ("filesystem", "docs")]:
        schema = tool_schema(package)
        qualified = f"{package}.{schema['name']}"
        args = (
            INPUTS
            if package == "sample"
            else {"path": "/exports/test.md", "content": "contract"}
        )
        expected = (
            {"tag_name": "v2.1.0", "body": "Improved search."}
            if package == "sample"
            else "File written"
        )
        denied = (
            {"owner": "acme", "repo": "missing"}
            if package == "sample"
            else {"path": "/exports/deny.md", "content": "contract"}
        )
        profile = {
            "synthetic": True,
            "artifacts": [str(FAKE)],
            "command": [
                sys.executable,
                str(FAKE),
                package,
                str(exports),
                mode if package == "filesystem" else "normal",
            ],
            "testCommand": [sys.executable, str(FAKE), package, str(tests), "normal"],
            "contractTests": {
                qualified: [
                    {"args": args, "expect": expected},
                    {"args": denied, "expectError": "MCP_TOOL_ERROR"},
                ]
            },
        }
        profile_name = sample_profile if package == "sample" else package
        profiles[profile_name] = profile
        connections.append(
            {
                "id": "conn_" + epoch + "_" + new_id(),
                "alias": alias,
                "package": package,
                "profile": profile_name,
                "build": build_digest(profile),
                "allowedTools": [qualified],
                "contracts": {qualified: fingerprint(schema)},
                "policy": {"repositories": ["acme/widget", "acme/empty"]}
                if package == "sample"
                else {"extensions": [".md"]},
                "enabled": True,
            }
        )
    service = Service(
        storage, key or Fernet.generate_key(), profiles, runtime="test-runtime"
    )
    service.connections_apply(TOKEN, connections, False)
    return service, connections, exports


def fixtures(lock):
    result = {
        file.name: read_json(file)
        for file in EXAMPLE.with_name("fixtures").glob("*.json")
    }
    for fixture in result.values():
        for step, value in fixture["steps"].items():
            target = value["expectTarget"]
            if target["tool"] == "github_oauth.get_latest_release":
                target.update(tool="sample.get_latest_release", version="1.0.0")
                # The synthetic local contract validates the nullable body at
                # the read step, unlike the remote provider's untyped result.
                if value["returns"].get("body", "") is None:
                    fixture["expectFailure"] = {
                        "code": "INVALID_NODE_RESULT",
                        "step": "fetch",
                        "path": "/steps/fetch/result/body",
                    }
            value["expectTarget"]["connectionId"] = lock["plan"]["steps"][step]["pin"][
                "connectionId"
            ]
    return result


def publish(service, source=SOURCE, base="new", lock=None, data=None, accepted=True,
            check_fixtures=True):
    if lock is None:
        candidate = service.resolve(TOKEN, RECIPE, source, base)
        lock = candidate["lock"]
    if data is None:
        data = fixtures(lock)
    compiled = compile_locked(source, "recipe.py", lock)
    args = (
        TOKEN,
        RECIPE,
        source,
        base,
        lock,
        compiled.digest if accepted else None,
        data,
        compiled.digest,
    )
    if check_fixtures:
        return publish_checked(lock["plan"], service.publish, *args)
    return service.publish(*args)


def compatibility(service):
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), True
    )
    result = runtime_check(service, TOKEN, synthetic=True)
    assert result["contractTestsPassed"]
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), False
    )


def submit(service, published, *, inputs=INPUTS, key=None, approved=True):
    key = key or service.epoch(TOKEN)["epoch"] + ":" + new_id()
    reviewed = (
        approval(
            service.workspace, RECIPE, published["revision"], published["planDigest"]
        )
        if approved
        else None
    )
    run = service.submit(
        TOKEN, RECIPE, published["revision"], inputs, ["save"], reviewed, key
    )
    return run, key, reviewed


def work(service):
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert worker.run_once()


def test_synthetic_filenames_and_legacy_signed_lock(tmp_path):
    service, _, _ = environment(tmp_path)
    broken = "workflow = ("
    with pytest.raises(Diagnostic) as error:
        service.resolve(TOKEN, RECIPE, broken, "new")
    assert error.value.data["code"] == "SYNTAX_ERROR"
    assert error.value.data["source"]["file"] == "workflow.py"

    candidate = service.resolve(TOKEN, RECIPE, SOURCE, "new")
    lock = candidate["lock"]
    assert all(site["file"] == "workflow.py" for site in lock["sourceMap"].values())
    with pytest.raises(Diagnostic) as error:
        service.publish(TOKEN, RECIPE, broken, "new", lock, None, {}, candidate["planDigest"])
    assert error.value.data["code"] == "SYNTAX_ERROR"
    assert error.value.data["source"]["file"] == "workflow.py"

    # Simulate a lock issued before the filename change. Its signed source map
    # remains intact and its original plan can still be published.
    for site in lock["sourceMap"].values():
        site["file"] = "recipe.py"
    lock["serviceSignature"] = service.sign_lock(lock)
    compiled = compile_locked(SOURCE, "workflow.py", lock)
    assert compiled.digest == candidate["planDigest"]
    assert compiled.source_map == lock["sourceMap"]
    published = publish(service, lock=lock)
    assert published["lock"]["planDigest"] == candidate["planDigest"]


def test_publish_without_fixtures_and_run_after_runtime_check(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service, data={})
    record = service.get_revision(TOKEN, RECIPE, published["revision"])
    assert record["fixtures"] == {}
    compatibility(service)
    run, _, _ = submit(service, published)
    work(service)
    assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"


def test_publish_edit_run_and_deduplication(tmp_path):
    service, _, exports = environment(tmp_path)
    with pytest.raises(Diagnostic, match="PIN_ACCEPTANCE_REQUIRED"):
        publish(service, accepted=False)
    first = publish(service)
    compatibility(service)
    lock = first["lock"]
    assert (
        preview(compile_locked(SOURCE, "review.py", lock), INPUTS, lock)["approval"][
            "revision"
        ]
        == first["revision"]
    )
    assert "approval" not in preview(
        compile_locked(SOURCE + "\n# edit", "review.py", lock), INPUTS, lock
    )
    revised = SOURCE.replace("/exports/latest.md", "/exports/release.md")
    data = fixtures(lock)
    data["success.json"]["steps"]["save"]["expectArgs"]["path"] = "/exports/release.md"
    second = publish(service, revised, first["revision"], lock, data, accepted=False)
    assert len(service.history(TOKEN, RECIPE)) == 2
    with pytest.raises(Diagnostic, match="WRITE_APPROVAL_REQUIRED"):
        submit(service, first, approved=False)
    run, key, reviewed = submit(service, first)
    with ThreadPoolExecutor(2) as pool:
        repeated = list(
            pool.map(
                lambda _: service.submit(
                    TOKEN, RECIPE, first["revision"], INPUTS, ["save"], reviewed, key
                ),
                range(2),
            )
        )
    assert all(item["id"] == run["id"] for item in repeated)
    with pytest.raises(Diagnostic, match="REQUEST_KEY_CONFLICT"):
        service.submit(TOKEN, RECIPE, first["revision"], INPUTS, ["save"], None, key)
    work(service)
    result = service.get_run(TOKEN, run["id"])
    assert result["state"] == "succeeded"
    assert result["outputs"] == {"tag": "v2.1.0"}
    assert (exports / "latest.md").read_text() == "Improved search."
    second_run, _, _ = submit(service, second)
    work(service)
    assert service.get_run(TOKEN, second_run["id"])["state"] == "succeeded"
    assert (exports / "release.md").read_text() == "Improved search."
    assert (exports / "attempts").read_text().splitlines() == ["write", "write"]


def test_concurrent_publication(tmp_path):
    service, _, _ = environment(tmp_path)
    candidate = service.resolve(TOKEN, RECIPE, SOURCE, "new")["lock"]

    def attempt(_):
        try:
            return publish(service, lock=candidate)["revision"]
        except Diagnostic as exc:
            return exc.data["code"]

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert results.count("STALE_BASE") == 1
    assert len(service.history(TOKEN, RECIPE)) == 1


@pytest.mark.parametrize(
    "mode,expected,attempts",
    [
        ("lost", "unknown", 1),
        ("error", "unknown", 1),
        ("drift", "failed", 0),
        ("notify", "failed", 0),
    ],
)
def test_mcp_failure_outcome_and_no_replay(tmp_path, mode, expected, attempts):
    service, _, exports = environment(tmp_path, mode=mode)
    publication = publish(service)
    compatibility(service)
    run, key, reviewed = submit(service, publication)
    work(service)
    outcome = service.get_run(TOKEN, run["id"])
    assert outcome["state"] == expected
    assert "PRIVATE_CREDENTIAL" not in str(outcome)
    assert (
        len((exports / "attempts").read_text().splitlines()) == attempts
        if attempts
        else not (exports / "attempts").exists()
    )
    assert (
        service.submit(
            TOKEN, RECIPE, publication["revision"], INPUTS, ["save"], reviewed, key
        )["id"]
        == run["id"]
    )
    with Worker(service, synthetic=True).ownership():
        pass
    assert service.get_run(TOKEN, run["id"])["state"] == expected


def test_policy_revocation_binding_and_workspace_isolation(tmp_path):
    service, connections, exports = environment(tmp_path / "a")
    second, _, _ = environment(tmp_path / "b")
    first = publish(service)
    compatibility(service)
    run, key, reviewed = submit(service, first)
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        second.get_run(TOKEN, run["id"])
    with pytest.raises(Diagnostic, match="REVISION_NOT_FOUND"):
        second.get_revision(TOKEN, RECIPE, first["revision"])
    changed = copy.deepcopy(connections)
    changed[1]["policy"]["extensions"] = [".md", ".txt"]
    dry = service.connections_apply(TOKEN, changed, True)
    assert dry["blocked"][0]["revision"] == first["revision"]
    with pytest.raises(Diagnostic, match="IMPACT_ACCEPTANCE_REQUIRED"):
        service.connections_apply(TOKEN, changed, False)
    service.connections_apply(TOKEN, changed, False, dry["impactDigest"])
    assert (
        service.submit(
            TOKEN, RECIPE, first["revision"], INPUTS, ["save"], reviewed, key
        )["id"]
        == run["id"]
    )
    work(service)
    assert service.get_run(TOKEN, run["id"])["state"] == "failed"
    assert not (exports / "attempts").exists()
    fresh = service.resolve(
        TOKEN, RECIPE, SOURCE, first["revision"], refresh_policies=True
    )
    assert fresh["planDigest"] != first["planDigest"]


def test_restore_with_divergent_head_and_epoch_keys(tmp_path):
    service, _, _ = environment(tmp_path)
    publication = publish(service)
    compatibility(service)
    queued, key, reviewed = submit(service, publication)
    with service.storage.transaction() as (conn, _, _):
        original = service.run_record(conn, queued["id"])
        old_head = service.storage.db_head(conn)
    service.cancel(TOKEN, queued["id"])
    lost_key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    # Restore a snapshot preceding cancellation while the service remains live.
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE runs SET record=%s WHERE workspace_id=%s AND id=%s",
            (Jsonb(original), service.workspace, queued["id"]),
        )
        conn.execute(
            "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
            (Jsonb(old_head), service.workspace),
        )
    with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
        service.epoch(TOKEN)
    assert (
        service.get_run(TOKEN, queued["id"])["recoveryStatus"] == "unverified_snapshot"
    )
    with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
        service.storage.pause(
            lambda conn: service.authorize(conn, TOKEN, "administer"), False
        )
    service.storage.acknowledge_loss(
        lambda conn: service.authorize(conn, TOKEN, "administer"),
        "test restored snapshot",
    )
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), False
    )
    assert service.get_run(TOKEN, queued["id"])["state"] == "unknown"
    assert (
        service.submit(
            TOKEN, RECIPE, publication["revision"], INPUTS, ["save"], reviewed, key
        )["id"]
        == queued["id"]
    )
    with pytest.raises(Diagnostic, match="REQUEST_EPOCH_LOST"):
        service.submit(
            TOKEN, RECIPE, publication["revision"], INPUTS, ["save"], reviewed, lost_key
        )


def test_a_later_loss_keeps_how_unknown_runs_ended(tmp_path):
    service, _, _ = environment(tmp_path)
    publication = publish(service)
    compatibility(service)
    queued, _, _ = submit(service, publication)

    def lose_history():
        with service.storage.connect() as conn:
            head = service.storage.db_head(conn)
            conn.execute(
                "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
                (Jsonb({**head, "transaction": new_id()}), service.workspace),
            )
        service.storage.acknowledge_loss(
            lambda conn: service.authorize(conn, TOKEN, "administer"),
            "test lost history",
        )
        with service.storage.transaction() as (conn, _, _):
            return service.run_record(conn, queued["id"])

    first = lose_history()
    assert first["state"] == "unknown"
    assert [d["code"] for d in first["diagnostics"]] == ["HISTORY_LOSS"]
    # A second loss leaves the run's end time and diagnostics as they were.
    second = lose_history()
    assert second["finished"] == first["finished"]
    assert second["diagnostics"] == first["diagnostics"]


def test_missing_release_and_cancelled_queue(tmp_path):
    service, _, exports = environment(tmp_path)
    publication = publish(service)
    compatibility(service)
    run, _, _ = submit(service, publication, inputs={"owner": "acme", "repo": "empty"})
    work(service)
    failed = service.get_run(TOKEN, run["id"])
    assert failed["state"] == "failed"
    # The read was sent; the write failed its argument check and never left.
    sent = {step["step"]: step["sent"] for step in failed["steps"]}
    assert sent == {"fetch": True, "save": False}
    queued, _, _ = submit(service, publication)
    assert service.cancel(TOKEN, queued["id"])["state"] == "cancelled"
    with Worker(service, synthetic=True).ownership() as _:
        pass
    assert not (exports / "attempts").exists()


def test_targeted_refresh_retains_distinct_step_pins(tmp_path):
    service, connections, _ = environment(tmp_path)
    source = SOURCE.replace(
        'graph.add_edge(START, "fetch")',
        'graph.add_node("fetch2", read_release(owner=state.owner, repo=state.repo))\ngraph.add_edge(START, "fetch")',
    )
    source = source.replace(
        'graph.add_edge("fetch", "save")',
        'graph.add_edge("fetch", "fetch2")\ngraph.add_edge("fetch2", "save")',
    )
    candidate = service.resolve(TOKEN, RECIPE, source, "new")["lock"]
    data = fixtures(candidate)
    for fixture in data.values():
        if fixture.get("expectFailure", {}).get("step") != "fetch":
            fixture["steps"]["fetch2"] = copy.deepcopy(fixture["steps"]["fetch"])
            fixture["expectCalls"].insert(1, "fetch2")
    first = publish(service, source, lock=candidate, data=data)
    alternate = copy.deepcopy(connections[0])
    alternate["id"] = "conn_" + service.epoch(TOKEN)["epoch"] + "_" + new_id()
    service.connections_apply(TOKEN, [alternate], False)
    fresh = service.resolve(
        TOKEN, RECIPE, source, first["revision"], refresh=["fetch2"]
    )
    steps = fresh["lock"]["plan"]["steps"]
    assert steps["fetch"]["pin"]["connectionId"] == connections[0]["id"]
    assert steps["fetch2"]["pin"]["connectionId"] == alternate["id"]
    with pytest.raises(Diagnostic, match="PUBLICATION_FIXTURES_FAILED"):
        publish(service, source, first["revision"], fresh["lock"], data, check_fixtures=False)
    for fixture in data.values():
        if "fetch2" in fixture["steps"]:
            fixture["steps"]["fetch2"]["expectTarget"]["connectionId"] = alternate["id"]
    second = publish(service, source, first["revision"], fresh["lock"], data)
    edited = source.replace("/exports/latest.md", "/exports/edited.md")
    data["success.json"]["steps"]["save"]["expectArgs"]["path"] = "/exports/edited.md"
    third = publish(
        service, edited, second["revision"], second["lock"], data, accepted=False
    )
    assert third["lock"]["plan"]["steps"]["fetch"]["pin"] == steps["fetch"]["pin"]
    assert third["lock"]["plan"]["steps"]["fetch2"]["pin"] == steps["fetch2"]["pin"]


def test_publication_reports_the_actual_guest_step(tmp_path, monkeypatch):
    from orcheo import nodes

    source = '''from orcheo import StateGraph, START, END, node, state
@node
def first(x: int) -> int:
    return x
@node
def second(x: int) -> int:
    return x
graph = StateGraph(inputs={"x": int})
graph.add_node("start_value", first(x=state.x))
graph.add_node("verdict", second(x=state.start_value))
graph.add_edge(START, "start_value")
graph.add_edge("start_value", "verdict")
graph.add_edge("verdict", END)
workflow = graph.compile(name="release-notes", output=state.verdict)
'''
    service, _, _ = environment(tmp_path)
    lock = service.resolve(TOKEN, RECIPE, source, "new")["lock"]
    data = {"case.json": {"inputs": {"x": 1}, "steps": {}, "expectCalls": [],
                          "expectOutputs": 1}}

    def guest(code):
        if "def second" in code:
            raise Diagnostic("NODE_LIMIT", payload="private guest data")
        return '{"result":1}'

    monkeypatch.setattr(nodes, "guest", guest)
    with pytest.raises(AssertionError) as failure:
        publish(service, source, lock=lock, data=data)
    assert str(failure.value) == (
        "Synthetic publication failed (PUBLICATION_FIXTURES_FAILED): "
        "NODE_LIMIT step=verdict; FIXTURE_OUTPUT_MISMATCH"
    )


def test_publication_requires_success_and_approval_is_recipe_and_revision_scoped(
    tmp_path,
):
    service, _, _ = environment(tmp_path)
    candidate = service.resolve(TOKEN, RECIPE, SOURCE, "new")["lock"]
    data = fixtures(candidate)
    with pytest.raises(Diagnostic, match="PUBLICATION_FIXTURES_FAILED"):
        publish(
            service,
            lock=candidate,
            data={"missing-body.json": data["missing-body.json"]},
            check_fixtures=False,
        )
    bad = copy.deepcopy(data)
    bad["success.json"]["inputs"]["owner"] = ""
    with pytest.raises(Diagnostic, match="PUBLICATION_FIXTURES_FAILED"):
        publish(service, lock=candidate, data=bad, check_fixtures=False)
    first = publish(service, lock=candidate)
    second = publish(
        service,
        SOURCE + "\n# comment",
        first["revision"],
        first["lock"],
        data,
        accepted=False,
    )
    assert first["planDigest"] == second["planDigest"]
    other = SOURCE.replace('name="release-notes"', 'name="other-release"')
    other_candidate = service.resolve(TOKEN, "other-release", other, "new")["lock"]
    other_revision = service.publish(
        TOKEN,
        "other-release",
        other,
        "new",
        other_candidate,
        other_candidate["planDigest"],
        fixtures(other_candidate),
        other_candidate["planDigest"],
    )
    assert other_revision["planDigest"] == first["planDigest"]
    compatibility(service)
    old_approval = approval(
        service.workspace, RECIPE, first["revision"], first["planDigest"]
    )
    for recipe, revision in [
        (RECIPE, second["revision"]),
        ("other-release", other_revision["revision"]),
    ]:
        key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
        with pytest.raises(Diagnostic, match="WRITE_APPROVAL_REQUIRED"):
            service.submit(TOKEN, recipe, revision, INPUTS, ["save"], old_approval, key)


def test_runtime_evidence_required_and_rechecked_at_claim(tmp_path):
    service, connections, exports = environment(tmp_path)
    first = publish(service)
    with pytest.raises(Diagnostic, match="CONTRACT_EVIDENCE_REQUIRED"):
        submit(service, first)
    compatibility(service)
    queued, _, _ = submit(service, first)
    service.runtime = "candidate-runtime"
    changed = copy.deepcopy(connections)
    changed[1]["enabled"] = False
    impact = service.connections_apply(TOKEN, changed, True)["impactDigest"]
    service.connections_apply(TOKEN, changed, False, impact)
    compatibility(service)
    changed[1]["enabled"] = True
    service.connections_apply(TOKEN, changed, False)
    # Disabled connections were checked and have passing evidence.
    after, _, _ = submit(service, first)
    # Missing fixture evidence for the active combination must block both
    # already queued runs and new submissions.
    with service.storage.transaction(write=True) as (conn, _, _):
        record = service.revision(conn, RECIPE, first["revision"])
        builds = service.build_map(conn, record)
        service.set_evidence(
            conn, "fixture", service.evidence_key(record, builds), False
        )
    with pytest.raises(Diagnostic, match="FIXTURE_EVIDENCE_REQUIRED"):
        submit(service, first)
    work(service)
    work(service)
    assert service.get_run(TOKEN, queued["id"])["state"] == "failed"
    assert service.get_run(TOKEN, after["id"])["state"] == "failed"
    assert not (exports / "attempts").exists()
    compatibility(service)
    ready, _, _ = submit(service, first)
    work(service)
    assert service.get_run(TOKEN, ready["id"])["state"] == "succeeded"


def test_session_settings_survive_a_pooler_that_drops_startup_options(
    tmp_path, monkeypatch
):
    service, _, _ = environment(tmp_path)
    real = psycopg.connect

    def pooled(dsn, **options):
        # What a session has when the pooler passes none of Orcheo's on.
        options["options"] = (
            "-c synchronous_commit=off -c statement_timeout=120000 -c lock_timeout=0"
        )
        return real(dsn, **options)

    monkeypatch.setattr(psycopg, "connect", pooled)
    with service.storage.connect() as conn:
        assert conn.isolation_level == psycopg.IsolationLevel.REPEATABLE_READ
        conn.execute("SELECT 1")
        conn.rollback()
        settings = conn.execute(
            "SELECT current_setting('synchronous_commit') AS commit, "
            "current_setting('statement_timeout') AS statement, "
            "current_setting('lock_timeout') AS lock"
        ).fetchone()
    assert settings == {"commit": "on", "statement": "15s", "lock": "15s"}


def test_pending_head_requires_exact_transaction_identity(tmp_path):
    service, _, _ = environment(tmp_path)
    with service.storage.lock(), service.storage.connect() as conn:
        old = service.storage.db_head(conn)
        pending = {**old, "number": old["number"] + 1, "transaction": new_id()}
        service.storage.save_state(
            {"committed": old, "pending": pending, "paused": False}
        )
        divergent = {**pending, "transaction": new_id()}
        conn.execute(
            "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
            (Jsonb(divergent), service.workspace),
        )
    with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
        service.epoch(TOKEN)
    assert service.storage.state()["paused"]
    assert service.storage.state()["pending"] == pending
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
            (Jsonb(pending), service.workspace),
        )
    with pytest.raises(Diagnostic, match="WORKSPACE_PAUSED"):
        service.epoch(TOKEN)
    assert service.storage.state()["pending"] is None
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), False
    )
    assert service.epoch(TOKEN)["epoch"] == old["epoch"]


def test_cancellation_between_steps_withholds_writer(tmp_path, monkeypatch):
    from threading import Event
    from orcheo.worker import LiveExecutor

    service, _, exports = environment(tmp_path)
    first = publish(service)
    compatibility(service)
    run, _, _ = submit(service, first)
    reached, release = Event(), Event()
    original = LiveExecutor.prepare

    def prepare(self, definition, args):
        if definition["effect"] == "write":
            reached.set()
            assert release.wait(5)
        return original(self, definition, args)

    monkeypatch.setattr(LiveExecutor, "prepare", prepare)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(work, service)
        assert reached.wait(5)
        service.cancel(TOKEN, run["id"])
        release.set()
        running.result(timeout=10)
    assert service.get_run(TOKEN, run["id"])["state"] == "cancelled"
    assert not (exports / "attempts").exists()


def test_cancel_waits_for_dispatch_send_boundary(tmp_path, monkeypatch):
    from threading import Event
    from orcheo.mcp import StdioSession

    service, _, exports = environment(tmp_path)
    first = publish(service)
    compatibility(service)
    run, _, _ = submit(service, first)
    reached, release = Event(), Event()
    original = StdioSession.send_call

    def send(self, qualified, args):
        if qualified == "filesystem.write_file":
            reached.set()
            assert release.wait(5)
        return original(self, qualified, args)

    monkeypatch.setattr(StdioSession, "send_call", send)
    with ThreadPoolExecutor(2) as pool:
        running = pool.submit(work, service)
        assert reached.wait(5)
        cancellation = pool.submit(service.cancel, TOKEN, run["id"])
        try:
            from concurrent.futures import TimeoutError

            with pytest.raises(TimeoutError):
                cancellation.result(timeout=0.1)
        finally:
            release.set()
        cancellation.result(timeout=10)
        running.result(timeout=10)
    result = service.get_run(TOKEN, run["id"])
    assert result["state"] in ("cancelled", "succeeded")
    assert (exports / "attempts").read_text().splitlines() == ["write"]


def test_http_end_to_end(tmp_path, monkeypatch):
    """Publish and run over HTTP, as the Linux checks do; review offline and
    administer with the CLI."""
    import json
    import subprocess
    from threading import Thread
    from orcheo.api import create_server
    from orcheo.cli import api

    monkeypatch.syspath_prepend(ROOT / "project/checks")
    import service_calls

    service, _, exports = environment(tmp_path)
    compatibility(service)
    server = create_server(service, port=0, synthetic=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        "ORCHEO_URL": f"http://127.0.0.1:{server.server_port}",
        "ORCHEO_TOKEN": TOKEN,
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    def cli(*args):
        process = subprocess.run(
            [sys.executable, "-m", "orcheo.cli", *map(str, args), "--json"],
            env={**os.environ, **env},
            capture_output=True,
        )
        response = json.loads(process.stdout)
        assert process.returncode == 0, response
        return response["data"]

    try:
        recipe = tmp_path / "recipe.py"
        recipe.write_text(SOURCE)
        candidate = tmp_path / "candidate.lock.json"
        resolved = service_calls.resolve(RECIPE, recipe, "new", candidate)
        expected = fixtures(read_json(candidate))
        fixture_dir = tmp_path / "fixtures"
        fixture_dir.mkdir()
        for filename, fixture in expected.items():
            (fixture_dir / filename).write_text(json.dumps(fixture))
        published = service_calls.publish(
            recipe,
            "new",
            fixture_dir,
            lock_file=candidate,
            accepted=resolved["planDigest"],
        )
        reference = f"release-notes@{published['revision']}"
        stored = api("GET", f"/recipes/{RECIPE}/revisions/{published['revision']}")
        review = tmp_path / "review.py"
        review.write_text(stored["source"])
        (tmp_path / "review.lock.json").write_text(json.dumps(stored["lock"]))
        inputs = tmp_path / "inputs.json"
        inputs.write_text(json.dumps(INPUTS))
        plan = cli("preview", review, "--input", inputs)
        # The server previews the stored revision and hands back the same
        # approval as an offline review of its source and lock.
        served = api(
            "POST",
            f"/recipes/{RECIPE}/revisions/{published['revision']}/preview",
            {"inputs": INPUTS},
        )
        assert served["approval"] == plan["approval"]
        assert served["writeSet"] == ["save"] and served["readiness"] == {
            "executable": True
        }
        assert [call["args"] for call in served["calls"]] == [
            call["args"] for call in plan["calls"]
        ]
        key = service_calls.new_key()
        queued = service_calls.submit(
            reference, inputs, key, approval=served["approval"]
        )
        # The approval from the offline review is the same request.
        inline = service_calls.submit(reference, inputs, key, approval=plan["approval"])
        assert inline["id"] == queued["id"]
        work(service)
        result = service_calls.submit(
            reference, inputs, key, approval=served["approval"], wait=10
        )
        assert result["id"] == queued["id"] and result["state"] == "succeeded"
        fetched = service_calls.get_run(result["id"])
        assert fetched["outputs"] == {"tag": "v2.1.0"}
        assert [step["sent"] for step in fetched["steps"]] == [True, True]
        listed = api("GET", f"/runs?recipe={RECIPE}&state=succeeded")
        assert [item["id"] for item in listed["runs"]] == [result["id"]]
        assert api("GET", "/runs?state=failed")["runs"] == []
        assert [(item["recipe"], item["head"]) for item in api("GET", "/recipes")] == [
            (RECIPE, published["revision"])
        ]
        grants = cli("grants", "list")["grants"]
        assert grants == [
            {
                "actor": "operator",
                "kind": "service",
                "permissions": ["read", "publish", "execute", "administer"],
                "email": None,
                "token": True,
            }
        ]
        actions = [event["action"] for event in cli("audit", "list")["events"]]
        assert actions[0] == "resume" and "connections-apply" in actions
        assert (exports / "latest.md").read_text() == "Improved search."
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_worker_slot_and_unresolved_dispatch_recovery(tmp_path):
    service, _, exports = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        claimed, record = worker.claim()
        assert claimed["id"] == run["id"]
        with service.storage.transaction(write=True, session=worker.session) as (
            conn,
            _,
            _,
        ):
            claimed["steps"]["save"] = {
                "step": "save",
                "effect": "write",
                "state": "dispatching",
            }
            service.update_run(conn, claimed)
        # Losing the database session must not release the host execution slot.
        worker.session.close()
        with pytest.raises(Diagnostic, match="WORKER_SLOT_HELD"):
            with Worker(service, synthetic=True).ownership():
                pass
    with Worker(service, synthetic=True).ownership():
        pass
    assert service.get_run(TOKEN, run["id"])["state"] == "unknown"
    assert not (exports / "attempts").exists()


def test_worker_stays_up_while_paused_and_resumes(tmp_path):
    def pause(value):
        service.storage.pause(
            lambda conn: service.authorize(conn, TOKEN, "administer"), value
        )

    service, _, exports = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    interrupted, _, _ = submit(service, published)
    previous = Worker(service, synthetic=True)
    with previous.ownership():
        claimed, _ = previous.claim()
        with service.storage.transaction(write=True, session=previous.session) as (
            conn,
            _,
            _,
        ):
            claimed["steps"]["save"] = {
                "step": "save",
                "effect": "write",
                "state": "dispatching",
            }
            service.update_run(conn, claimed)
    queued, _, _ = submit(service, published)
    pause(True)
    from orcheo.celery_app import TASK
    from orcheo.workflow_tasks import worker_app

    worker = Worker(service, synthetic=True)
    with worker.ownership():
        app = worker_app(service, worker)
        # A delivery during a pause cannot recover or claim execution.
        app.tasks[TASK].run(service.workspace, queued["id"])
        assert service.get_run(TOKEN, interrupted["id"])["state"] == "running"
        assert service.get_run(TOKEN, queued["id"])["state"] == "queued"
        pause(False)
        app.tasks[TASK].run(service.workspace, queued["id"])
        assert service.get_run(TOKEN, interrupted["id"])["state"] == "unknown"
        assert service.get_run(TOKEN, queued["id"])["state"] == "succeeded"
        pause(True)
        app.tasks[TASK].run(service.workspace, queued["id"])
    assert (exports / "attempts").read_text().splitlines() == ["write"]
    with pytest.raises(Diagnostic, match="WORKSPACE_PAUSED"):
        Worker(service, synthetic=True).probe()


def test_cancel_dispatched_write_settles_record(tmp_path):
    import time

    service, _, exports = environment(tmp_path, mode="slow")
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(work, service)
        deadline = time.monotonic() + 5
        while not (exports / "attempts").exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        service.cancel(TOKEN, run["id"])
        running.result(timeout=10)
    result = service.get_run(TOKEN, run["id"])
    assert result["state"] == "cancelled"
    assert result["steps"][0]["step"] == "save"
    assert result["steps"][0]["state"] == "succeeded"
    assert (exports / "attempts").read_text().splitlines() == ["write"]


def test_raw_contract_regression_blocks_candidate_runtime(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    service.runtime = "regressed-runtime"
    service.profiles["sample"]["contractTests"]["sample.get_latest_release"][0][
        "expect"
    ]["tag_name"] = "wrong"
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), True
    )
    result = runtime_check(service, TOKEN, synthetic=True)
    assert not result["contractTestsPassed"]
    assert published["revision"] in result["blocked"]
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), False
    )
    with pytest.raises(Diagnostic, match="CONTRACT_EVIDENCE_REQUIRED"):
        submit(service, published)


def paused_check(tmp_path, monkeypatch, meanwhile):
    """Run a compatibility check of a published revision, calling `meanwhile`
    while its fixtures run. Returns what the check reported."""
    import asyncio

    import orcheo.compatibility

    service, connections, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)
    fixtures_run = orcheo.compatibility.test_fixtures

    async def during(*args):
        # On its own thread, because publishing runs fixtures of its own.
        monkeypatch.setattr(orcheo.compatibility, "test_fixtures", fixtures_run)
        await asyncio.to_thread(meanwhile, service, connections, published)
        return await fixtures_run(*args)

    monkeypatch.setattr(orcheo.compatibility, "test_fixtures", during)
    return service, published, runtime_check(service, TOKEN, synthetic=True)


def test_firings_and_deliveries_leave_a_compatibility_check_standing(
    tmp_path, monkeypatch
):
    from datetime import datetime

    recorded = []

    def arrive(service, connections, published):
        reviewed = approval(
            service.workspace, RECIPE, published["revision"], published["planDigest"]
        )
        base = {
            "recipe": RECIPE,
            "revision": published["revision"],
            "approval": reviewed,
        }
        hook = service.triggers.create(
            TOKEN,
            {
                **base,
                "inputs": INPUTS,
                "webhook": {"scheme": "bearer"},
            },
        )
        scheduled = service.triggers.create(
            TOKEN,
            {**base, "inputs": INPUTS, "schedule": {"cron": "* * * * *"}},
        )
        # When it is due. Later than the grace would record it as missed.
        due = datetime.fromisoformat(scheduled["schedule"]["next"])
        recorded.extend(service.triggers.fire_due(due))
        recorded.append(
            service.triggers.deliver(
                hook["id"], {"Authorization": f"Bearer {hook['secret']}"}, b"{}"
            )[0]
        )

    service, published, result = paused_check(tmp_path, monkeypatch, arrive)
    assert [recorded[0]["code"], recorded[1]] == ["WORKSPACE_PAUSED", 503]
    assert result["blocked"] == [] and result["contractTestsPassed"]
    assert result["checkedRevisions"] == [published["revision"]]


def resume_and_pause(service, connections, published):
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, False)
    service.storage.pause(admin, True)


def change_a_connection(service, connections, published):
    changed = [connections[0], {**connections[1], "enabled": False}]
    dry = service.connections_apply(TOKEN, changed, True)
    service.connections_apply(TOKEN, changed, False, dry["impactDigest"])


def publish_another_revision(service, connections, published):
    publish(
        service,
        SOURCE + "\n# reviewed again\n",
        published["revision"],
        published["lock"],
        accepted=False,
    )


@pytest.mark.parametrize(
    "change", [resume_and_pause, change_a_connection, publish_another_revision]
)
def test_a_change_during_a_compatibility_check_refuses_it(
    tmp_path, monkeypatch, change
):
    with pytest.raises(Diagnostic, match="COMPATIBILITY_CONTEXT_CHANGED"):
        paused_check(tmp_path, monkeypatch, change)


def test_a_busy_host_fails_the_check_and_keeps_the_evidence(tmp_path, monkeypatch):
    import orcheo.runtime

    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")  # noqa: E731
    service.storage.pause(admin, True)

    def busy(*args):
        raise Diagnostic("SERVICE_BUSY", exit_code=1)

    with monkeypatch.context() as patch:
        patch.setattr(orcheo.runtime, "effective_inputs", busy)
        with pytest.raises(Diagnostic, match="SERVICE_BUSY"):
            runtime_check(service, TOKEN, synthetic=True)
    service.storage.pause(admin, False)
    submit(service, published)


def test_payload_retention_preserves_idempotency(tmp_path):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    run, key, reviewed = submit(service, published)
    work(service)
    service.retention_seconds = 0
    assert service.expire_payloads() == 1
    summary = service.get_run(TOKEN, run["id"])
    assert summary["payloadExpired"] and "outputs" not in summary
    assert (
        service.submit(
            TOKEN, RECIPE, published["revision"], INPUTS, ["save"], reviewed, key
        )["id"]
        == run["id"]
    )


def payloads_received(monkeypatch, service):
    """The IDs of the runs whose inputs or outputs the database sends this
    process from here on. Payloads can be large enough to exhaust the service's
    memory when many are loaded together."""
    received = []
    connect = service.storage.connect

    def loads(data):
        value = json.loads(data)
        if isinstance(value, dict) and {"inputs", "outputs"} & value.keys():
            if str(value.get("id", "")).startswith("run_"):
                received.append(value["id"])
        return value

    def watched():
        conn = connect()
        set_json_loads(loads, conn)
        return conn

    monkeypatch.setattr(service.storage, "connect", watched)
    return received


def finished_runs(service, published, count):
    """Runs that keep their inputs, as cancelled ones do."""
    ids = []
    for _ in range(count):
        run, _, _ = submit(service, published)
        service.cancel(TOKEN, run["id"])
        ids.append(run["id"])
    return ids


def test_listing_runs_leaves_payloads_in_the_database(tmp_path, monkeypatch):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    succeeded, _, _ = submit(service, published)
    work(service)
    ids = finished_runs(service, published, 2) + [succeeded["id"]]
    received = payloads_received(monkeypatch, service)
    listing = service.list_runs(TOKEN)
    assert sorted(run["id"] for run in listing["runs"]) == sorted(ids)
    assert received == []


def test_retention_expires_in_batches_without_loading_payloads(tmp_path, monkeypatch):
    import orcheo.service

    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    old = finished_runs(service, published, 5)
    [recent] = finished_runs(service, published, 1)
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE runs SET record = record || jsonb_build_object('finished', %s::text) "
            "WHERE workspace_id=%s AND id = ANY(%s)",
            ("2020-01-01T00:00:00+00:00", service.workspace, old),
        )

    def head():
        with service.storage.transaction() as (conn, _, _):
            return service.storage.db_head(conn)["number"]

    monkeypatch.setattr(orcheo.service, "EXPIRY_BATCH", 2, raising=False)
    before = head()
    with monkeypatch.context() as patch:
        received = payloads_received(patch, service)
        assert service.expire_payloads() == 5
        assert received == []
    # One write, and one hold of the workspace lock, for each batch.
    assert head() == before + 3
    for id in old:
        assert service.get_run(TOKEN, id)["payloadExpired"]
    assert "payloadExpired" not in service.get_run(TOKEN, recent)
    with service.storage.transaction() as (conn, _, _):
        assert "inputs" in service.run_record(conn, recent)
        assert "inputs" not in service.run_record(conn, old[0])
    assert service.expire_payloads() == 0 and head() == before + 3


def test_acknowledging_a_loss_leaves_payloads_in_the_database(tmp_path, monkeypatch):
    service, _, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    queued, _, _ = submit(service, published)
    with service.storage.connect() as conn:
        head = service.storage.db_head(conn)
        conn.execute(
            "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
            (Jsonb({**head, "transaction": new_id()}), service.workspace),
        )
    with monkeypatch.context() as patch:
        received = payloads_received(patch, service)
        service.storage.acknowledge_loss(
            lambda conn: service.authorize(conn, TOKEN, "administer"),
            "test lost history",
        )
        assert received == []
    with service.storage.transaction() as (conn, _, _):
        record = service.run_record(conn, queued["id"])
    assert record["state"] == "unknown"
    assert service.decrypt(record["inputs"]) == INPUTS


def test_access_revocation_between_read_and_writer(tmp_path, monkeypatch):
    from threading import Event
    from orcheo.worker import LiveExecutor

    service, _, exports = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    service.change_grant(TOKEN, "runner", ["read", "execute"], "test-runner-credential-test-secret")
    runner = "test-runner-credential-test-secret"
    key = service.epoch(runner)["epoch"] + ":" + new_id()
    reviewed = approval(
        service.workspace, RECIPE, published["revision"], published["planDigest"]
    )
    run = service.submit(
        runner, RECIPE, published["revision"], INPUTS, ["save"], reviewed, key
    )
    reached, release = Event(), Event()
    original = LiveExecutor.prepare

    def prepare(self, definition, args):
        if definition["effect"] == "write":
            reached.set()
            assert release.wait(5)
        return original(self, definition, args)

    monkeypatch.setattr(LiveExecutor, "prepare", prepare)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(work, service)
        assert reached.wait(5)
        service.change_grant(TOKEN, "runner", ["read"])
        release.set()
        running.result(timeout=10)
    assert service.get_run(TOKEN, run["id"])["state"] == "failed"
    assert not (exports / "attempts").exists()


def test_console_inspection_operations(tmp_path):
    from orcheo.api import dispatch

    service, _, _ = environment(tmp_path)
    assert service.workspace_status(TOKEN) == {
        "workspace": service.workspace,
        "actor": "operator",
        "permissions": ["administer", "execute", "publish", "read"],
        "paused": False,
        "verified": True,
        "activeRuns": 0,
    }
    assert service.recipes(TOKEN) == []
    assert service.list_runs(TOKEN) == {"runs": [], "next": None}

    published = publish(service)
    revision = published["revision"]
    readiness = service.preview_revision(TOKEN, RECIPE, revision)["readiness"]
    assert readiness["executable"] is False
    assert readiness["blocked"]["code"] in {
        "FIXTURE_EVIDENCE_REQUIRED",
        "CONTRACT_EVIDENCE_REQUIRED",
    }
    compatibility(service)
    reviewed = approval(service.workspace, RECIPE, revision, published["planDigest"])
    base = service.preview_revision(TOKEN, RECIPE, revision)
    assert base["readiness"] == {"executable": True} and base["head"] is True
    assert base["approval"] == reviewed and base["writeSet"] == ["save"]
    resolved = service.preview_revision(TOKEN, RECIPE, revision, INPUTS)
    calls = {call["step"]: call["args"] for call in resolved["calls"]}
    assert calls["fetch"] == INPUTS and calls["save"]["path"] == "/exports/latest.md"
    with pytest.raises(Diagnostic, match="INVALID_INPUT"):
        service.preview_revision(TOKEN, RECIPE, revision, {"owner": "", "repo": "x"})
    with pytest.raises(Diagnostic, match="REVISION_NOT_FOUND"):
        service.preview_revision(TOKEN, RECIPE, "missing")
    path = f"/recipes/{RECIPE}/revisions/{revision}/preview"
    assert dispatch(service, "POST", path, {"inputs": INPUTS}, TOKEN)["approval"] == (
        reviewed
    )
    with pytest.raises(ValueError):
        dispatch(service, "POST", path, [INPUTS], TOKEN)

    first, _, _ = submit(service, published)
    work(service)
    second, _, _ = submit(service, published)
    service.cancel(TOKEN, second["id"])
    third, _, _ = submit(service, published)
    listing = service.list_runs(TOKEN)
    assert [run["id"] for run in listing["runs"]] == [
        third["id"],
        second["id"],
        first["id"],
    ]
    assert [run["state"] for run in listing["runs"]] == [
        "queued",
        "cancelled",
        "succeeded",
    ]
    assert listing["next"] is None
    private = {"inputs", "outputs", "approval", "actor", "requestKey", "writeSet"}
    assert all(not private & set(run) for run in listing["runs"])
    page = service.list_runs(TOKEN, limit=2)
    assert len(page["runs"]) == 2 and page["next"] == second["id"]
    rest = service.list_runs(TOKEN, limit=2, before=page["next"])
    assert [run["id"] for run in rest["runs"]] == [first["id"]]
    assert rest["next"] is None
    cancelled = service.list_runs(TOKEN, state="cancelled")["runs"]
    assert [run["id"] for run in cancelled] == [second["id"]]
    assert service.list_runs(TOKEN, recipe="other-recipe")["runs"] == []
    succeeded = dispatch(service, "GET", "/runs?state=succeeded&limit=1", None, TOKEN)
    assert [run["id"] for run in succeeded["runs"]] == [first["id"]]
    for query in [
        {"limit": 0},
        {"limit": 201},
        {"limit": True},
        {"state": "paused"},
        {"recipe": 1},
    ]:
        with pytest.raises(Diagnostic, match="INVALID_REQUEST"):
            service.list_runs(TOKEN, **query)
    with pytest.raises(Diagnostic, match="RUN_NOT_FOUND"):
        service.list_runs(TOKEN, before="run_missing")

    [summary] = service.recipes(TOKEN)
    assert {key: summary[key] for key in ("recipe", "head", "revisions", "steps")} == {
        "recipe": RECIPE,
        "head": revision,
        "revisions": 1,
        "steps": 2,
    }
    assert summary["writeSet"] == ["save"] and summary["author"] == "operator"
    assert summary["lastRun"]["id"] == third["id"]
    assert summary["lastRun"]["state"] == "queued"

    viewer = "viewer-credential-for-console-tests"
    service.change_grant(TOKEN, "viewer", ["read"], viewer)
    assert service.workspace_status(viewer)["permissions"] == ["read"]
    assert len(service.list_runs(viewer)["runs"]) == 3
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.workspace_status("not-a-granted-token")
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.epoch(viewer)

    # A restored snapshot leaves inspection to administrators.
    with service.storage.transaction() as (conn, _, _):
        old_head = service.storage.db_head(conn)
    service.cancel(TOKEN, third["id"])
    with service.storage.connect() as conn:
        conn.execute(
            "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
            (Jsonb(old_head), service.workspace),
        )
    status = service.workspace_status(TOKEN)
    assert status["verified"] is False
    assert status["recoveryStatus"] == "unverified_snapshot"
    assert service.list_runs(TOKEN)["recoveryStatus"] == "unverified_snapshot"
    for blocked in [
        lambda: service.workspace_status(viewer),
        lambda: service.recipes(TOKEN),
        lambda: service.preview_revision(TOKEN, RECIPE, revision),
    ]:
        with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
            blocked()
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.list_runs(viewer)


def test_grants_and_audit_are_visible_only_to_administrators(tmp_path):
    service, _, _ = environment(tmp_path)
    viewer_token = "viewer-token-for-isolated-tests-test-secret"
    service.change_grant(TOKEN, "viewer", ["read"], viewer_token, "viewer@example.test")
    service.change_grant(
        TOKEN, "mailer", ["execute", "read"], None, "Mail@Example.test"
    )
    grants = service.list_grants(TOKEN)["grants"]
    assert [grant["actor"] for grant in grants] == ["mailer", "operator", "viewer"]
    assert grants[0] == {
        "actor": "mailer",
        "kind": "user",
        "permissions": ["read", "execute"],
        "email": "mail@example.test",
        "token": False,
    }
    assert grants[2]["token"] is True and grants[2]["email"] == "viewer@example.test"
    assert all("token_hash" not in grant for grant in grants)
    for operation in (service.list_grants, service.list_audit):
        with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
            operation(viewer_token)

    events = service.list_audit(TOKEN)["events"]
    assert [event["action"] for event in events] == [
        "grant",
        "grant",
        "connections-apply",
    ]
    assert events[0]["actor"] == "operator"
    assert events[0]["details"]["target"] == "mailer"
    assert events[0]["details"]["permissions"] == ["execute", "read"]
    first = service.list_audit(TOKEN, limit=2)
    assert [event["id"] for event in first["events"]] == [
        event["id"] for event in events[:2]
    ]
    rest = service.list_audit(TOKEN, limit=2, before=first["next"])
    assert [event["id"] for event in rest["events"]] == [events[2]["id"]]
    assert rest["next"] is None
    only = service.list_audit(TOKEN, action="connections-apply")["events"]
    assert [event["id"] for event in only] == [events[2]["id"]]
    with pytest.raises(Diagnostic, match="INVALID_REQUEST"):
        service.list_audit(TOKEN, limit=0)
    with pytest.raises(Diagnostic, match="AUDIT_EVENT_NOT_FOUND"):
        service.list_audit(TOKEN, before="missing")


def test_a_state_file_that_cannot_be_read_is_left_as_it_is(tmp_path, monkeypatch):
    service, _, _ = environment(tmp_path)
    path = service.storage.state_path
    before, read = path.read_bytes(), Path.read_bytes

    def refuse(self):
        if self == path:
            raise PermissionError(13, "Permission denied")
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    with pytest.raises(Diagnostic, match="HISTORY_STATE_UNREADABLE"):
        service.connections(TOKEN)
    monkeypatch.undo()
    assert path.read_bytes() == before
    # Readable again, the history verifies with nothing to acknowledge.
    status = service.workspace_status(TOKEN)
    assert status["verified"] and not status["paused"]


def test_a_grant_change_keeps_what_it_leaves_out(tmp_path):
    service, _, _ = environment(tmp_path)
    service.change_grant(
        TOKEN, "runner", ["read", "execute"], "runner-token-for-grant-tests-test-secret"
    )
    replacement = "replacement-token-for-grant-tests-test-secret"
    changed = service.change_grant(TOKEN, "runner", None, replacement)
    assert changed["permissions"] == ["read", "execute"]
    assert service.epoch(replacement)["epoch"]
    assert service.change_grant(TOKEN, "runner", [])["permissions"] == []
    # A new actor given no permissions has none.
    added = service.change_grant(TOKEN, "new", None, "new-token-for-grant-tests-test-secret")
    assert added["permissions"] == []


def test_the_last_administrator_with_a_token_keeps_administer(tmp_path):
    service, _, _ = environment(tmp_path)
    # Grants are changed from the CLI, so an email sign-in doesn't count.
    service.change_grant(TOKEN, "mailer", ["administer"], None, "mail@example.test")
    for permissions in ([], ["read"]):
        with pytest.raises(Diagnostic, match="LAST_ADMINISTRATOR"):
            service.change_grant(TOKEN, "operator", permissions)
    rotated = "rotated-operator-token-for-tests-test-secret"
    changed = service.change_grant(TOKEN, "operator", None, rotated)
    assert changed["permissions"] == ["read", "publish", "execute", "administer"]
    second = "second-administrator-token-for-tests-test-secret"
    service.change_grant(rotated, "second", ["administer"], second)
    changed = service.change_grant(second, "operator", ["read"])
    assert changed["permissions"] == ["read"]


def test_a_caller_is_refused_before_their_request_costs_work(tmp_path, monkeypatch):
    service, *_ = environment(tmp_path)
    lock = service.resolve(TOKEN, RECIPE, SOURCE, "new")["lock"]
    service.change_grant(TOKEN, "viewer", ["read"], "viewer-token-for-tests-test-secret")
    worked = []

    def work(*args, **kwargs):
        worked.append(True)
        raise AssertionError("Worked for a caller who was not authorized")

    # What each request costs: a manifest's schemas, a source and a lock.
    monkeypatch.setattr(Draft202012Validator, "check_schema", work)
    monkeypatch.setattr("orcheo.service.Compiler", work)
    monkeypatch.setattr("orcheo.service.check_lock", work)
    manifest = {
        "package": "extra",
        "version": "1",
        "tools": {
            "tool": {
                "effect": "read",
                "summary": "s",
                "example": "e",
                "policy": "p",
                "decoder": "json",
                "upstreamFingerprint": "0" * 64,
                "arguments": {"type": "object", "properties": {}},
                "result": {},
            }
        },
    }
    for token in ("not-a-token", "viewer-token-for-tests-test-secret"):
        for operation in (
            lambda: service.register_package(token, manifest),
            lambda: service.resolve(token, RECIPE, SOURCE, "new"),
            lambda: service.publish(
                token, RECIPE, SOURCE, "new", lock, None, {}, lock["planDigest"]
            ),
        ):
            with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
                operation()
    assert not worked


def test_a_removed_local_connection_stays_out_of_checks_and_the_file(tmp_path):
    service, connections, _ = environment(tmp_path)
    published = publish(service)
    compatibility(service)
    source = connections[0]
    with pytest.raises(Diagnostic, match="LOCAL_CONNECTION_HOST_MANAGED"):
        service.remotes.remove(TOKEN, source["id"], dry_run=True)
    with pytest.raises(Diagnostic, match="LOCAL_CONNECTION_HOST_MANAGED"):
        service.remotes.remove(TOKEN, source["id"])
    preview = service.remotes.remove(TOKEN, source["id"], dry_run=True, host_local=True)
    assert [item["revision"] for item in preview["blocked"]] == [published["revision"]]
    service.remotes.remove(TOKEN, source["id"], accept=preview["impactDigest"], host_local=True)
    assert [item["alias"] for item in service.connections(TOKEN)] == [
        "browser", "docs", "filesystem", "inference"
    ]

    # A file that still lists it can't bring it back; one without it applies.
    with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
        service.connections_apply(TOKEN, connections, True)
    service.connections_apply(TOKEN, connections[1:], False)

    # A runtime check neither tests it nor reports its revisions.
    admin = lambda conn: service.authorize(conn, TOKEN, "administer")
    service.storage.pause(admin, True)
    result = runtime_check(service, TOKEN, synthetic=True)
    service.storage.pause(admin, False)
    assert result["contractTestsPassed"]
    assert published["revision"] not in result["blocked"]
    with service.storage.transaction() as (conn, _, _):
        record = service.revision(conn, RECIPE, published["revision"])
        with pytest.raises(Diagnostic, match="CONNECTION_REMOVED"):
            service.executable(conn, record)


def test_host_removes_profile_and_connection(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from orcheo.server_registration import remove_server

    profile = "sample_" + new_id()
    service, connections, _ = environment(tmp_path, sample_profile=profile)
    profile_file = tmp_path / "profiles.json"
    profile_file.write_text(json.dumps({"profiles": service.profiles}))
    monkeypatch.setenv("ORCHEO_PROFILES", str(profile_file))
    monkeypatch.setenv("ORCHEO_TOKEN", TOKEN)
    monkeypatch.setattr("orcheo.cli.local_service", lambda *a, **kw: service)
    args = SimpleNamespace(name=profile, workspace=service.workspace, connection_id=None,
                           keep_profile=False, development=True, dry_run=True, yes=True,
                           accept_impact=None)
    preview = remove_server(args)
    assert preview["connectionId"] == connections[0]["id"]
    assert profile in json.loads(profile_file.read_text())["profiles"]
    args.dry_run = False
    result = remove_server(args)
    assert result["removed"] and result["restartServices"]
    assert profile not in json.loads(profile_file.read_text())["profiles"]
    assert "sample" not in [item["package"] for item in service.connections(TOKEN)]
