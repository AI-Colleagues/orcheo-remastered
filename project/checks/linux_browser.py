"""Verify the bundled browser in an isolated Linux systemd workspace.

Load the lab workspace environment before running. The oom action deliberately
exhausts the lab worker's cgroup and requires --allow-oom.
"""

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

from orcheo import browser, bundled, doctor
from orcheo.cli import local_service
from orcheo.compiler import approval
from orcheo.core import new_id

STRESS = (
    "() => { const chunks = []; for (let i = 0; i < 100; i++) { "
    "const a = new Uint8Array(32 * 1024 * 1024); a.fill(1); chunks.push(a); "
    "} return chunks.length; }"
)


def unit_property(unit, name):
    return subprocess.check_output(
        ["systemctl", "show", "-p", name, "--value", unit], text=True
    ).strip()


def metrics(unit):
    group = unit_property(unit, "ControlGroup")
    if not group.startswith("/"):
        raise RuntimeError("The lab worker has no active cgroup.")
    root = Path("/sys/fs/cgroup") / group.lstrip("/")
    return {
        name: (root / name).read_text().strip()
        for name in ("memory.current", "memory.peak", "memory.events",
                     "pids.current", "pids.peak", "cgroup.procs")
        if (root / name).exists()
    }


def oom_kills(sample):
    events = dict(line.split() for line in sample["memory.events"].splitlines())
    return int(events["oom_kill"])


def prepare(service, token, state_file):
    if state_file.exists():
        raise SystemExit("Use a new state file and an empty lab workspace.")
    records = {}
    for kind, tool in (("read", "read_pages"), ("batch", "read_pages"),
                       ("oom", "run_script")):
        name = "browser-linux-" + kind
        urls = 3 if kind == "batch" else 1
        arguments = "urls=[" + ", ".join(["state.site"] * urls) + "]"
        if kind == "oom":
            arguments += ", script=" + repr(STRESS)
        source = f"""
from orcheo import END, START, Input, StateGraph, state, tool
browser = tool("browser.{tool}", connection="browser")
graph = StateGraph(inputs={{"site": Input(str, min_length=1)}})
graph.add_node("go", browser({arguments}))
graph.add_edge(START, "go")
graph.add_edge("go", END)
workflow = graph.compile(name="{name}", output={{"pages": state.go.pages}})
"""
        candidate = service.resolve(token, name, source, "new")
        url = "http://10.0.0.1/"
        page = browser.empty_page(tool, url, "blocked_address")
        args = {"urls": [url] * urls}
        if kind == "oom":
            args["script"] = STRESS
        fixture = {
            "inputs": {"site": url},
            "steps": {"go": {
                "expectTarget": {"tool": "browser." + tool, "version": bundled.VERSION,
                                 "connection": "browser", "connectionId": bundled.CONNECTION_ID},
                "expectArgs": args, "returns": {"pages": [page] * urls},
            }},
            "expectCalls": ["go"],
            "expectOutputs": {"pages": [page] * urls},
        }
        published = service.publish(
            token, name, source, "new", candidate["lock"], candidate["planDigest"],
            {"blocked.json": fixture}, candidate["planDigest"],
        )
        records[kind] = {"name": name, "revision": published["revision"],
                         "digest": published["planDigest"]}
    state_file.write_text(json.dumps(records))


def run(service, token, args):
    if args.kind == "oom":
        if not args.allow_oom or os.environ.get("ORCHEO_WORKSPACE") != "browserlab":
            raise SystemExit("OOM requires --allow-oom and the browserlab workspace.")
        if args.worker != "orcheo-worker@browserlab.service":
            raise SystemExit("OOM is restricted to the browserlab worker.")
        if unit_property(args.worker, "MemoryMax") != str(2 * 1024**3):
            raise SystemExit("The lab worker must have a 2 GB memory limit.")
        if unit_property(args.worker, "OOMPolicy") != "continue":
            raise SystemExit("The lab worker must use OOMPolicy=continue.")
    if not 1 <= args.repeat <= 8 or (args.kind == "oom" and args.repeat != 1):
        raise SystemExit("Repeat must be 1–8, and exactly 1 for OOM.")
    record = json.loads(args.state_file.read_text())[args.kind]
    original_pid = unit_property(args.worker, "MainPID")
    original_restarts = unit_property(args.worker, "NRestarts")
    results = []
    for index in range(args.repeat):
        before = metrics(args.worker)
        reviewed = approval(service.workspace, record["name"], record["revision"], record["digest"])
        key = service.epoch(token)["epoch"] + ":" + new_id()
        site = ("https://example.com/", "https://example.org/", "https://example.net/")[index % 3]
        run = service.submit(token, record["name"], record["revision"],
                             {"site": site}, ["go"], reviewed, key)
        peak_memory = peak_tasks = 0
        start = time.monotonic()
        while run["state"] in ("queued", "running"):
            if time.monotonic() - start > 100:
                raise TimeoutError(run["id"])
            time.sleep(0.1)
            sample = metrics(args.worker)
            peak_memory = max(peak_memory, int(sample["memory.current"]))
            peak_tasks = max(peak_tasks, int(sample["pids.current"]))
            run = service.get_run(token, run["id"])
        pages = (run.get("outputs") or {}).get("pages", [])
        after = metrics(args.worker)
        result = {
            "run": run["id"], "state": run["state"],
            "pages": [{k: p.get(k) for k in ("ok", "error", "detail", "status")} for p in pages],
            "seconds": round(time.monotonic() - start, 2),
            "samplePeakBytes": peak_memory, "samplePeakTasks": peak_tasks,
            "before": before, "after": after,
        }
        results.append(result)
        if run["state"] != "succeeded" or not pages:
            raise RuntimeError(json.dumps(result))
        if args.kind == "oom":
            if pages[0]["ok"] or oom_kills(after) <= oom_kills(before):
                raise RuntimeError(json.dumps(result))
        elif not all(p["ok"] for p in pages):
            raise RuntimeError(json.dumps(result))
    if (unit_property(args.worker, "MainPID") != original_pid
            or unit_property(args.worker, "NRestarts") != original_restarts):
        raise RuntimeError("The worker restarted during the check.")
    print(json.dumps(results))


def sandbox_check():
    def restricted(command, **kwargs):
        command = list(command)
        position = command.index("--")
        command[position:position] = ["--unshare-user", "--disable-userns"]
        return subprocess.run(command, **kwargs)

    for label, runner in (("normal", subprocess.run), ("restricted", restricted)):
        report = doctor.Report()
        doctor.check_browser(report, os.environ, run=runner)
        print(label, json.dumps(report.checks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "sandbox"))
    parser.add_argument("--state-file", type=Path, default=Path("/tmp/orcheo-browser-lab-state.json"))
    parser.add_argument("--worker", default="orcheo-worker@browserlab.service")
    parser.add_argument("--kind", choices=("read", "batch", "oom"), default="read")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--allow-oom", action="store_true")
    args = parser.parse_args()
    if args.action == "sandbox":
        sandbox_check()
    else:
        service = local_service()
        token = os.environ["ORCHEO_TOKEN"]
        if args.action == "prepare":
            prepare(service, token, args.state_file)
        else:
            run(service, token, args)
