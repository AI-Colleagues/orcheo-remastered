"""Built-in server contracts, confinement, and workspace credential binding."""

import json
import os
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from orcheo import bundled, builtin_filesystem, inference_mcp
from orcheo.catalog import Catalog
from orcheo.core import Diagnostic
from orcheo.service import Service
from orcheo.worker import enforce_policy


def test_builtin_manifests_and_offline_probes(tmp_path):
    catalog = Catalog()
    assert catalog.manifests[("inference", "1.0.0")] == inference_mcp.manifest()
    for name in ("filesystem", "inference"):
        binding = bundled.connection_for(name)
        assert binding["id"] == "builtin_" + name
        assert binding["kind"] == "builtin"
        assert bundled.probe_server(binding, SimpleNamespace(), synthetic=True)
        for tool in binding["allowedTools"]:
            manifest, contract = catalog.resolve(tool)
            assert manifest["version"] == bundled.SERVERS[name]
            assert contract["effect"] == "write"


def test_filesystem_writes_only_directly_inside_its_export(tmp_path):
    root = tmp_path / "exports"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("unchanged")
    (root / "link.md").symlink_to(outside)
    assert builtin_filesystem.write_file(root, {"path": "/exports/link.md", "content": "new"}) == (
        "Successfully wrote to /exports/link.md"
    )
    assert outside.read_text() == "unchanged"
    assert not (root / "link.md").is_symlink()
    assert (root / "link.md").read_text() == "new"
    for path in ("/exports/../outside.md", "/exports/..", "/exports/.", "/tmp/a.md",
                 "/exports/a/b.md", "/exports/a\\b.md", "/exports/a\x00.md"):
        with pytest.raises(ValueError):
            builtin_filesystem.write_file(root, {"path": path, "content": "bad"})
    with pytest.raises(ValueError):
        builtin_filesystem.write_file(root, {"path": "/exports/a.md", "content": "  "})
    with pytest.raises(Diagnostic, match="DESTINATION_DENIED"):
        enforce_policy(bundled.connection_for("filesystem"), {}, {"path": "/exports/a.exe"})


def test_export_directories_are_private_and_not_symlinks(tmp_path):
    storage = SimpleNamespace(directory=tmp_path, workspace="one")
    first = bundled.export_directory(storage)
    assert first == tmp_path / "one.exports" and first.stat().st_mode & 0o077 == 0
    second = bundled.export_directory(SimpleNamespace(directory=tmp_path, workspace="two"))
    assert second != first
    (tmp_path / "bad.exports").symlink_to(first, target_is_directory=True)
    with pytest.raises(Diagnostic, match="EXPORT_VOLUME_REQUIRED"):
        bundled.export_directory(SimpleNamespace(directory=tmp_path, workspace="bad"))


def test_inference_launch_requires_a_scoped_secret(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-synthetic-value")
    binding = bundled.connection_for("inference")
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        bundled.launch_server(binding, None, synthetic=True)
    _, env = bundled.launch_server(binding, None, synthetic=True, credential="workspace-value")
    assert env["OPENAI_API_KEY"] == "workspace-value"
    _, offline = bundled.launch_server(binding, None, synthetic=True, testing=True)
    assert "OPENAI_API_KEY" not in offline
    assert os.environ["OPENAI_API_KEY"] == "ambient-synthetic-value"


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_builtin_connections_and_secret_binding_are_workspace_scoped(tmp_path):
    from test_service import TOKEN, environment

    original, _, _ = environment(tmp_path)
    service = Service(original.storage, Fernet.generate_key(), original.profiles,
                      runtime="builtin-test", credential_key=Fernet.generate_key())
    reader = "reader-synthetic-token-for-builtin-tests"
    service.change_grant(TOKEN, "reader", ["read"], reader)
    views = {item["alias"]: item for item in service.connections(TOKEN)}
    assert views["filesystem"]["kind"] == "builtin"
    assert views["inference"]["kind"] == "builtin" and views["inference"]["secretBindable"]
    secret = service.workspace_secrets.change(TOKEN, name="openai", value="synthetic-key")["id"]
    id = views["inference"]["id"]
    with pytest.raises(Diagnostic, match="ACCESS_DENIED"):
        service.bind_connection_secret(reader, id, secret, True)
    preview = service.bind_connection_secret(TOKEN, id, secret, True)
    service.bind_connection_secret(TOKEN, id, secret, False, preview["impactDigest"])
    with service.storage.transaction() as (conn, _, _):
        bound = service.connection(conn, id)
        assert bound["secretId"] == secret and bound["policyVersion"] != "1"
        assert service.workspace_secrets.resolve(conn, bound) == "synthetic-key"
        from orcheo.doctor import Report, check_connections

        report = Report()
        check_connections(report, {"ORCHEO_PROFILES": "synthetic"}, service.profiles,
                          conn, service.workspace)
        assert any(c["status"] == "pass" and c.get("detail", {}).get("builtin") == "inference"
                   for c in report.checks)
    assert "synthetic-key" not in json.dumps(service.connections(TOKEN))
    service.workspace_secrets.change(TOKEN, id=secret, value="rotated-key")
    with service.storage.transaction() as (conn, _, _):
        assert service.workspace_secrets.resolve(conn, service.connection(conn, id)) == "rotated-key"
    service.workspace_secrets.change(TOKEN, id=secret, revoke=True)
    with service.storage.transaction() as (conn, _, _):
        with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
            service.workspace_secrets.resolve(conn, service.connection(conn, id))
        report = Report()
        check_connections(report, {"ORCHEO_PROFILES": "synthetic"}, service.profiles,
                          conn, service.workspace)
        assert any(c.get("code") == "WORKSPACE_SECRET_UNAVAILABLE" for c in report.checks)

    from orcheo.core import new_id
    from orcheo.service import token_hash
    from orcheo.storage import Storage

    other_storage = Storage(original.storage.dsn, "other_" + new_id(), tmp_path / "other")
    other_storage.initialize("operator", token_hash(TOKEN), ["read", "administer"])
    other = Service(other_storage, Fernet.generate_key(), runtime="builtin-test",
                    credential_key=Fernet.generate_key())
    with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
        other.bind_connection_secret(TOKEN, id, secret, True)
    with other_storage.transaction() as (conn, _, _):
        assert "secretId" not in other.connection(conn, id)


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_builtin_filesystem_publishes_checks_and_runs(tmp_path):
    from orcheo.compatibility import runtime_check
    from orcheo.compiler import approval
    from orcheo.core import new_id
    from orcheo.worker import Worker
    from test_service import TOKEN, environment

    service, _, _ = environment(tmp_path)
    source = '''
from orcheo import END, START, Input, StateGraph, state, tool
write = tool("filesystem.write_file")
graph = StateGraph(inputs={"text": Input(str)})
graph.add_node("save", write(path="/exports/result.md", content=state.text))
graph.add_edge(START, "save")
graph.add_edge("save", END)
workflow = graph.compile(name="builtin-export", output={"result": state.save})
'''
    resolved = service.resolve(TOKEN, "builtin-export", source, "new")
    lock = resolved["lock"]
    pin = lock["plan"]["steps"]["save"]["pin"]
    assert pin["connectionId"] == "builtin_filesystem"
    fixture = {"inputs": {"text": "hello"}, "steps": {"save": {
        "expectTarget": {"tool": "filesystem.write_file", **{
            key: pin[key] for key in ("version", "connection", "connectionId")}},
        "expectArgs": {"path": "/exports/result.md", "content": "hello"},
        "returns": "Successfully wrote to /exports/result.md",
    }}, "expectCalls": ["save"], "expectOutputs": {
        "result": "Successfully wrote to /exports/result.md"}}
    published = service.publish(TOKEN, "builtin-export", source, "new", lock,
                                resolved["planDigest"], {"write.json": fixture}, resolved["planDigest"])
    service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), True)
    check = runtime_check(service, TOKEN, synthetic=True)
    assert check["contractTestsPassed"] and not check["blocked"]
    service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), False)
    revision = published["revision"]
    reviewed = approval(service.workspace, "builtin-export", revision, published["planDigest"])
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    run = service.submit(TOKEN, "builtin-export", revision, {"text": "hello"}, ["save"], reviewed, key)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert worker.run_once()
    assert service.get_run(TOKEN, run["id"])["state"] == "succeeded"
    assert (service.storage.directory / (service.workspace + ".exports") / "result.md").read_text() == "hello"


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL")
def test_builtin_inference_binding_and_rotation_use_offline_server(tmp_path, monkeypatch):
    from orcheo.compatibility import runtime_check
    from orcheo.compiler import approval
    from orcheo.core import new_id
    from orcheo.worker import Worker
    from test_service import TOKEN, environment

    original, _, _ = environment(tmp_path)
    service = Service(original.storage, Fernet.generate_key(), original.profiles,
                      runtime="builtin-test", credential_key=Fernet.generate_key())
    secret = service.workspace_secrets.change(TOKEN, name="openai", value="synthetic-key")["id"]
    binding = bundled.connection_for("inference")["id"]
    service.bind_connection_secret(TOKEN, binding, secret, False)
    source = '''
from orcheo import END, START, Input, StateGraph, state, tool
classify = tool("inference.classify")
graph = StateGraph(inputs={"text": Input(str)})
graph.add_node("classify", classify(text=state.text, labels=[{"label": "music", "description": "Music"}]))
graph.add_edge(START, "classify")
graph.add_edge("classify", END)
workflow = graph.compile(name="builtin-inference", output={"result": state.classify})
'''
    resolved = service.resolve(TOKEN, "builtin-inference", source, "new")
    lock = resolved["lock"]
    pin = lock["plan"]["steps"]["classify"]["pin"]
    result = {"selections": [{"label": "music", "score": 1.0}],
              "scores": [{"label": "music", "score": 1.0}], "provider": "decisions"}
    fixture = {"inputs": {"text": "music"}, "steps": {"classify": {
        "expectTarget": {"tool": "inference.classify", **{
            key: pin[key] for key in ("version", "connection", "connectionId")}},
        "expectArgs": {"text": "music", "labels": [{"label": "music", "description": "Music"}]},
        "returns": result,
    }}, "expectCalls": ["classify"], "expectOutputs": {"result": result}}
    published = service.publish(TOKEN, "builtin-inference", source, "new", lock,
                                resolved["planDigest"], {"classify.json": fixture}, resolved["planDigest"])
    service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), True)
    check = runtime_check(service, TOKEN, synthetic=True)
    assert check["contractTestsPassed"] and not check["blocked"]
    service.storage.pause(lambda conn: service.authorize(conn, TOKEN, "administer"), False)
    service.workspace_secrets.change(TOKEN, id=secret, value="rotated-synthetic-key")

    launch = bundled.launch_server
    seen = []

    def offline(binding_record, storage, **options):
        seen.append(options.get("credential"))
        return launch(binding_record, storage, **{**options, "testing": True})

    monkeypatch.setattr(bundled, "launch_server", offline)
    revision = published["revision"]
    reviewed = approval(service.workspace, "builtin-inference", revision, published["planDigest"])
    key = service.epoch(TOKEN)["epoch"] + ":" + new_id()
    run = service.submit(TOKEN, "builtin-inference", revision, {"text": "music"}, ["classify"], reviewed, key)
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        assert worker.run_once()
    assert service.get_run(TOKEN, run["id"])["outputs"] == {"result": result}
    assert seen == ["rotated-synthetic-key"]
    service.workspace_secrets.change(TOKEN, id=secret, revoke=True)
    with service.storage.transaction() as (conn, _, _):
        record = service.revision(conn, "builtin-inference", revision)
        with pytest.raises(Diagnostic, match="WORKSPACE_SECRET_UNAVAILABLE"):
            service.executable(conn, record)
    replacement = service.workspace_secrets.change(TOKEN, name="replacement", value="other-key")["id"]
    preview = service.bind_connection_secret(TOKEN, binding, replacement, True)
    assert [item["revision"] for item in preview["blocked"]] == [revision]
    service.bind_connection_secret(TOKEN, binding, replacement, False, preview["impactDigest"])
    with service.storage.transaction() as (conn, _, _):
        with pytest.raises(Diagnostic, match="PIN_CONFLICT"):
            service.check_pin(conn, lock["plan"]["steps"]["classify"])
