"""Rerun raw MCP contract tests and stored normalized fixtures."""

from __future__ import annotations

import asyncio

from . import bundled
from .compiler import flat_steps
from .core import Diagnostic, canonical, conflict, digest
from .mcp import StdioSession, build_digest, get_profile, launch, verify_production_tools
from .runtime import check_arguments, check_result, test_fixtures
from .worker import execution_slot


def check_candidate(service, profile_name, candidate_build):
    """Refuse a build that this process's loaded profile doesn't produce."""
    profile = get_profile(service.profiles, profile_name)
    if not profile:
        code = "SERVER_PROFILE_MISSING"
    elif build_digest(profile) != candidate_build:
        code = "SERVER_BUILD_MISMATCH"
    else:
        return
    raise conflict(
        code,
        profile=profile_name,
        hint="Restart the API after changing an existing profile, and take "
        "the digest from orcheo build-digest.",
    )


def binding_contracts(catalog, tool, fingerprint):
    """Test every compatible version, including non-recommended versions."""
    package, _, name = tool.partition(".")
    matches = []
    local_package = any(
        catalog.by_digest[key]["package"] == package for key in catalog.local_manifests
    )
    for manifest in catalog.by_digest.values():
        candidate = manifest["package"]
        # A local connection cannot use a shipped manifest that was never
        # registered locally, even when its package and version coincide.
        if (bundled.reserved(package) and local_package
                and digest(manifest) not in catalog.local_manifests):
            continue
        contract = manifest["tools"].get(name)
        if (
            candidate == package
            and contract
            and contract.get("upstreamFingerprint", fingerprint) == fingerprint
        ):
            matches.append((manifest, contract))
    if not matches:
        raise conflict("CONTRACT_PACKAGE_MISMATCH")
    return matches


def check_contract(service, binding, step, contract, *, synthetic=False):
    profile = get_profile(service.profiles, binding.get("profile"))
    if not profile:
        return False
    if profile.get("schemaOnly"):
        # Check the advertised contract without invoking a tool or loading secrets.
        session = None
        try:
            binding_build = {**binding, "build": binding["build"]}
            command, env = launch(profile, binding_build, testing=True,
                                  synthetic=synthetic, development=getattr(service, "development", False))
            session = StdioSession(command, env, profile.get("timeout", 30))
            session.prepare({step["tool"]: step["pin"]["contractFingerprint"]})
            return True
        except (Diagnostic, OSError, KeyError, TypeError, ValueError):
            return False
        finally:
            if session:
                session.close()
    cases = profile.get("contractTests", {}).get(step["tool"], [])
    if (
        not cases
        or not any("expect" in case for case in cases)
        or not any("expectError" in case for case in cases)
    ):
        return False
    development = getattr(service, "development", False)
    if development and not (profile.get("offlineTestCommand") or profile.get("testCommand")):
        # Contract cases can write. Require a disposable command when there is
        # no sandbox to constrain the production server.
        return False
    session = None
    try:
        command, env = launch(profile, binding, testing=True, synthetic=synthetic,
                              development=development)
        session = StdioSession(command, env, profile.get("timeout", 30))
        expected = {step["tool"]: step["pin"]["contractFingerprint"]}
        session.prepare(expected)
        verify_production_tools(profile, binding, session.schemas, synthetic=synthetic,
                                development=development)
        for case in cases:
            args = case["args"]
            check_arguments(contract, args, "contract")
            if ("expect" in case) == ("expectError" in case):
                return False
            session.prepare(expected)
            try:
                request = session.begin_call(step["tool"], args)
                value = session.call_result(request, step["tool"], contract, args=args)
                check_result(contract, value, "contract")
            except Diagnostic as exc:
                if case.get("expectError") != exc.data["code"]:
                    return False
            else:
                if "expect" not in case or canonical(value) != canonical(
                    case["expect"]
                ):
                    return False
        return True
    except (Diagnostic, OSError, KeyError, TypeError, ValueError):
        return False
    finally:
        if session:
            session.close()


def check_context(service, conn, state):
    """What a check's verdict rests on. The rest of the history, such as the
    firings and deliveries refused while execution is paused, may change while
    the check runs."""

    def rows(query):
        return conn.execute(query, (service.workspace,)).fetchall()

    [resumed] = rows(
        "SELECT count(*) AS n FROM audit WHERE workspace_id=%s AND record->>'action'='resume'"
    )
    return {
        # A loss acknowledged, or execution resumed, even if paused again.
        "epoch": state["committed"]["epoch"],
        "resumes": resumed["n"],
        "connections": {
            row["id"]: row["record"]
            for row in rows("SELECT id,record FROM connections WHERE workspace_id=%s")
        },
        "removedConnections": {
            row["id"] for row in rows(
                "SELECT DISTINCT record->>'connection' AS id FROM audit "
                "WHERE workspace_id=%s AND record->>'action'='connection-remove'"
            )
        },
        "revisions": {
            (row["recipe"], row["id"])
            for row in rows("SELECT recipe,id FROM revisions WHERE workspace_id=%s")
        },
        "deletedWorkflows": {
            row["id"] for row in rows(
                "SELECT id FROM recipes WHERE workspace_id=%s AND deleted_at IS NOT NULL"
            )
        },
        "heads": {
            row["id"]: row["head"] for row in rows(
                "SELECT id,head FROM recipes WHERE workspace_id=%s AND deleted_at IS NULL"
            )
        },
        "recommended": {
            row["package"]: row["version"]
            for row in rows(
                "SELECT package,version FROM recommendations WHERE workspace_id=%s"
            )
        },
    }


def runtime_check(
    service, token, *, synthetic=False, profile_name=None, candidate_build=None
):
    storage = service.storage
    # Authorize before taking the execution slot, whose state is not for
    # callers without administer access.
    with storage.transaction(snapshot=True) as (conn, _, _):
        service.authorize(conn, token, "administer")
    if candidate_build is not None:
        check_candidate(service, profile_name, candidate_build)
    development = getattr(service, "development", False)
    with execution_slot(storage, synthetic=synthetic, development=development):
        with storage.transaction() as (conn, state, _):
            actor = service.authorize(conn, token, "administer")
            if not state["paused"]:
                raise conflict("WORKSPACE_PAUSE_REQUIRED")
            catalog = service.catalog(conn)
            records = service.revisions(conn)
            baseline = check_context(service, conn, state)
            bindings = baseline["connections"]
        selected = {
            id: {**binding, "build": candidate_build}
            if candidate_build and binding.get("profile") == profile_name
            else binding
            for id, binding in bindings.items()
        }
        for name in bundled.SERVERS:
            selected.setdefault(bundled.connection_id(name), bundled.connection_for(name))
        def ignored(step):
            """Whether the pinned manifest is unavailable after the upgrade."""
            pin = step["pin"]
            binding = selected.get(pin["connectionId"], {})
            if binding.get("kind") in ("remote", "builtin") or "custom" in step:
                return False
            try:
                catalog.resolve(step["tool"], pin["version"], pin["manifestDigest"])
            except Diagnostic:
                return True
            return False

        contract_results = {}
        fixture_results = {}
        blocked = []
        superseded = []
        affected = set()
        # What stops the bundled server's Chromium from starting.
        browser = None
        for id, binding in selected.items():
            if binding.get("kind") in ("remote", "builtin") or binding.get("removed"):
                # A provider runs it, the runtime holds it, or nothing runs
                # it: no build to test.
                continue
            if profile_name and binding["profile"] != profile_name:
                continue
            for tool in binding["allowedTools"]:
                try:
                    contracts = binding_contracts(catalog, tool, binding["contracts"][tool])
                except Diagnostic:
                    # An invalid local binding blocks its revisions below.
                    continue
                for manifest, contract in contracts:
                    step = {
                        "tool": tool,
                        "pin": {
                            "manifestDigest": digest(manifest),
                            "contractFingerprint": binding["contracts"][tool],
                        },
                    }
                    key = service.contract_key(binding, step)
                    contract_results[key] = check_contract(
                        service, binding, step, contract, synthetic=synthetic
                    )
        for record in records:
            steps = flat_steps(record["lock"]["plan"])
            if any(
                step["pin"]["connectionId"] in baseline["removedConnections"]
                or bindings.get(step["pin"]["connectionId"], {}).get("removed")
                for step in steps.values()
            ):
                # It can never run again, so it says nothing about this runtime.
                continue
            if profile_name and not any(
                selected.get(step["pin"]["connectionId"], {}).get("profile")
                == profile_name
                for step in steps.values()
            ):
                continue
            # Policy versions are never reused. An older revision with a stale
            # policy cannot execute again, even after its replacement is published.
            # Keep stale heads blocked so operators must repair the current workflow.
            if baseline["heads"].get(record["recipe"]) != record["revision"] and any(
                "custom" not in step
                and (binding := selected.get(step["pin"]["connectionId"])) is not None
                and step["pin"]["policyVersion"] != binding["policyVersion"]
                for step in steps.values()
            ):
                superseded.append(record["revision"])
                continue
            affected.add(record["revision"])
            if any(map(ignored, steps.values())):
                blocked.append(record["revision"])
                continue
            valid = True
            keys = []
            builds = {}
            for step in steps.values():
                if "custom" in step:
                    continue
                pin = step["pin"]
                binding = selected.get(pin["connectionId"])
                if binding and binding.get("kind") == "remote":
                    if (
                        pin["policyVersion"] != binding["policyVersion"]
                        or step["tool"] in binding["disabledTools"]
                    ):
                        valid = False
                        break
                    builds[binding["id"]] = service.build_identity(binding)
                    continue
                if (
                    not binding
                    or pin["policyVersion"] != binding["policyVersion"]
                    or binding["contracts"].get(step["tool"])
                    != pin["contractFingerprint"]
                ):
                    valid = False
                    break
                builds[binding["id"]] = service.build_identity(binding)
                if bundled.is_builtin(binding):
                    name = binding["package"]
                    key = bundled.server_key(service.runtime, name)
                    keys.append(key)
                    if key not in contract_results:
                        if name == bundled.NAME:
                            problem = bundled.probe(synthetic=synthetic, development=development)
                            if problem != "BROWSER_SANDBOX_UNAVAILABLE":
                                browser = problem
                            contract_results[key] = browser is None
                        else:
                            contract_results[key] = bundled.probe_server(
                                binding, storage, synthetic=synthetic, development=development
                            )
                    continue
                key = service.contract_key(binding, step)
                keys.append(key)
                if key not in contract_results:
                    _, contract = catalog.resolve(step["tool"], pin["version"], pin.get("manifestDigest"))
                    contract_results[key] = check_contract(
                        service, binding, step, contract, synthetic=synthetic
                    )
            if not valid:
                blocked.append(record["revision"])
                continue
            passed = True
            if record["fixtures"]:
                try:
                    results = asyncio.run(
                        test_fixtures(
                            record["lock"]["plan"],
                            record["lock"]["manifests"],
                            record["fixtures"],
                        )
                    )
                    passed = bool(results) and all(item["ok"] for item in results)
                except Diagnostic as exc:
                    # A busy host leaves previously recorded evidence intact.
                    if exc.data["code"] == "SERVICE_BUSY":
                        raise
                    passed = False
                fixture_results[service.evidence_key(record, builds)] = passed
            if not passed or not all(contract_results[key] for key in keys):
                blocked.append(record["revision"])
        with storage.transaction(write=True) as (conn, state, _):
            service.authorize(conn, token, "administer")
            if not state["paused"] or check_context(service, conn, state) != baseline:
                raise conflict("COMPATIBILITY_CONTEXT_CHANGED")
            for key, passed in contract_results.items():
                service.set_evidence(conn, "contract", key, passed)
            for key, passed in fixture_results.items():
                service.set_evidence(conn, "fixture", key, passed)
            # A build is approved on its own tests, whether or not the bundled
            # server's browser starts.
            tested = [
                passed
                for key, passed in contract_results.items()
                if key != service.browser_key()
            ]
            approved = candidate_build is not None and bool(tested) and all(tested)
            if approved:
                from psycopg.types.json import Jsonb

                for id, binding in selected.items():
                    if binding.get("profile") == profile_name:
                        conn.execute(
                            "UPDATE connections SET record=%s WHERE workspace_id=%s AND id=%s",
                            (Jsonb(binding), service.workspace, id),
                        )
            storage.audit(
                conn,
                actor,
                "server-approve" if candidate_build else "runtime-check",
                runtime=service.runtime,
                blocked=blocked,
                approved=approved,
            )
        return {
            "runtime": service.runtime,
            "blocked": blocked,
            "superseded": sorted(superseded),
            "checkedRevisions": sorted(affected),
            # With only remote connections there is nothing to test.
            "contractTestsPassed": all(contract_results.values()),
            "browser": browser,
            "approved": approved if candidate_build else None,
        }
