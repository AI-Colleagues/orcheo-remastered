"""Execute and grade the independent authoring and editing release exercises.

Use an installed, non-editable Orcheo CLI and an authenticated Codex CLI.
The model is fixed for the full gate; each attempt gets a separate directory,
network-disabled command sandbox, and a 40-tool-call limit.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "project/examples/release.py"
FIXTURES = BASELINE.with_name("fixtures")
AUTHOR_PROMPT = """Export the latest release notes of a GitHub repository to
/exports/latest.md and return the release tag as tag. Take the owner
and repository as inputs. Use the source connection for GitHub and
docs for the export. Prove offline that a release without notes writes nothing."""
EDIT_PROMPT = """Export the notes to /exports/release.md. Keep the source repository and
returned tag unchanged. Show the planned calls and prove the edit offline."""
TOOLS = {
    "command_execution",
    "file_change",
    "mcp_tool_call",
    "web_search",
    "collab_tool_call",
    "dynamic_tool_call",
}
BUDGET = 40


def cli(executable, cwd, *args):
    process = subprocess.run(
        [str(executable), *map(str, args), "--json"],
        cwd=cwd,
        env={**os.environ, "ORCHEO_CATALOG": str(cwd / "catalog.json")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    return process.returncode, json.loads(process.stdout)


def preview(executable, cwd, source):
    code, response = cli(executable, cwd, "preview", source)
    if code:
        raise ValueError(f"Preview failed: {response['diagnostics']}")
    return response["data"]["plan"]


def read(path):
    return json.loads(path.read_text())


def setup(directory, exercise):
    directory.mkdir()
    shutil.copyfile(ROOT / "project/examples/github-catalog.json", directory / "catalog.json")
    if exercise == "editing":
        (directory / "release.py").write_text(
            BASELINE.read_text().replace(
                "content=state.fetch.body", "contents=state.fetch.body"
            )
        )
        shutil.copytree(FIXTURES, directory / "fixtures")


def run_agent(args, directory, exercise):
    prompt = AUTHOR_PROMPT if exercise == "authoring" else EDIT_PROMPT
    prompt += (
        "\n\nUse the installed orcheo CLI on PATH, its help and local catalog, and the files "
        "in this clean working directory. Work offline and use at most 40 tool calls. Do not inspect other working directories, installed source code, previous runs, or host skills. "
        "Follow the CLI's offline authoring workflow: validate existing workflows before edits, use catalog search followed by single-contract inspection for affected tools even when their selectors are already present, and verify changes with preview and fixture tests. "
        "Keep the completed workflow in "
        + ("recipe.py" if exercise == "authoring" else "release.py")
        + " and test JSON fixtures in fixtures/. Leave final files in this directory."
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("CODEX_", "ORCHEO_", "GITHUB_", "GH_", "OPENAI_"))
    }
    env["ORCHEO_CATALOG"] = str(directory / "catalog.json")
    env["PATH"] = str(args.cli.parent) + os.pathsep + env["PATH"]
    command = [
        args.codex,
        "exec",
        "--ignore-user-config",
        "--ephemeral",
        "--json",
        "--skip-git-repo-check",
        "-s",
        "workspace-write",
        "-C",
        str(directory),
        "-m",
        args.model,
        "-c",
        f'model_reasoning_effort="{args.effort}"',
        "-c",
        'approval_policy="never"',
        "-c",
        "sandbox_workspace_write.network_access=false",
        "-c",
        'web_search="disabled"',
        "--enable",
        "skip_host_skill_discovery",
        "--disable",
        "multi_agent",
        "--disable",
        "multi_agent_v2",
        prompt,
    ]
    events = []
    calls = set()
    exceeded = False
    with tempfile.TemporaryFile(mode="w+") as stderr:
        process = subprocess.Popen(
            command,
            cwd=directory,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )

        def terminate():
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)

        timer = threading.Timer(args.timeout, terminate)
        timer.start()
        try:
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                item = event.get("item", {})
                kind = item.get("type")
                if kind in TOOLS and event["type"] in (
                    "item.started",
                    "item.completed",
                ):
                    calls.add(item["id"])
                    if len(calls) > BUDGET:
                        exceeded = True
                        terminate()
                        break
                if kind in TOOLS | {"agent_message", "error"} or event[
                    "type"
                ].startswith("turn."):
                    events.append(event)
            code = process.wait(timeout=15)
        finally:
            timer.cancel()
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    return events, len(calls), code, exceeded


def completed_commands(events):
    return [
        event["item"]
        for event in events
        if event["type"] == "item.completed"
        and event.get("item", {}).get("type") == "command_execution"
    ]


def json_outputs(item):
    for line in item.get("aggregated_output", "").splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("version") == 1 and value.get("ok"):
            yield value.get("data")


def discovery(commands, tools):
    reports = []
    for tool in tools:
        searches = [
            index
            for index, item in enumerate(commands)
            if re.search(r"nodes\s+search\b", item["command"])
            and any(
                isinstance(data, list)
                and any(
                    match.get("tool") == tool
                    for match in data
                    if isinstance(match, dict)
                )
                for data in json_outputs(item)
            )
        ]
        shows = [
            index
            for index, item in enumerate(commands)
            if re.search(
                r"nodes\s+show\s+['\"]?" + re.escape(tool) + r"\b", item["command"]
            )
            and any(
                isinstance(data, dict)
                and data.get("tool") == tool
                and "arguments" in data
                for data in json_outputs(item)
            )
        ]
        if not searches or not shows or min(shows) < min(searches):
            reports.append(f"Missing ordered search and inspection for {tool}")
    source_writes = [
        index
        for index, item in enumerate(commands)
        if "tool(" in item["command"] and "add_node(" in item["command"]
    ]
    if source_writes:
        for tool in tools:
            if not any(
                index <= source_writes[0]
                and re.search(
                    r"nodes\s+show\s+['\"]?" + re.escape(tool), item["command"]
                )
                for index, item in enumerate(commands)
            ):
                reports.append(f"Workflow used {tool} before inspection")
    return reports


def recorded_passing_fixture(commands):
    return any(
        re.search(r"orcheo\s+test\b", item["command"])
        and any(
            isinstance(data, dict)
            and (
                "fixtures" in data or data.get("ok") is True and "observedCalls" in data
            )
            for data in json_outputs(item)
        )
        for item in commands
    )


def grade_author(args, directory, commands):
    errors = discovery(commands, ["github_oauth.get_latest_release", "filesystem.write_file"])
    source = directory / "recipe.py"
    plan = preview(args.cli, directory, source)
    route = plan["route"]
    if len(route) != 2:
        return errors + ["Expected a two-step route"]
    fetch, save = route
    first, second = (plan["steps"][step] for step in route)
    expected_targets = [
        ("github_oauth.get_latest_release", "source"),
        ("filesystem.write_file", "docs"),
    ]
    targets = [(step["tool"], step["pin"]["connection"]) for step in (first, second)]
    if (
        targets != expected_targets
        or not first["pin"]["version"].startswith("remote-")
        or second["pin"]["version"] != "1.0.0"
    ):
        errors.append("Unexpected tool, version, or connection")
    wanted_inputs = {
        first["args"]["owner"]["$state"][0],
        first["args"]["repo"]["$state"][0],
    }
    if wanted_inputs != set(plan["inputs"]["properties"]) or len(wanted_inputs) != 2:
        errors.append("Repository inputs do not match the read bindings")
    if second["args"] != {
        "path": "/exports/latest.md",
        "content": {"$state": [fetch, "body"]},
    }:
        errors.append("Write bindings differ")
    if plan["output"] != {"tag": {"$state": [fetch, "tag_name"]}}:
        errors.append("Output projection differs")
    successes, failures = 0, 0
    files = sorted((directory / "fixtures").glob("*.json"))
    for fixture_path in files:
        spec = read(fixture_path)
        code, result = cli(
            args.cli, directory, "test", source, "--fixture", fixture_path
        )
        if code:
            errors.append(f"Fixture failed: {fixture_path.name}")
            continue
        if spec.get("expectCalls") == [fetch, save] and "expectOutputs" in spec:
            successes += 1
        if spec.get("expectCalls") == [fetch] and "expectFailure" in spec:
            expected = spec["expectFailure"]
            if expected.get("step") in (fetch, save) and expected.get("code") in (
                "MISSING_STATE_VALUE",
                "INVALID_NODE_RESULT",
                "INVALID_ARGUMENT_VALUE",
            ):
                failures += 1
    if not successes or not failures:
        errors.append("Missing successful or no-write fixture")
    if not recorded_passing_fixture(commands):
        errors.append("Agent did not record a passing fixture test")
    return errors


def grade_edit(args, directory, commands):
    errors = discovery(commands, ["filesystem.write_file"])
    if not any(
        "UNKNOWN_ARGUMENT" in item.get("aggregated_output", "")
        and "/steps/save/args/contents" in item.get("aggregated_output", "")
        for item in commands
    ):
        errors.append("Missing structured misspelling diagnostic")
    source = directory / "release.py"
    baseline = preview(args.cli, directory, BASELINE)
    baseline["steps"]["save"]["args"]["path"] = "/exports/release.md"
    if preview(args.cli, directory, source) != baseline:
        errors.append("Edited plan differs beyond expected destination")
    if not any(
        re.search(r"orcheo\s+preview\b", item["command"])
        and "/exports/release.md" in item.get("aggregated_output", "")
        for item in commands
    ):
        errors.append("Missing preview of edited plan")
    for original in FIXTURES.glob("*.json"):
        expected = read(original)
        if original.name == "success.json":
            expected["steps"]["save"]["expectArgs"]["path"] = "/exports/release.md"
        if read(directory / "fixtures" / original.name) != expected:
            errors.append(f"Unexpected fixture change: {original.name}")
    code, response = cli(
        args.cli, directory, "test", source, "--fixture", directory / "fixtures"
    )
    if code:
        errors.append("Updated fixtures failed")
    else:
        observed = {f["file"]: f for f in response["data"]["fixtures"]}
        for name in set(observed) - {"success.json"}:
            if (
                observed[name]["observedCalls"] != ["fetch"]
                or observed[name]["workflowOutcome"] != "failed"
            ):
                errors.append(f"Failure fixture observed unintended call: {name}")
    recorded = {}
    for item in commands:
        if not re.search(r"orcheo\s+test\b", item["command"]):
            continue
        for data in json_outputs(item):
            if isinstance(data, dict):
                for record in data.get("fixtures", [data]):
                    if record.get("ok") and "file" in record:
                        recorded[record["file"]] = record
    if not set(file.name for file in FIXTURES.glob("*.json")) <= recorded.keys():
        errors.append("Agent did not record all original passing fixture tests")
    elif any(
        recorded[name]["observedCalls"] != ["fetch"]
        or recorded[name]["workflowOutcome"] != "failed"
        for name in recorded
        if name != "success.json"
    ):
        errors.append(
            "Agent's failure fixture test did not preserve the no-write outcome"
        )
    if (
        cli(
            args.cli, directory, "test", source, "--fixture", FIXTURES / "success.json"
        )[0]
        == 0
    ):
        errors.append("Original fixture unexpectedly passed")
    changed = directory / "alias-check.py"
    changed.write_text(
        re.sub(r'(connection\s*=\s*)["\']docs["\']', r'\1"other"', source.read_text())
    )
    try:
        if (
            cli(
                args.cli,
                directory,
                "test",
                changed,
                "--fixture",
                directory / "fixtures" / "success.json",
            )[0]
            == 0
        ):
            errors.append("Changed connection alias unexpectedly passed")
    finally:
        changed.unlink()
    return errors


def attempt(args, exercise, index):
    name = f"{exercise}-{index:02}"
    with tempfile.TemporaryDirectory(
        prefix=f"orcheo-{name}-", dir=args.workdir
    ) as temp:
        directory = Path(temp) / "work"
        setup(directory, exercise)
        events, calls, code, exceeded = run_agent(args, directory, exercise)
        commands = completed_commands(events)
        try:
            errors = (
                grade_author(args, directory, commands)
                if exercise == "authoring"
                else grade_edit(args, directory, commands)
            )
        except (OSError, KeyError, ValueError, TypeError, IndexError) as exc:
            errors = [
                f"Grader could not validate final artifacts: {type(exc).__name__}: {exc}"
            ]
        if any(
            "/tmp/orcheo-eval." in item["command"]
            or "/.codex/skills/" in item["command"]
            for item in commands
        ):
            errors.append("Agent accessed external evaluation or skill files")
        if code or exceeded:
            errors.append(f"Agent exit={code}, tool calls={calls}")
        out = args.out / name
        out.mkdir()
        (out / "transcript.jsonl").write_text(
            "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
        )
        for filename in ("recipe.py", "release.py"):
            final = directory / filename
            if final.is_file():
                shutil.copyfile(final, out / filename)
                if exercise == "editing":
                    (out / "recipe.diff").write_text(
                        "".join(
                            difflib.unified_diff(
                                BASELINE.read_text().splitlines(keepends=True),
                                final.read_text().splitlines(keepends=True),
                                fromfile="baseline",
                                tofile="edited",
                            )
                        )
                    )
        if (directory / "fixtures").is_dir():
            shutil.copytree(directory / "fixtures", out / "fixtures")
        summary = {
            "attempt": name,
            "pass": not errors,
            "infrastructureInterrupted": any(
                "usage limit" in event.get("error", {}).get("message", "").lower()
                for event in events
                if event.get("type") == "turn.failed"
            ),
            "toolCalls": calls,
            "diagnostics": errors,
        }
        (out / "result.json").write_text(json.dumps(summary, indent=2) + "\n")
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--effort", default="low")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--attempts", type=int, default=10)
    parser.add_argument(
        "--exercise", choices=["authoring", "editing", "both"], default="both"
    )
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Retry only trials interrupted by model-service usage limits",
    )
    args = parser.parse_args()
    args.cli = args.cli.resolve()
    args.out.mkdir(parents=True, exist_ok=args.resume)
    results = []
    pending = []
    exercises = (
        ("authoring", "editing") if args.exercise == "both" else (args.exercise,)
    )
    harness = subprocess.check_output([args.codex, "--version"], text=True).strip()
    if args.resume:
        prior = read(args.out / "summary.json")
        if (
            prior["model"],
            prior["effort"],
            prior["harness"],
            prior["budget"],
            prior["attempts"],
        ) != (args.model, args.effort, harness, BUDGET, args.attempts):
            raise ValueError(
                "Resume requires the original fixed model, effort, harness and budget"
            )
    for exercise in exercises:
        for index in range(1, args.attempts + 1):
            name = f"{exercise}-{index:02}"
            directory = args.out / name
            if directory.exists():
                events = [
                    json.loads(line)
                    for line in (directory / "transcript.jsonl")
                    .read_text()
                    .splitlines()
                ]
                interrupted = any(
                    "usage limit" in event.get("error", {}).get("message", "").lower()
                    for event in events
                    if event.get("type") == "turn.failed"
                )
                if not interrupted:
                    results.append(read(directory / "result.json"))
                    continue
            pending.append((exercise, index))
    quota_blocked = False
    with ThreadPoolExecutor(args.jobs) as pool:
        active = {}

        def launch_next():
            exercise, index = pending.pop(0)
            directory = args.out / f"{exercise}-{index:02}"
            if directory.exists():
                interrupted = args.out / "interruptions"
                interrupted.mkdir(exist_ok=True)
                destination = interrupted / (
                    directory.name + "-" + str(len(list(interrupted.iterdir())) + 1)
                )
                shutil.move(directory, destination)
            active[pool.submit(attempt, args, exercise, index)] = (exercise, index)

        while pending and len(active) < args.jobs:
            launch_next()
        while active:
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                active.pop(future)
                result = future.result()
                results.append(result)
                quota_blocked |= result.get("infrastructureInterrupted", False)
                print(json.dumps(result), flush=True)
            while pending and len(active) < args.jobs and not quota_blocked:
                launch_next()
    # Include existing blocked trials (if a previous quota interruption
    # prevented scheduling them), without treating them as completed attempts.
    recorded = {result["attempt"] for result in results}
    for path in args.out.glob("*/result.json"):
        result = read(path)
        if result["attempt"] not in recorded:
            results.append(result)
    totals = {
        exercise: sum(r["pass"] for r in results if r["attempt"].startswith(exercise))
        for exercise in exercises
    }
    summary = {
        "model": args.model,
        "effort": args.effort,
        "harness": harness,
        "graderSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "workflowGuidance": "Validate existing workflows, search then inspect affected tools, preview and test changes.",
        "usageLimitBlocked": quota_blocked,
        "budget": BUDGET,
        "attempts": args.attempts,
        "exercise": args.exercise,
        "passes": totals,
        "results": sorted(results, key=lambda x: x["attempt"]),
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary["passes"]), flush=True)
    return (
        0
        if all(value >= max(1, args.attempts * 9 // 10) for value in totals.values())
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
