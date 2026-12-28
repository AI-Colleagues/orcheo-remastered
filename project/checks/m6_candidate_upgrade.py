"""Run the M6 candidate-upgrade drill against an isolated test schema.

Run on the Orcheo host as its service account with the workspace environment
loaded and ORCHEO_M6_CANDIDATE_DRILL=1. The account must be able to create
schemas in the configured PostgreSQL database. The drill copies /opt/orcheo's
runtime, uses synthetic MCP peers and a loopback API, and removes its unique
schema and temporary files on exit. It never changes the production runtime.
Set ORCHEO_M6_TEST_BROKER_URL to a disposable Redis broker for Celery.

A synthetic adapter refactor and injected regressions exercise the upgrade
mechanism. This does not install a newer LangGraph distribution.
"""

import json

WORKER_LAUNCHER = """from orcheo.cli import local_service
from orcheo.workflow_tasks import serve_worker
serve_worker(local_service(), synthetic=True)
"""


def candidate_worker_commands(python):
    """Commands for the isolated worker and its matching Beat process."""
    return (
        [python, "-c", WORKER_LAUNCHER],
        [python, "-m", "orcheo.cli", "beat"],
    )


def candidate_fixtures(directory, bindings, path):
    """Adapt example fixtures to the synthetic candidate's local contracts."""
    result = {}
    for file in directory.glob("*.json"):
        value = json.loads(file.read_text())
        for step in value.get("steps", {}).values():
            target = step.get("expectTarget")
            if target and target["tool"] == "github_oauth.get_latest_release":
                target.update(tool="sample.get_latest_release", version="1.0.0")
                # The local sample validates a null body at fetch, before save.
                if step["returns"].get("body", "") is None:
                    value["expectFailure"] = {
                        "code": "INVALID_NODE_RESULT",
                        "step": "fetch",
                        "path": "/steps/fetch/result/body",
                    }
            if target and target.get("connection"):
                target["connectionId"] = next(
                    b["id"] for b in bindings if b["alias"] == target["connection"]
                )
            args = step.get("expectArgs", {})
            if args.get("path") == "/exports/latest.md":
                args["path"] = path
        result[file.name] = value
    return result


def main():
    import os

    if os.environ.get("ORCHEO_M6_CANDIDATE_DRILL") != "1":
        raise SystemExit("Set ORCHEO_M6_CANDIDATE_DRILL=1 to run the isolated drill.")
    if not os.environ.get("ORCHEO_M6_TEST_BROKER_URL"):
        raise SystemExit("Set ORCHEO_M6_TEST_BROKER_URL to a disposable Redis broker.")

    import os
    import shutil
    import socket
    import subprocess
    import sys
    import tempfile
    import time
    import traceback
    import urllib.error
    import urllib.request
    import uuid
    from pathlib import Path

    import psycopg
    from cryptography.fernet import Fernet
    from psycopg import sql

    base_dsn = os.environ["ORCHEO_DSN"]
    schema = "m6_upgrade_" + uuid.uuid4().hex
    db = psycopg.connect(base_dsn, autocommit=True)
    created = False
    api_proc = worker = beat = None
    stage = "setup"

    def note(name, **details):
        print(json.dumps({"check": name, **details}), flush=True)

    def stop(proc):
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)

    def request(method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            url + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + env["ORCHEO_TOKEN"],
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            return json.load(error)

    def ok(method, path, body=None):
        result = request(method, path, body)
        if not result.get("ok"):
            raise RuntimeError(
                "API "
                + path
                + " "
                + str([d.get("code") for d in result.get("diagnostics", [])])
            )
        return result["data"]

    def cli(*args):
        p = subprocess.run(
            [sys.executable, "-m", "orcheo.cli", *args, "--json"],
            env=env,
            cwd=work,
            capture_output=True,
            text=True,
            timeout=180,
        )
        try:
            result = json.loads(p.stdout)
        except ValueError:
            raise RuntimeError(
                "CLI output " + str(args[:2]) + " exit " + str(p.returncode)
            )
        if p.returncode:
            raise RuntimeError(
                "CLI "
                + str(args[:2])
                + " "
                + str([d.get("code") for d in result.get("diagnostics", [])])
            )
        return result["data"]

    def start_api():
        nonlocal api_proc
        api_proc = subprocess.Popen(
            [sys.executable, "-m", "orcheo.cli", "serve", "--synthetic"],
            env=env,
            cwd=work,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(150):
            if api_proc.poll() is not None:
                raise RuntimeError("API exited")
            try:
                if request("GET", "/workspace").get("ok"):
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.2)
        raise RuntimeError("API readiness timeout")

    def start_worker():
        nonlocal worker, beat
        worker_command, beat_command = candidate_worker_commands(sys.executable)
        beat = subprocess.Popen(
            beat_command, env=env, cwd=work,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        worker = subprocess.Popen(
            worker_command,
            env=env,
            cwd=work,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def stop_worker():
        nonlocal worker, beat
        stop(beat)
        beat = None
        stop(worker)
        worker = None

    def pause():
        ok("POST", "/workspace/pause", {})

    def resume():
        ok("POST", "/workspace/resume", {})

    def restart_api():
        nonlocal api_proc
        stop(api_proc)
        api_proc = None
        start_api()

    def check():
        return ok("POST", "/runtime/check", {})

    def publish(source, base, fixtures):
        resolved = ok(
            "POST", "/recipes/release-notes/resolve", {"source": source, "base": base}
        )
        result = ok(
            "POST",
            "/recipes/release-notes/revisions",
            {
                "source": source,
                "base": base,
                "lock": resolved["lock"],
                "accepted": resolved["planDigest"],
                "planDigest": resolved["planDigest"],
                "fixtures": fixtures,
            },
        )
        revision = result["revision"]
        approval = ok(
            "POST", "/recipes/release-notes/revisions/" + revision + "/preview", {}
        )["approval"]
        return revision, approval

    def submit(rev, approval, wait=True, refusal=None):
        epoch = ok("GET", "/workspace/epoch")["epoch"]
        body = {
            "recipe": "release-notes",
            "revision": rev,
            "inputs": {"owner": "acme", "repo": "widget"},
            "writes": ["save"],
            "approval": approval,
            "key": epoch + ":" + uuid.uuid4().hex,
        }
        reply = request("POST", "/runs", body)
        if refusal:
            codes = [d.get("code") for d in reply.get("diagnostics", [])]
            if reply.get("ok") or refusal not in codes:
                raise RuntimeError("expected " + refusal + " got " + str(codes))
            return
        if not reply.get("ok"):
            raise RuntimeError(
                "submit refused "
                + str([d.get("code") for d in reply.get("diagnostics", [])])
            )
        run = reply["data"]
        if not wait:
            return run
        return settle(run["id"])

    def settle(run_id):
        for _ in range(240):
            r = ok("GET", "/runs/" + run_id)
            if r["state"] not in ("queued", "running"):
                return r
            time.sleep(0.25)
        raise RuntimeError("run timeout")

    def apply(bindings):
        body = {"connections": bindings, "dryRun": True}
        impact = ok("POST", "/connections", body)
        body["dryRun"] = False
        if impact.get("blocked"):
            body["acceptImpact"] = impact["impactDigest"]
        return ok("POST", "/connections", body)

    try:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        created = True
        with tempfile.TemporaryDirectory(prefix="orcheo-m6-upgrade-") as tmp:
            work = Path(tmp)
            shutil.copytree(
                "/opt/orcheo/src/orcheo",
                work / "src/orcheo",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            storage = work / "src/orcheo/storage.py"
            text = storage.read_text()
            cls = """class TestConnection(psycopg.Connection):
    def execute(self, query, *args, **kwargs):
        if not self.autocommit:
            schema = os.environ["ORCHEO_TEST_SCHEMA"]
            super().execute("SELECT set_config('search_path', %s, true)", (schema,))
            row = super().execute("SELECT current_schema() AS name").fetchone()
            if row["name"] != schema:
                raise RuntimeError("Test schema isolation failed")
        return super().execute(query, *args, **kwargs)

"""
            assert (
                text.count("class Storage:") == 1
                and text.count("conn = psycopg.connect(self.dsn") == 1
            )
            text = text.replace("class Storage:", cls + "class Storage:", 1).replace(
                "conn = psycopg.connect(self.dsn",
                "conn = TestConnection.connect(self.dsn",
                1,
            )
            storage.write_text(text)
            fake = work / "fake.py"
            shutil.copyfile("/opt/orcheo/tests/fake_mcp.py", fake)
            candidate = work / "fake-patched.py"
            candidate.write_text(fake.read_text() + "\n# Compatible candidate build\n")
            exports = work / "exports"
            tests = work / "test-exports"
            exports.mkdir()
            tests.mkdir()
            profiles = work / "profiles.json"

            def profile(package, artifact):
                normal = [
                    sys.executable,
                    str(artifact),
                    package,
                    str(exports),
                    "normal",
                ]
                test = [sys.executable, str(artifact), package, str(tests), "normal"]
                if package == "sample":
                    cases = {
                        "sample.get_latest_release": [
                            {
                                "args": {"owner": "acme", "repo": "widget"},
                                "expect": {
                                    "tag_name": "v2.1.0",
                                    "body": "Improved search.",
                                },
                            },
                            {
                                "args": {"owner": "acme", "repo": "missing"},
                                "expectError": "MCP_TOOL_ERROR",
                            },
                        ]
                    }
                else:
                    cases = {
                        "filesystem.write_file": [
                            {
                                "args": {
                                    "path": "/exports/contract.md",
                                    "content": "Test",
                                },
                                "expect": "File written",
                            },
                            {
                                "args": {"path": "/exports/deny.md", "content": "Test"},
                                "expectError": "MCP_TOOL_ERROR",
                            },
                        ]
                    }
                return {
                    "package": package,
                    "synthetic": True,
                    "artifacts": [str(artifact)],
                    "command": normal,
                    "testCommand": test,
                    "timeout": 15,
                    "contractTests": cases,
                }

            prof = {
                "profiles": {
                    "sample": profile("sample", fake),
                    "filesystem": profile("filesystem", fake),
                }
            }
            profiles.write_text(json.dumps(prof))
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            url = "http://127.0.0.1:" + str(port)
            env = {
                "PATH": "/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "HOME": tmp,
                "PYTHONPATH": str(work / "src"),
                "PYTHONDONTWRITEBYTECODE": "1",
                "ORCHEO_DSN": base_dsn,
                "ORCHEO_BROKER_URL": os.environ["ORCHEO_M6_TEST_BROKER_URL"],
                "ORCHEO_WORKSPACE": "m6_" + uuid.uuid4().hex,
                "ORCHEO_TEST_SCHEMA": schema,
                "ORCHEO_STATE_DIR": str(work / "state"),
                "ORCHEO_PROFILES": str(profiles),
                "ORCHEO_PAYLOAD_KEY": Fernet.generate_key().decode(),
                "ORCHEO_TOKEN": uuid.uuid4().hex + uuid.uuid4().hex,
                "ORCHEO_PORT": str(port),
                "ORCHEO_URL": url,
                "ORCHEO_PUBLIC_URL": url,
            }
            env.update({k: v for k, v in os.environ.items() if k.startswith("PG")})
            env["HOME"] = os.environ.get("HOME", tmp)
            stage = "initialize isolated workspace"
            debug_init = """import os, traceback
try:
 from orcheo.cli import local_service
 from orcheo.service import token_hash
 s=local_service()
 s.storage.initialize("operator",token_hash(os.environ["ORCHEO_TOKEN"]),["read","publish","execute","administer"])
except Exception as e:
 print(type(e).__name__, getattr(e, "sqlstate", None), [(os.path.basename(f.filename),f.lineno,f.name) for f in traceback.extract_tb(e.__traceback__)[-5:]])
 raise SystemExit(1)
"""
            init = subprocess.run(
                [sys.executable, "-c", debug_init],
                env=env,
                cwd=work,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if init.returncode:
                raise RuntimeError("initialization " + init.stdout.strip())
            start_api()
            cli("packages", "apply", "/opt/orcheo/tests/data/sample.json", "--recommend")
            bindings = []
            for package, alias, tool, policy in [
                (
                    "sample",
                    "source",
                    "sample.get_latest_release",
                    {},
                ),
                (
                    "filesystem",
                    "docs",
                    "filesystem.write_file",
                    {"extensions": [".md"]},
                ),
            ]:
                discovery = cli("servers", "discover", package, "--synthetic")
                found = discovery["tools"][0]
                bindings.append(
                    {
                        "id": ok("GET", "/connections/new-id")["id"],
                        "alias": alias,
                        "package": package,
                        "profile": package,
                        "build": discovery["build"],
                        "enabled": True,
                        "allowedTools": [tool],
                        "contracts": {tool: found["fingerprint"]},
                        "policy": policy,
                    }
                )
            apply(bindings)
            pause()
            initial = check()
            assert initial["contractTestsPassed"]
            resume()
            stage = "publish and run two revisions"
            source = Path("/opt/orcheo/project/examples/release.py").read_text().replace(
                'tool("github_oauth.get_latest_release", connection=',
                'tool("sample.get_latest_release", version="1.0.0", connection=',
            )

            def fixtures(path):
                return candidate_fixtures(
                    Path("/opt/orcheo/project/examples/fixtures"), bindings, path
                )

            first, a1 = publish(source, "new", fixtures("/exports/latest.md"))
            second, a2 = publish(
                source.replace("/exports/latest.md", "/exports/release.md"),
                first,
                fixtures("/exports/release.md"),
            )
            start_worker()
            assert submit(first, a1)["state"] == "succeeded"
            assert submit(second, a2)["state"] == "succeeded"
            assert (exports / "latest.md").read_text() == "Improved search."
            assert (exports / "release.md").read_text() == "Improved search."
            note("baseline", revisions=2, runs="succeeded")
            stage = "compatible patched server"
            stop_worker()
            pause()
            stop(api_proc)
            api_proc = None
            prof["profiles"]["filesystem"] = profile("filesystem", candidate)
            profiles.write_text(json.dumps(prof))
            start_api()
            build = cli("build-digest", "filesystem")["build"]
            assert build != bindings[1]["build"]
            approved = ok("POST", "/servers/filesystem/approve", {"build": build})
            assert approved["approved"] and approved["contractTestsPassed"]
            assert set(approved["checkedRevisions"]) >= {first, second}
            bindings[1]["build"] = build
            resume()
            start_worker()
            assert (
                submit(first, a1)["state"] == "succeeded"
                and submit(second, a2)["state"] == "succeeded"
            )
            note("compatible_server_build", approved=True, checked=2)
            stage = "missing fixture evidence"
            stop_worker()
            payload = """from orcheo.cli import local_service
import sys
s=local_service()
with s.storage.transaction(write=True) as (c,st,v):
 r=s.revision(c,"release-notes",sys.argv[1])
 key=s.evidence_key(r,s.build_map(c,r,allow_disabled=True))
 c.execute("DELETE FROM evidence WHERE workspace_id=%s AND kind='fixture' AND id=%s",(s.workspace,key))
"""
            subprocess.run(
                [sys.executable, "-c", payload, second],
                env=env,
                cwd=work,
                check=True,
                capture_output=True,
                timeout=30,
            )
            submit(second, a2, refusal="FIXTURE_EVIDENCE_REQUIRED")
            pause()
            restored = check()
            assert not restored["blocked"]
            resume()
            start_worker()
            assert submit(second, a2)["state"] == "succeeded"
            note(
                "missing_evidence",
                submission="blocked",
                recheck="passed",
                run="succeeded",
            )
            stage = "disabled connection"
            stop_worker()
            pause()
            bindings[1]["enabled"] = False
            apply(bindings)
            disabled = check()
            assert set(disabled["checkedRevisions"]) >= {first, second}
            bindings[1]["enabled"] = True
            apply(bindings)
            assert not check()["blocked"]
            resume()
            start_worker()
            assert submit(first, a1)["state"] == "succeeded"
            note("disabled_connection", checked=2, reenabled_run="succeeded")
            stage = "compatible adapter candidate"
            stop_worker()
            pause()
            stop(api_proc)
            api_proc = None
            runtime = work / "src/orcheo/runtime.py"
            baseline_runtime = runtime.read_text()
            old = """        with tracing_context(enabled=False):
            result = await graph.compile().ainvoke(
                {names[key]: value for key, value in inputs.items()},"""
            new = """        graph_inputs = {names[key]: value for key, value in inputs.items()}
        with tracing_context(enabled=False):
            result = await graph.compile().ainvoke(
                graph_inputs,"""
            assert old in baseline_runtime
            runtime.write_text(baseline_runtime.replace(old, new, 1))
            start_api()
            compatible = check()
            assert (
                compatible["runtime"] != initial["runtime"]
                and compatible["contractTestsPassed"]
            )
            assert not compatible["blocked"] and {first, second} <= set(
                compatible["checkedRevisions"]
            )
            resume()
            start_worker()
            assert (
                submit(first, a1)["state"] == "succeeded"
                and submit(second, a2)["state"] == "succeeded"
            )
            note(
                "compatible_adapter_candidate",
                runtime_changed=True,
                checked=2,
                runs="succeeded",
            )
            stage = "regressing runtime candidate"
            stop_worker()
            queued = submit(second, a2, wait=False)
            pause()
            stop(api_proc)
            api_proc = None
            runtime = work / "src/orcheo/runtime.py"
            original = runtime.read_text()
            start = original.index("async def execute(")
            index = original.index("    if plan[", start)
            regression = """    if plan.get("steps", {}).get("save", {}).get("args", {}).get("path") == "/exports/release.md":
        raise Diagnostic("CANDIDATE_FIXTURE_REGRESSION")
"""
            runtime.write_text(original[:index] + regression + original[index:])
            start_api()
            bad = check()
            assert (
                bad["contractTestsPassed"]
                and second in bad["blocked"]
                and first not in bad["blocked"]
            )
            resume()
            start_worker()
            failed = settle(queued["id"])
            assert failed["state"] == "failed"
            steps = failed["steps"]
            assert not any(
                v.get("state") == "succeeded"
                for v in (steps.values() if isinstance(steps, dict) else steps)
            )
            assert submit(first, a1)["state"] == "succeeded"
            submit(second, a2, refusal="FIXTURE_EVIDENCE_REQUIRED")
            note(
                "fixture_regression",
                affected_blocked=True,
                unaffected_run="succeeded",
                queued_run="failed_before_calls",
            )
            stage = "raw decoder regression"
            stop_worker()
            pause()
            stop(api_proc)
            api_proc = None
            runtime.write_text(original)
            mcp = work / "src/orcheo/mcp.py"
            original_mcp = mcp.read_text()
            changed = original_mcp.replace(
                '"tag_name": value["tag_name"]', '"tag_name": "regressed-tag"', 1
            )
            assert changed != original_mcp
            mcp.write_text(changed)
            start_api()
            drift = check()
            assert not drift["contractTestsPassed"] and {first, second} <= set(
                drift["blocked"]
            )
            note("raw_decoder_regression", contract_tests="failed", blocked=2)
            stage = "recover baseline"
            stop(api_proc)
            api_proc = None
            mcp.write_text(original_mcp)
            start_api()
            recovered = check()
            assert recovered["contractTestsPassed"] and not recovered["blocked"]
            resume()
            start_worker()
            assert (
                submit(first, a1)["state"] == "succeeded"
                and submit(second, a2)["state"] == "succeeded"
            )
            note("recovered", contract_tests="passed", runs=2)
            stop_worker()
            stop(api_proc)
            api_proc = None
    except BaseException as e:
        note(
            "FAILED",
            stage=stage,
            error=type(e).__name__,
            detail=str(e) if isinstance(e, (AssertionError, RuntimeError)) else "",
            line=traceback.extract_tb(e.__traceback__)[-1].lineno,
        )
        sys.exit(1)
    finally:
        stop_worker()
        stop(api_proc)
        if created:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
            note("cleanup", isolated_schema_removed=True)
        db.close()


if __name__ == "__main__":
    main()
