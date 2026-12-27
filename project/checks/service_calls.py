"""The publication and run calls the Linux checks make, over the HTTP API.

The CLI has no commands for these: people use the console and agents the MCP
tools, both of which go through this API. Reads ORCHEO_URL and ORCHEO_TOKEN,
and raises the API's refusal as a `Diagnostic`.
"""

from __future__ import annotations

import time
from pathlib import Path

from orcheo.cli import api, companion
from orcheo.compiler import compile_locked
from orcheo.core import new_id, read_json, write_json


def new_key():
    return f"{api('GET', '/workspace/epoch')['epoch']}:{new_id()}"


def get_run(run_id):
    return api("GET", f"/runs/{run_id}")


def submit(reference, inputs_file, key, *, approval=None, wait=None):
    """Submit `name@revision`, authorizing its `save` write. With `wait`,
    return once the run has settled, or fail after that many seconds."""
    recipe, _, revision = reference.partition("@")
    record = api(
        "POST",
        "/runs",
        {
            "recipe": recipe,
            "revision": revision,
            "inputs": read_json(inputs_file),
            "writes": ["save"],
            "approval": approval,
            "key": key,
        },
    )
    if wait is None:
        return record
    deadline = time.monotonic() + wait
    while record["state"] in ("queued", "running"):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Run {record['id']} is still {record['state']}")
        time.sleep(0.25)
        record = get_run(record["id"])
    return record


def resolve(name, recipe_file, base, lock_file):
    """Resolve a candidate lock and write it to `lock_file`."""
    result = api(
        "POST",
        f"/workflows/{name}/resolve",
        {"source": Path(recipe_file).read_text(), "base": base},
    )
    write_json(lock_file, result.pop("lock"))
    return result


def publish(recipe_file, base, fixtures_dir, *, lock_file=None, accepted=None):
    """Publish with the lock in `lock_file`, or the one beside the workflow, and
    write the published lock beside the workflow."""
    source = Path(recipe_file).read_text()
    lock = read_json(lock_file or companion(recipe_file))
    compiled = compile_locked(source, str(recipe_file), lock)
    result = api(
        "POST",
        f"/workflows/{compiled.recipe}/revisions",
        {
            "source": source,
            "base": base,
            "lock": lock,
            "accepted": accepted,
            "fixtures": {
                file.name: read_json(file)
                for file in sorted(Path(fixtures_dir).glob("*.json"))
            },
            "planDigest": compiled.digest,
        },
    )
    write_json(companion(recipe_file), result.pop("lock"))
    return result
