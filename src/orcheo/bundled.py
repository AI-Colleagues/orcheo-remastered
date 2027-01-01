"""Servers that ship with Orcheo.

Every workspace has built-in connections without a profile or build approval.
Their code is part of the runtime. The browser's Chromium is installed
separately. The worker starts a server only for a run that calls it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from importlib.resources import files
from pathlib import Path

from .core import Diagnostic, digest
from .mcp import StdioSession, fingerprint, sandbox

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
SERVERS = {"browser": VERSION, "filesystem": "1.0.0", "inference": "1.0.0"}


def version(name):
    return VERSION if name == "browser" else SERVERS[name]


def connection_id(name):
    return "builtin_" + name


def name_for_id(id):
    return next((name for name in SERVERS if connection_id(name) == id), None)


def reserved(name, version=None):
    if name not in SERVERS:
        return False
    return version is None or version in (RESERVED_VERSIONS if name == NAME else {SERVERS[name]})


def connection_for(name):
    if name == NAME:
        return connection()
    if name == "filesystem":
        from .builtin_filesystem import TOOL

        contracts = {"filesystem.write_file": fingerprint(TOOL)}
        policy = {"extensions": [".md", ".txt", ".json", ".csv"]}
    elif name == "inference":
        from .inference_mcp import manifest

        contracts = {"inference." + tool: contract["upstreamFingerprint"]
                     for tool, contract in manifest()["tools"].items()}
        policy = {}
    else:
        raise ValueError("Unknown built-in server")
    return {"id": connection_id(name), "kind": "builtin", "package": name,
            "enabled": True, "policyVersion": "1", "policy": policy,
            "allowedTools": list(contracts), "contracts": contracts}


def export_directory(storage):
    """Create a private workspace export directory without following symlinks."""
    try:
        parent = os.open(storage.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Diagnostic("EXPORT_VOLUME_REQUIRED", exit_code=3) from None
    name = storage.workspace + ".exports"
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            info = os.fstat(child)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise Diagnostic("EXPORT_VOLUME_REQUIRED", exit_code=3)
        finally:
            os.close(child)
    except OSError:
        raise Diagnostic("EXPORT_VOLUME_REQUIRED", exit_code=3) from None
    finally:
        os.close(parent)
    return storage.directory / name


def launch_server(binding, storage, *, synthetic=False, development=False, testing=False, credential=None,
                  export=None):
    name = binding["package"]
    if name == NAME:
        return launch(synthetic=synthetic, development=development)
    env = {"LANG": "C.UTF-8", "PATH": "/usr/bin:/bin", "HOME": "/tmp"}
    if name == "inference":
        command = [sys.executable, "-I", "-m", "orcheo.inference_mcp",
                   "--provider", "decisions", "--fallback", "responses"]
        if testing:
            command.append("--fixture")
        elif not credential:
            raise Diagnostic("WORKSPACE_SECRET_UNAVAILABLE", exit_code=3)
        else:
            env["OPENAI_API_KEY"] = credential
    elif name == "filesystem":
        export = export or export_directory(storage)
        command = [sys.executable, "-I", "-m", "orcheo.builtin_filesystem"]
        if synthetic or development:
            command += ["--root", str(export)]
    else:
        raise ValueError("Unknown built-in server")
    if synthetic or development:
        return command, env
    if os.uname().sysname != "Linux":
        raise Diagnostic("LINUX_SANDBOX_REQUIRED", exit_code=3)
    confined = sandbox(mounts("0"), network=name == "inference" and not testing)
    if name == "filesystem":
        confined += ["--bind", str(export), "/exports"]
    return confined + ["--"] + command, env


def probe_server(binding, storage, *, synthetic=False, development=False):
    """Verify shipped tool schemas using disposable, offline resources."""
    try:
        with tempfile.TemporaryDirectory(prefix="orcheo-builtin-check-") as temporary:
            command, env = launch_server(binding, storage, synthetic=synthetic,
                                        development=development, testing=True,
                                        export=Path(temporary))
            session = StdioSession(command, env)
            try:
                session.prepare(binding["contracts"])
                if binding["package"] == "filesystem":
                    args = {"path": "/exports/check.md", "content": "Orcheo check"}
                    request = session.begin_call("filesystem.write_file", args)
                    result = session.call_result(request, "filesystem.write_file", {"decoder": "text"})
                    if result != "Successfully wrote to /exports/check.md" or (
                        Path(temporary) / "check.md"
                    ).read_text() != args["content"]:
                        return False
                else:
                    args = {"text": "music", "labels": [{"label": "music", "description": "Music"}]}
                    request = session.begin_call("inference.classify", args)
                    result = session.call_result(request, "inference.classify", {"decoder": "json"})
                    if result["selections"] != [{"label": "music", "score": 1.0}]:
                        return False
                    args = {"text": "music", "schema": {"type": "object", "properties": {},
                            "required": [], "additionalProperties": False}}
                    request = session.begin_call("inference.extract_structured_data", args)
                    result = session.call_result(request, "inference.extract_structured_data",
                                                 {"decoder": "json"})
                    if result != {"data": {}}:
                        return False
            finally:
                session.close()
        return True
    except (Diagnostic, OSError, KeyError, TypeError):
        return False


def server_key(runtime, name):
    return digest({"runtime": runtime, "builtin": name})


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


def launch(*, synthetic=False, development=False, environment=None):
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
    if synthetic or development:
        return command, env
    if os.uname().sysname != "Linux":
        raise Diagnostic("LINUX_SANDBOX_REQUIRED", exit_code=3)
    # It needs the network. Its own proxy keeps it to public addresses.
    return sandbox(mounts(configured), network=True) + ["--"] + command, env


def probe(*, synthetic=False, development=False, environment=None, run=subprocess.run):
    """Start Chromium as a run would, for `doctor` and the runtime check.
    Returns None, or the diagnostic code of what is wrong. The tools still work
    with BROWSER_SANDBOX_UNAVAILABLE."""
    try:
        command, env = launch(synthetic=synthetic, development=development, environment=environment)
        status = run(
            command + ["--probe"], env=env, capture_output=True, timeout=PROBE_SECONDS
        ).returncode
    except Diagnostic as exc:
        return exc.data["code"]
    except (OSError, subprocess.TimeoutExpired):
        return "BROWSER_START_FAILED"
    codes = {0: None, UNSANDBOXED: "BROWSER_SANDBOX_UNAVAILABLE"}
    return codes.get(status, "BROWSER_START_FAILED")
