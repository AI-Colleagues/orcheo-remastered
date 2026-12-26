"""The server that ships with Orcheo.

Every workspace has it, with no profile, connections file or build approval:
its code and dependencies are part of the runtime. Its Chromium and their
system libraries are installed apart from them, so `orcheo runtime check`
starts it too. The worker starts it only for a run that calls it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

from .core import Diagnostic
from .mcp import sandbox

# The package, the connection alias and the reserved name are one word.
NAME = "browser"
CONNECTION_ID = "builtin_browser"
VERSION = "1.1.0"
# Both versions shipped as the built-in server. Older installations may have
# registered packages with either version before it was reserved.
RESERVED_VERSIONS = {"1.0.0", VERSION}
# The longest reply wait a stdio session allows.
TIMEOUT = 120
# The server's `--probe` exit status for Chromium without its own sandbox.
UNSANDBOXED = 3
# The longest a probe may take.
PROBE_SECONDS = 60


def is_builtin(record):
    return record.get("kind") == "builtin"


def connection():
    """The built-in connection's record, shaped like a local connection's."""
    manifest = json.loads(
        files("orcheo").joinpath("manifests/browser.json").read_bytes()
    )
    contracts = {
        f"{NAME}.{tool}": contract["upstreamFingerprint"]
        for tool, contract in manifest["tools"].items()
    }
    return {
        "id": CONNECTION_ID,
        "kind": "builtin",
        "package": NAME,
        "enabled": True,
        # Version 1 classified outbound browser calls as reads. Its pins must
        # be resolved and reviewed again before they can execute.
        "policyVersion": "2",
        "policy": {},
        "allowedTools": list(contracts),
        "contracts": contracts,
    }


def locations(env):
    """PLAYWRIGHT_BROWSERS_PATH and the directory this Playwright's headless
    Chromium belongs in. By default it is inside the application's own
    environment, which Playwright writes as "0"."""
    package = Path(importlib.util.find_spec("playwright").origin).parent
    package = package / "driver" / "package"
    configured = env.get("PLAYWRIGHT_BROWSERS_PATH") or "0"
    root = package / ".local-browsers" if configured == "0" else Path(configured)
    revision = next(
        browser["revision"]
        for browser in json.loads((package / "browsers.json").read_text())["browsers"]
        if browser["name"] == "chromium-headless-shell"
    )
    return configured, root / f"chromium_headless_shell-{revision}"


def installed(env=None):
    """Whether Chromium is there. Raises OSError where that can't be seen, as
    under a directory this user may not enter."""
    _, directory = locations(os.environ if env is None else env)
    return (directory / "INSTALLATION_COMPLETE").is_file()


def install():
    """Download the Chromium build this Playwright version drives."""
    configured, directory = locations(os.environ)
    # -I: whoever runs this, often root, runs no code from where they stand.
    # Its progress goes to stderr: stdout carries the command's JSON reply.
    result = subprocess.run(
        [sys.executable, "-I", "-m", "playwright", "install", "--only-shell", "chromium"],
        env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": configured},
        stdout=sys.stderr,
    )
    try:
        complete = not result.returncode and installed()
    except OSError:
        complete = False
    if not complete:
        raise Diagnostic("BROWSER_INSTALL_FAILED", exit_code=1)
    return {"browser": str(directory)}


def mounts(configured):
    """What the sandbox shows the server, all read only: system libraries,
    name resolution, fonts, Python, the application and Chromium."""
    paths = [
        "/usr",
        "/lib",
        "/lib64",
        "/etc/ssl/certs",
        "/etc/resolv.conf",
        "/etc/hosts",
        "/etc/nsswitch.conf",
        "/etc/fonts",
        sys.prefix,
        sys.base_prefix,
        str(Path(sys.executable).resolve().parents[1]),
        str(Path(__file__).parent),
        *([] if configured == "0" else [configured]),
    ]
    return [path for path in dict.fromkeys(paths) if Path(path).exists()]


def launch(*, synthetic=False, environment=None):
    environment = os.environ if environment is None else environment
    configured, _ = locations(environment)
    try:
        found = installed(environment)
    except OSError:
        raise Diagnostic("BROWSER_START_FAILED", exit_code=3) from None
    if not found:
        raise Diagnostic("BROWSER_NOT_INSTALLED", exit_code=3)
    command = [sys.executable, "-I", "-m", "orcheo.browser"]
    env = {
        "LANG": "C.UTF-8",
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp",
        "PLAYWRIGHT_BROWSERS_PATH": configured,
    }
    if synthetic:
        return command, env
    if os.uname().sysname != "Linux":
        raise Diagnostic("LINUX_SANDBOX_REQUIRED", exit_code=3)
    # It needs the network. Its own proxy keeps it to public addresses.
    return sandbox(mounts(configured), network=True) + ["--"] + command, env


def probe(*, synthetic=False, environment=None, run=subprocess.run):
    """Start Chromium as a run would, for `doctor` and the runtime check.
    Returns None, or the diagnostic code of what is wrong. The tools still work
    with BROWSER_SANDBOX_UNAVAILABLE."""
    try:
        command, env = launch(synthetic=synthetic, environment=environment)
        status = run(
            command + ["--probe"], env=env, capture_output=True, timeout=PROBE_SECONDS
        ).returncode
    except Diagnostic as exc:
        return exc.data["code"]
    except (OSError, subprocess.TimeoutExpired):
        return "BROWSER_START_FAILED"
    codes = {0: None, UNSANDBOXED: "BROWSER_SANDBOX_UNAVAILABLE"}
    return codes.get(status, "BROWSER_START_FAILED")
