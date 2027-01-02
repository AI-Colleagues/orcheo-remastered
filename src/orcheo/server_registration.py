"""Host side registration of reviewed MCP stdio servers."""

from __future__ import annotations

import fcntl
import grp
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import contextmanager, nullcontext
from pathlib import Path

from jsonschema import Draft202012Validator

from . import bundled, server_definition
from .core import Diagnostic, parse_json
from .deploy import UV as MANAGED_UV, mark_managed_server, seal_release
from .mcp import (StdioSession, build_digest, discovery_identity, fingerprint, launch,
                  verify_production_tools)
from .profile_store import configured_profile_path, existing_profile_path, read_profiles, toml_value
from .schemas import first_error


SYSTEM_NETWORK_MOUNTS = ("/etc/resolv.conf", "/etc/ssl/certs")
MANAGED_SERVERS = Path("/opt/orcheo-servers")
DEFAULT_HOST_ENV_FILE = Path("/etc/orcheo/default.env")
PROFILE_WRITE_HINT = "Run as a host administrator with write access to ORCHEO_PROFILES and its directory"


def fail(reason, **details):
    raise Diagnostic("SERVER_REGISTRATION_INVALID", reason=reason, **details)


def absolute_command(command):
    if not isinstance(command, list) or not command or not all(
        isinstance(part, str) and part for part in command
    ):
        fail("Supply a command after --")
    executable = shutil.which(command[0])
    if not executable:
        fail("The server executable was not found")
    # Preserve symlink names used by interpreters to select their environment.
    return [os.path.abspath(executable), *command[1:]]


def json_option(value, label):
    try:
        return parse_json(value)
    except (ValueError, UnicodeError):
        fail("Invalid JSON", option=label)




def trust_definition(args, definition_path, definition=None):
    if not definition_path or args.trust_definition:
        return
    definition = definition or server_definition.load(definition_path)
    sys.stderr.write(f"Server definition: {definition_path}\n"
                     f"Artifacts: {definition['build']['artifacts']!r}\n"
                     f"Additional mounts: {definition['sandbox']['read_only_paths']!r}\n")
    if not sys.stdin.isatty() or ask("Trust this definition and its paths? [y/N]:").lower() != "y":
        fail("Review the definition and pass --trust-definition for unattended registration")
    args.trust_definition = True


def stage_managed_source(args, root):
    """Copy a checkout privately to a new release at its final path."""
    if os.geteuid() != 0:
        fail("Production source registration requires root access to /opt/orcheo-servers")
    try:
        group = grp.getgrnam("orcheo").gr_gid
        for parent in (MANAGED_SERVERS.parent, *MANAGED_SERVERS.parent.parents):
            info = parent.stat()
            if parent.resolve() != parent or info.st_uid != 0 or info.st_mode & 0o022:
                fail("The managed server directory must be controlled by root")
        if not MANAGED_SERVERS.exists() and not MANAGED_SERVERS.is_symlink():
            MANAGED_SERVERS.mkdir(mode=0o755)
            MANAGED_SERVERS.chmod(0o755)
        info = MANAGED_SERVERS.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            fail("The managed server directory must be controlled by root")
        MANAGED_SERVERS.chmod(0o755)
        releases = MANAGED_SERVERS / ".releases"
        parent = releases / args.name
        destination = parent / secrets.token_hex(16)
        if root == destination or root in destination.parents:
            fail("The source checkout cannot contain the managed destination")
        for directory in (releases, parent):
            directory.mkdir(mode=0o755, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                fail("The managed release directory must be controlled by root")
            directory.chmod(0o755)
        builder = build_account()
        destination.mkdir(mode=0o700)
        args._managed_directory = destination
        ignored = shutil.ignore_patterns(".git", ".venv", "node_modules", ".env", ".env.*",
                                         "__pycache__", "*.pyc", ".pytest_cache", ".ruff_cache", ".mypy_cache")
        def copy_error(exc):
            raise exc

        for directory, dirs, files, fd in os.fwalk(root, follow_symlinks=False, onerror=copy_error):
            excluded = ignored(directory, dirs + files)
            dirs[:] = [name for name in dirs if name not in excluded]
            relative = Path(directory).relative_to(root)
            target = destination / relative
            for name in dirs:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    fail("Managed source checkouts cannot contain symbolic links")
                (target / name).mkdir(mode=0o700)
            for name in files:
                if name in excluded:
                    continue
                source_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(source_fd, "rb") as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode):
                        fail("Managed source checkouts must contain regular files")
                    with (target / name).open("xb") as out:
                        shutil.copyfileobj(source, out)
                        os.fchmod(out.fileno(), 0o700 if info.st_mode & 0o111 else 0o600)
        for directory, dirs, files in os.walk(destination):
            for path in [Path(directory), *(Path(directory) / n for n in dirs + files)]:
                os.chown(path, builder.pw_uid, builder.pw_gid)
        args._build_account = builder
        args._managed_group = group
        return destination
    except (OSError, KeyError):
        fail("Cannot stage the managed server checkout")


def build_account():
    """Use a dedicated account with no service or operator credentials."""
    name = "orcheo-build"
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        try:
            subprocess.run(["/usr/sbin/useradd", "--system", "--user-group", "--no-create-home", "--shell",
                            "/usr/sbin/nologin", name], check=True, capture_output=True, timeout=30)
            account = pwd.getpwnam(name)
        except (OSError, KeyError, subprocess.SubprocessError):
            fail("Cannot create the server build account")
    try:
        group = grp.getgrnam(name)
    except KeyError:
        fail("The server build account must have its own group")
    if (account.pw_uid == 0 or account.pw_gid != group.gr_gid or
            account.pw_shell not in ("/usr/sbin/nologin", "/sbin/nologin", "/bin/false")):
        fail("The server build account must be a non-login, unprivileged account")
    return account


def seal_managed_source(root, group):
    """Allow the service account to read and execute the installed release."""
    try:
        for directory, dirs, files in os.walk(root, followlinks=False):
            for path in [Path(directory), *(Path(directory) / name for name in dirs + files)]:
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    os.chown(path, 0, group, follow_symlinks=False)
                    continue
                if not stat.S_ISDIR(info.st_mode) and (
                    not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                ):
                    fail("The managed installation contains an unsupported file")
                os.chown(path, 0, group)
                path.chmod(0o750 if stat.S_ISDIR(info.st_mode) or info.st_mode & 0o111 else 0o640)
    except OSError:
        fail("Cannot protect the managed server installation")


def prepare_source(args):
    """Resolve a source directory and install its declared executable when absent."""
    command = args.server_command
    if not command or not Path(command[0]).is_dir():
        if args.install:
            fail("--install requires a source directory after --")
        return
    root = Path(command[0]).resolve()
    if not args.development:
        root = stage_managed_source(args, root)
    definition_path = root / "orcheo-server.toml"
    if not definition_path.is_file():
        fail("The source directory needs an orcheo-server.toml")
    definition_bytes = definition_path.read_bytes()
    definition = server_definition.load(definition_path, contents=definition_bytes)
    trust_definition(args, definition_path, definition)
    server = definition["server"].get("command")
    if not server:
        fail("The source definition needs a server.command")
    if args.install or not shutil.which(server[0]):
        install = definition["install"].get("command")
        if not install:
            fail("The server is not installed and the definition has no install.command")
        executable = shutil.which(install[0])
        if (not executable and install[0] == "uv" and MANAGED_UV.is_file()
                and os.access(MANAGED_UV, os.X_OK)):
            executable = str(MANAGED_UV)
        if not executable:
            fail("The installation executable was not found", executable=install[0])
        sys.stderr.write(
            f"Install server from {root} using {install!r}?\n"
            "This runs code on the host and may access the network.\n"
        )
        if not args.install:
            if not sys.stdin.isatty() or ask("Run this installation command? [y/N]:").lower() != "y":
                fail("Installation was not approved; use --install for an approved unattended install")
        # Do not pass Orcheo tokens or workspace secrets to package build scripts.
        env = {key: os.environ[key] for key in
               ("PATH", "HOME", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "UV_CACHE_DIR")
               if key in os.environ}
        if getattr(args, "_managed_directory", None):
            env.update(UV_LINK_MODE="copy", UV_PYTHON_PREFERENCE="only-system",
                       UV_PYTHON_DOWNLOADS="never")
        home = None
        try:
            options = {}
            if getattr(args, "_managed_directory", None):
                builder = args._build_account
                home = Path(tempfile.mkdtemp(prefix="orcheo-build-"))
                os.chown(home, builder.pw_uid, builder.pw_gid)
                env.update(HOME=str(home), UV_CACHE_DIR=str(home / "cache"))
                options = {"user": builder.pw_uid, "group": builder.pw_gid, "extra_groups": []}
            result = subprocess.run([os.path.abspath(executable), *install[1:]], cwd=root, env=env,
                                    stdout=sys.stderr, stderr=sys.stderr, timeout=900, **options)
        except (OSError, subprocess.TimeoutExpired):
            fail("Server installation could not complete")
        finally:
            if home:
                shutil.rmtree(home, ignore_errors=True)
        if result.returncode or not shutil.which(server[0]):
            fail("Installation failed or did not produce the declared server executable")
    if getattr(args, "_managed_directory", None):
        seal_release(root, args._build_account.pw_uid, private=True)
        seal_managed_source(root, args._managed_group)
        if definition_path.read_bytes() != definition_bytes:
            fail("The server definition changed during installation; review it again")
        mark_managed_server(root, args.name, os.environ.get("ORCHEO_PROFILES", ""))
    args.server_command = [*server, *command[1:]]
    args.source_definition = definition_path


def make_profile(args):
    command = absolute_command(args.server_command)
    definition_path = getattr(args, "source_definition", None) or server_definition.locate(command)
    definition = server_definition.load(definition_path) if definition_path else {}
    verification = definition.get("verification", {})
    if args.use_definition_verification:
        if not definition_path:
            fail("No server definition was found")
        if args.test_command_json or args.review:
            fail("Choose either definition verification or explicit verification options")
        if verification.get("command"):
            args.test_command_json = json.dumps(verification["command"])
        if verification.get("review"):
            args.review = verification["review"]
        if not args.test_command_json or not args.review:
            fail("Definition verification requires both a command and a review")
    test = absolute_command(json_option(args.test_command_json, "--test-command-json")) if args.test_command_json else None
    if args.review and not test:
        fail("A reviewed contract requires a disposable test command")
    if args.credential_env and not server_definition.ENV_NAME.fullmatch(args.credential_env):
        fail("Invalid credential environment variable name")
    requirements = [
        {"env": item["env"], "description": item.get("description", ""),
         "required": item.get("required", True)}
        for item in definition.get("secrets", [])
    ]
    if requirements and args.credential_env:
        fail("The server definition already declares its secrets")
    if args.secret_id and not args.credential_env and len(requirements) != 1:
        fail("Supply a credential environment name for this secret")
    sandbox = definition.get("sandbox", {})
    if sandbox.get("network") and not args.network:
        fail("The server requests network access; review it and pass --network to grant it")
    artifacts = list(dict.fromkeys([
        *([str(args._managed_directory)] if getattr(args, "_managed_directory", None) else []),
        command[0],
        *[os.path.abspath(p) for p in command[1:] if os.path.isabs(p) and Path(p).exists()],
        *([test[0]] if test else []),
        *([os.path.abspath(p) for p in test[1:] if os.path.isabs(p) and Path(p).exists()] if test else []),
        *args.artifact, *definition.get("build", {}).get("artifacts", []),
        *([str(definition_path)] if definition_path else []),
    ]))
    extra_mounts = [*args.read_only_path, *sandbox.get("read_only_paths", [])]
    if args.network and not args.development:
        extra_mounts.extend(SYSTEM_NETWORK_MOUNTS)
    for path in [*artifacts, *extra_mounts]:
        if not Path(path).is_absolute() or not Path(path).exists():
            fail("Artifact and mount paths must exist and be absolute")
    mounts = list(dict.fromkeys([
        *[p for p in ("/usr", "/lib", "/lib64") if Path(p).exists()],
        *artifacts, *extra_mounts,
    ]))
    profile = {"package": args.name, "command": command, "artifacts": artifacts,
               "readOnlyPaths": mounts, "timeout": 30}
    if args.network:
        profile["network"] = True
    if test:
        profile["offlineTestCommand"] = test
    if requirements:
        profile["credentialRequirements"] = requirements
    if args.credential_env:
        profile["credentialEnv"] = args.credential_env
    if not test:
        # Discovery verifies the advertised contract without invoking any tools.
        profile["schemaOnly"] = True
    return profile


def discover(profile, development):
    binding = {"package": profile["package"], "build": build_digest(profile)}
    command, env = launch(profile, binding, testing=True, development=development)
    identity = discovery_identity(development=development)
    session = StdioSession(command, env, profile.get("timeout", 30), process_identity=identity)
    try:
        session.verify({})
        verify_production_tools(profile, binding, session.schemas, development=development,
                                process_identity=identity)
        return {name: {"schema": tool["inputSchema"], "output": tool.get("outputSchema"),
                       "fingerprint": fingerprint(tool)}
                for name, tool in sorted(session.schemas.items())}
    finally:
        session.close()


def ask(prompt):
    sys.stderr.write(prompt + " ")
    sys.stderr.flush()
    value = sys.stdin.readline()
    if not value:
        fail("Review was interrupted")
    return value.strip()


def worker_unit(args, workspace):
    """Find the installed worker so the runtime check can acquire its slot."""
    unit = args.worker_unit
    if not unit and not args.development and sys.platform == "linux" and shutil.which("systemctl"):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", workspace):
            fail("Supply --worker-unit for this workspace")
        unit = f"orcheo-worker@{workspace}.service"
    if unit and not re.fullmatch(r"orcheo-worker(?:@[A-Za-z0-9_-]+)?\.service", unit):
        fail("Invalid systemd worker unit")
    if not unit:
        return None
    try:
        result = subprocess.run(["systemctl", "is-active", "--quiet", unit],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        fail("Cannot inspect the worker unit")
    if result.returncode == 0:
        return unit
    if result.returncode == 1 and not args.worker_unit:
        # A Linux development container may have systemctl without systemd.
        return None
    if result.returncode not in (3, 4):
        fail("Cannot inspect the worker unit")
    return None


def control_worker(action, unit):
    try:
        result = subprocess.run(["systemctl", action, unit], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=300)
        if result.returncode:
            raise OSError
    except (OSError, subprocess.TimeoutExpired):
        raise Diagnostic("WORKER_CONTROL_FAILED", exit_code=3, unit=unit) from None


def wait_for_idle(api):
    """Wait for running work to finish after dispatch has been paused."""
    deadline = time.monotonic() + 300
    while True:
        status = api("GET", "/workspace")
        if not status["paused"]:
            raise Diagnostic("WORKSPACE_PAUSE_REQUIRED", exit_code=3)
        if not status["activeRuns"]:
            return
        if time.monotonic() >= deadline:
            raise Diagnostic("WORKER_ACTIVE_RUNS", exit_code=3)
        time.sleep(2)


def check_shared_runtime(api):
    """Wait for a short background task to release the workspace slot."""
    deadline = time.monotonic() + 30
    while True:
        try:
            return api("POST", "/runtime/check", {}, timeout=900)
        except Diagnostic as exc:
            if exc.data["code"] not in ("WORKER_SLOT_HELD", "WORKER_SESSION_HELD") or time.monotonic() >= deadline:
                raise
            time.sleep(1)


def interactive_review(tools):
    for name in tools:
        sys.stderr.write(f"  {name}  write (default)\n")
    names = [name.strip() for name in ask("Enable tools (comma separated):").split(",") if name.strip()]
    if not names or len(set(names)) != len(names) or any(name not in tools for name in names):
        fail("Select distinct discovered tools")
    review = {}
    for name in names:
        sys.stderr.write("Input schema: " + json.dumps(tools[name]["schema"], ensure_ascii=False) + "\n")
        if tools[name]["output"]:
            sys.stderr.write("Output schema: " + json.dumps(tools[name]["output"], ensure_ascii=False) + "\n")
        effect = ask(f"{name} effect [write/read] (write):") or "write"
        default = "json" if tools[name]["output"] else "text"
        decoder = ask(f"{name} decoder [text/json] ({default}):") or default
        success = json_option(ask('Success case JSON ({"args": {...}, "expect": ...}):'), "success")
        failure = json_option(ask('Failure case JSON ({"args": {...}, "expectError": "MCP_TOOL_ERROR"}):'),
                              "failure")
        review[name] = {"effect": effect, "decoder": decoder, "success": success, "failure": failure}
    return review


def make_manifest(package, tools, review):
    if not isinstance(review, dict) or not review:
        fail("Review must select at least one tool")
    manifest = {"package": package, "version": "1.0.0", "tools": {}}
    cases = {}
    for name, selection in review.items():
        if name not in tools or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name):
            fail("Invalid or undiscovered tool")
        if not isinstance(selection, dict):
            fail("Invalid tool review", tool=name)
        effect = selection.get("effect", "write")
        decoder = selection.get("decoder")
        if effect not in ("read", "write") or decoder not in ("text", "json"):
            fail("Choose read or write and text or json", tool=name)
        result = selection.get("result") or (
            {"type": "string"} if decoder == "text" else tools[name]["output"] or {}
        )
        try:
            Draft202012Validator.check_schema(result)
            Draft202012Validator.check_schema(tools[name]["schema"])
        except Exception:
            fail("Invalid schema", tool=name)
        qualified = package + "." + name
        success, failure = selection.get("success"), selection.get("failure")
        for case, expected in ((success, "expect"), (failure, "expectError")):
            if (not isinstance(case, dict) or set(case) != {"args", expected}
                    or not isinstance(case["args"], dict)
                    or first_error(case["args"], tools[name]["schema"]) is not None):
                fail("Provide valid success and failure cases", tool=name)
        if (failure["expectError"] != "MCP_TOOL_ERROR"
                or first_error(success["expect"], result) is not None):
            fail("Invalid expected result or error", tool=name)
        summary = selection.get("summary") or f"Call {qualified}."
        if not isinstance(summary, str) or not summary.strip():
            fail("Invalid tool summary", tool=name)
        example = (f'from orcheo import END, START, StateGraph, tool\n'
                   f'operation = tool("{qualified}", version="1.0.0")\n'
                   f'graph = StateGraph()\ngraph.add_node("call", operation(**{success["args"]!r}))\n'
                   'graph.add_edge(START, "call")\ngraph.add_edge("call", END)\n'
                   'workflow = graph.compile(name="example", output={"result": state.call})')
        # The example uses state only in its final output expression.
        example = example.replace("StateGraph, tool", "StateGraph, state, tool")
        arguments = dict(tools[name]["schema"])
        if arguments.get("type") != "object":
            fail("Tool arguments must be an object schema", tool=name)
        arguments.setdefault("properties", {})
        manifest["tools"][name] = {
            "summary": summary, "effect": effect, "arguments": arguments,
            "result": result, "decoder": decoder, "policy": "none",
            "example": example, "upstreamFingerprint": tools[name]["fingerprint"],
        }
        cases[qualified] = [success, failure]
    return manifest, cases


def make_schema_manifest(package, tools):
    """Conservative defaults for a server without reviewed executable fixtures."""
    manifest = {"package": package, "version": "1.0.0", "tools": {}}
    for name, tool in tools.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name):
            fail("Invalid discovered tool name")
        arguments = dict(tool["schema"])
        if arguments.get("type") != "object":
            fail("Tool arguments must be an object schema", tool=name)
        arguments.setdefault("properties", {})
        result = tool["output"] or {}
        try:
            Draft202012Validator.check_schema(arguments)
            Draft202012Validator.check_schema(result)
        except Exception:
            fail("Invalid schema", tool=name)
        manifest["tools"][name] = {
            "summary": f"Call {package}.{name}.", "effect": "write",
            "arguments": arguments, "result": result, "decoder": "json", "policy": "none",
            "example": f'tool("{package}.{name}", version="1.0.0")',
            "upstreamFingerprint": tool["fingerprint"],
        }
    return manifest


@contextmanager
def profile_lock(path):
    """Report host permission failures before exposing a generic I/O error."""
    try:
        with open(str(path) + ".lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
    except PermissionError:
        fail(PROFILE_WRITE_HINT)


def check_profile_write_access(path):
    """Check both the writer lock and directory before registration starts."""
    with profile_lock(path):
        # An existing writable lock does not imply the directory is writable.
        with tempfile.TemporaryFile(dir=path.parent):
            pass


def profile_addition(original, path, name, profile):
    """Prepare and verify an edit without changing the original registry."""
    if path.suffix == ".toml":
        try:
            config = tomllib.loads(original.decode())
            if not config:
                config["profiles"] = {}
            if name in config["profiles"]:
                fail("Profile already exists")
            config["profiles"][name] = profile
            addition = "\n[profiles." + toml_value(name) + "]\n"
            addition += "".join(toml_value(k) + " = " + toml_value(v) + "\n"
                                for k, v in profile.items())
            data = original + addition.encode()
            if tomllib.loads(data.decode()) != config:
                raise ValueError
            return data
        except (ValueError, KeyError, TypeError, UnicodeError):
            fail("Cannot safely extend this TOML layout; use separate [profiles.NAME] tables")
    if path.suffix != ".json":
        fail("Use a JSON or TOML profile registry")
    config = parse_json(original)
    if name in config["profiles"]:
        fail("Profile already exists")
    config["profiles"][name] = profile
    return json.dumps(config, indent=2, ensure_ascii=False).encode() + b"\n"


def save_profile(path, name, profile):
    # Serialize writers using a separate lock so the file can be replaced atomically.
    with profile_lock(path):
        read_profiles(path)
        data = profile_addition(path.read_bytes(), path, name, profile)
        stat = path.stat()
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                temporary = out.name
                info = os.fstat(out.fileno())
                if (info.st_uid, info.st_gid) != (stat.st_uid, stat.st_gid):
                    os.fchown(out.fileno(), stat.st_uid, stat.st_gid)
                os.fchmod(out.fileno(), stat.st_mode & 0o777)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
            temporary = None
        finally:
            if temporary:
                os.unlink(temporary)


def replace_profile(path, name, previous, profile):
    """Replace a reviewed host profile while retaining its previous definition."""
    with profile_lock(path):
        if read_profiles(path).get(name) != previous:
            fail("The host profile changed during review")
        original = path.read_bytes()
        if path.suffix == ".toml":
            data = without_profile(path, name)
            addition = "\n[profiles." + toml_value(name) + "]\n"
            addition += "".join(toml_value(k) + " = " + toml_value(v) + "\n"
                                for k, v in profile.items())
            data += addition.encode()
            tomllib.loads(data.decode())
        else:
            config = parse_json(original)
            config["profiles"][name] = profile
            data = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
        backup = path.with_name(path.name + ".previous-" + secrets.token_hex(8))
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(original)
            file.flush()
            os.fsync(file.fileno())
        replace_profile_file(path, data)
        return backup


def development_host_directory():
    """Find a checkout with a development registry and environment file."""
    for root in (Path.cwd(), Path(__file__).resolve().parents[2]):
        if existing_profile_path(root / ".orcheo-dev") and (root / ".env").is_file():
            return root
    return None


def configure_add_environment(args):
    """Select development discovery only for a local development checkout."""
    from urllib.parse import urlsplit

    from .cli import api_url
    from .profile_store import configure_registration_environment

    host_file = getattr(args, "env_file", None) or (
        None if args.development else default_host_environment()
    )
    if host_file:
        load_host_environment(args, api_only=True, selected_file=host_file)
    root = None
    if not host_file and not any(
        os.environ.get(key) for key in ("ORCHEO_DSN", "ORCHEO_PROFILES", "ORCHEO_URL")
    ):
        root = development_host_directory()
    configure_registration_environment(root)
    if (root and os.environ.get("ORCHEO_PROFILES")
            and Path(os.environ["ORCHEO_PROFILES"]).resolve() in {
                (root / ".orcheo-dev" / name).resolve() for name in ("profiles.toml", "profiles.json")
            }
            and urlsplit(api_url()).hostname in ("localhost", "127.0.0.1", "::1")):
        args.development = True


def default_host_environment():
    """Select the managed default only for root with no workspace settings."""
    selectors = ("ORCHEO_DSN", "ORCHEO_PROFILES", "ORCHEO_URL", "ORCHEO_PORT",
                 "ORCHEO_WORKSPACE", "ORCHEO_SHARED_WORKSPACES")
    if os.geteuid() != 0 or any(os.environ.get(key) for key in selectors):
        return None
    try:
        DEFAULT_HOST_ENV_FILE.lstat()
    except FileNotFoundError:
        return None
    return DEFAULT_HOST_ENV_FILE


def load_host_environment(args, *, api_only=False, selected_file=None):
    """Load service settings for direct host administration without executing shell code."""
    import shlex

    explicit = getattr(args, "env_file", None)
    path = Path(selected_file or explicit) if selected_file or explicit else (
        None if args.development else default_host_environment()
    )
    automatic = path is not None and not explicit
    root = None
    if not path and (args.development or not any(
        os.environ.get(key) for key in ("ORCHEO_DSN", "ORCHEO_PROFILES")
    )):
        root = development_host_directory()
    if root:
        args.development = True
        path = root / ".env"
    if path:
        allowed = {"ORCHEO_PROFILES", "ORCHEO_TOKEN", "ORCHEO_WORKSPACE", "ORCHEO_SHARED_WORKSPACES",
                   "ORCHEO_URL", "ORCHEO_PORT"}
        if not api_only:
            allowed.update({"PGPASSWORD", "PGPASSFILE", "ORCHEO_DSN", "ORCHEO_STATE_DIR",
                            "ORCHEO_PAYLOAD_KEY", "ORCHEO_CREDENTIAL_KEY", "ORCHEO_PUBLIC_URL"})
        try:
            if automatic:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, encoding="utf-8") as file:
                    info = os.fstat(file.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                        fail("The default environment file must be owned by root and not writable by others")
                    contents = file.read()
            else:
                contents = path.read_text(encoding="utf-8")
            for line in contents.splitlines():
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].lstrip()
                key, sep, value = line.partition("=")
                key = key.strip()
                if sep and key in allowed and key not in os.environ:
                    parts = shlex.split(value, comments=True, posix=True)
                    if len(parts) > 1:
                        fail("Invalid host environment file")
                    os.environ[key] = parts[0] if parts else ""
        except (OSError, ValueError):
            fail("Cannot read host environment file")
    if not os.environ.get("ORCHEO_PROFILES"):
        if root:
            os.environ["ORCHEO_PROFILES"] = existing_profile_path(root / ".orcheo-dev")
        else:
            production = configured_profile_path()
            if production:
                os.environ["ORCHEO_PROFILES"] = production


def without_profile(path, name):
    """Produce a verified edit, preserving unrelated TOML sections and comments."""
    original = path.read_bytes()
    if path.suffix != ".toml":
        config = parse_json(original)
        config["profiles"].pop(name)
        return (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
    config = tomllib.loads(original.decode())
    del config["profiles"][name]
    lines = original.decode().splitlines(keepends=True)
    kept, dropping = [], False
    for line in lines:
        if line.lstrip().startswith("["):
            try:
                header = tomllib.loads(line)
            except ValueError:
                header = {}
            if header:
                dropping = name in header.get("profiles", {}) if isinstance(header.get("profiles"), dict) else False
        if not dropping:
            kept.append(line)
    data = "".join(kept).encode()
    try:
        parsed = tomllib.loads(data.decode())
        if "profiles" not in parsed:
            # Keep the registry readable when the last profile was its only table.
            data += b"\n[profiles]\n"
            parsed = tomllib.loads(data.decode())
        if parsed != config:
            fail("Cannot safely edit this TOML layout; use --keep-profile and edit it on the host")
    except ValueError:
        fail("Cannot safely edit this TOML layout; use --keep-profile and edit it on the host")
    return data


@contextmanager
def prepared_profile_file(path, data):
    """Prepare an atomic replacement, including ownership, before any mutation."""
    stat = path.stat()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            temporary = out.name
            info = os.fstat(out.fileno())
            if (info.st_uid, info.st_gid) != (stat.st_uid, stat.st_gid):
                os.fchown(out.fileno(), stat.st_uid, stat.st_gid)
            os.fchmod(out.fileno(), stat.st_mode & 0o777)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        yield temporary
    finally:
        if temporary:
            failed = sys.exc_info()[0] is not None
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError:
                # Preserve the original failure, especially an incomplete removal.
                if not failed:
                    raise


def replace_profile_file(path, data):
    with prepared_profile_file(path, data) as temporary:
        os.replace(temporary, path)


def remove_server(args):
    """Remove a local connection from the selected workspace and its host profile."""
    from .cli import local_service
    from .workspaces import valid_id

    if not re.fullmatch(r"[a-z][a-z0-9_-]*", args.name) or bundled.reserved(args.name):
        fail("Choose a non-builtin host profile")
    configured = os.environ.get("ORCHEO_PROFILES")
    token = os.environ.get("ORCHEO_TOKEN")
    if not configured or not token:
        fail("Set ORCHEO_PROFILES and an administrator ORCHEO_TOKEN")
    path = Path(configured).resolve()
    workspace = args.workspace or os.environ.get("ORCHEO_WORKSPACE", "default")
    if not valid_id(workspace):
        fail("Invalid workspace")
    service = local_service(workspace, development=args.development)
    # The registry lock coordinates with servers add. Workspace API requests
    # cannot invoke the host-only removal path.
    with profile_lock(path):
        if args.name not in read_profiles(path):
            fail("Host profile does not exist")
        with service.storage.connect() as conn:
            service.authorize(conn, token, "administer")
            rows = conn.execute(
                "SELECT workspace_id,id FROM connections WHERE record->>'profile'=%s "
                "AND NOT COALESCE((record->>'removed')::boolean,false) "
                "AND COALESCE(record->>'kind','local')='local' ORDER BY workspace_id,id",
                (args.name,),
            ).fetchall()
        selected = [r for r in rows if r["workspace_id"] == workspace
                    and (not args.connection_id or r["id"] == args.connection_id)]
        if len(selected) > 1 or (args.connection_id and not selected):
            fail("Select one matching connection with --connection-id")
        connection = selected[0]["id"] if selected else None
        if not connection and args.keep_profile:
            fail("No matching connection in the selected workspace")
        others = [r for r in rows if not (r["workspace_id"] == workspace and r["id"] == connection)]
        if others and not args.keep_profile:
            fail("Other connections use this profile; remove them first or use --keep-profile")
        data = None if args.keep_profile else without_profile(path, args.name)
        preview = service.remotes.remove(token, connection, dry_run=True, host_local=True) if connection else {}
        result = {"profile": args.name, "workspace": workspace, "connectionId": connection,
                  "removeProfile": not args.keep_profile, **preview}
        if args.dry_run:
            return result
        if preview.get("blocked") and args.accept_impact != preview["impactDigest"]:
            if args.yes or not sys.stdin.isatty():
                raise Diagnostic("IMPACT_ACCEPTANCE_REQUIRED", exit_code=3, **preview)
        if not args.yes:
            sys.stderr.write(json.dumps(result, indent=2) + "\n")
            if not sys.stdin.isatty() or ask("Remove this local server? [y/N]:").lower() != "y":
                raise Diagnostic("REGISTRATION_CANCELLED", exit_code=1)
        # A writable lock does not establish that the directory allows replacement,
        # or that the replacement can retain the original file's ownership.
        with (prepared_profile_file(path, data) if data is not None else nullcontext()) as temporary:
            if connection:
                service.remotes.remove(token, connection, accept=preview["impactDigest"], host_local=True)
            if data is not None:
                try:
                    # Check again after removal in case another workspace registered it.
                    with service.storage.connect() as conn:
                        used = conn.execute(
                            "SELECT 1 FROM connections WHERE record->>'profile'=%s "
                            "AND NOT COALESCE((record->>'removed')::boolean,false) LIMIT 1", (args.name,)
                        ).fetchone()
                    if used:
                        fail("Profile is still in use")
                    os.replace(temporary, path)
                except (OSError, Diagnostic) as exc:
                    hint = {"hint": PROFILE_WRITE_HINT} if isinstance(exc, PermissionError) else {}
                    raise Diagnostic("SERVER_REGISTRATION_INCOMPLETE", exit_code=3,
                                     stage="remove profile", profile=args.name,
                                     profileFile=str(path), **hint) from None
        return {**result, "removed": True, "restartServices": data is not None}


def add_server(args, api):
    """Clean up an unused managed checkout after preview or an early failure."""
    try:
        return register_server(args, api)
    finally:
        directory = getattr(args, "_managed_directory", None)
        if directory and not getattr(args, "_keep_managed_directory", False):
            try:
                shutil.rmtree(directory)
            except OSError:
                sys.stderr.write(f"Could not remove unused managed checkout {directory}\n")


def inherit_profile_options(args, previous):
    """Retain host access granted to the previous release unless explicitly extended."""
    if args.secret_id:
        fail("Change workspace secret bindings separately from a replacement")
    if args.credential_env and args.credential_env != previous.get("credentialEnv"):
        fail("Change credential settings separately from a replacement")
    args.credential_env = previous.get("credentialEnv")
    args.network = bool(args.network or previous.get("network"))
    # The new release brings its own files. Depending on the previous ones would
    # break the server when they change or are removed.
    releases = MANAGED_SERVERS / ".releases"
    # A directory holding a definition is the previous release's source, which
    # may be a checkout registered before releases were managed.
    sources = [Path(p).parent for p in previous.get("artifacts", [])
               if Path(p).name == "orcheo-server.toml"]
    commands = {os.path.normpath(p) for p in (
        *previous.get("command", []), *previous.get("offlineTestCommand", []))}
    dropped = {}

    def external(path):
        location = Path(os.path.normpath(path))
        if location.is_relative_to(releases):
            return False
        if str(location) in commands or any(location.is_relative_to(source) for source in sources):
            dropped[path] = None
            return False
        return True

    args.artifact = list(dict.fromkeys([
        *(p for p in previous.get("artifacts", []) if external(p)), *args.artifact,
    ]))
    args.read_only_path = list(dict.fromkeys([
        *(p for p in previous.get("readOnlyPaths", []) if external(p)), *args.read_only_path,
    ]))
    if dropped:
        sys.stderr.write(f"Not carried over from the previous release: {', '.join(dropped)}\n"
                         "Pass --artifact or --read-only-path for any the new release still needs.\n")


def require_profile_workspaces_paused(name):
    """Check every workspace using a host profile, including shared deployments."""
    from .cli import local_service
    from .storage import Storage

    service = local_service()
    with service.storage.connect() as conn:
        service.authorize(conn, os.environ.get("ORCHEO_TOKEN"), "administer")
        workspaces = [r["workspace_id"] for r in conn.execute(
            "SELECT DISTINCT workspace_id FROM connections WHERE record->>'profile'=%s "
            "AND NOT COALESCE((record->>'removed')::boolean,false) "
            "AND COALESCE(record->>'kind','local')='local'", (name,))]
    for workspace in workspaces:
        storage = Storage(service.storage.dsn, workspace, service.storage.directory)
        with storage.transaction(snapshot=True) as (conn, state, verified):
            active = conn.execute(
                "SELECT count(*) AS n FROM runs WHERE workspace_id=%s AND record->>'state'='running'",
                (workspace,),
            ).fetchone()["n"]
            if not verified or not state["paused"] or active:
                raise Diagnostic("WORKSPACE_PAUSE_REQUIRED", exit_code=3, workspace=workspace)


def registered_manifest(api, name):
    """Find the immutable local manifest used by this registration format."""
    return next((m for m in api("GET", "/packages")["manifests"]
                 if m["package"] == name and m["version"] == "1.0.0"
                 and m.get("kind") != "remote"), None)


def register_server(args, api):
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", args.name) or bundled.reserved(args.name) or args.name == "github":
        fail("Choose an unused package name")
    configured = os.environ.get("ORCHEO_PROFILES")
    if not configured:
        fail("Set ORCHEO_PROFILES to the service's existing profile file")
    path = Path(configured).resolve()
    previous = read_profiles(path).get(args.name)
    if previous is not None and not args.replace:
        fail("Profile already exists")
    if args.replace and previous is None:
        fail("No existing profile to replace")
    # Check the registry layout before installing or launching any server. The
    # actual edit is checked again under the writer lock when it is committed.
    if args.replace:
        without_profile(path, args.name)
    else:
        profile_addition(path.read_bytes(), path, args.name, {})
    if not getattr(args, "preview", False):
        check_profile_write_access(path)
    status = api("GET", "/workspace")
    if "administer" not in status["permissions"] or not status["verified"]:
        raise Diagnostic("ACCESS_DENIED", exit_code=3)
    if args.replace and (not status["paused"] or status["activeRuns"]):
        raise Diagnostic("WORKSPACE_PAUSE_REQUIRED", exit_code=3)
    if args.replace:
        inherit_profile_options(args, previous)
        require_profile_workspaces_paused(args.name)
    # A source directory can supply an installation command. Authorization is
    # checked above before any host-side installation runs.
    prepare_source(args)
    definition_path = getattr(args, "source_definition", None) or server_definition.locate(absolute_command(args.server_command))
    trust_definition(args, definition_path)
    profile = make_profile(args)
    if args.replace:
        profile["timeout"] = previous.get("timeout", 30)
        if profile.get("credentialRequirements") != previous.get("credentialRequirements"):
            fail("Change credential requirements separately from a replacement")
    if args.development:
        sys.stderr.write("Development discovery runs the server on the host without Linux confinement.\n")
    tools = discover(profile, args.development)
    if not tools:
        fail("Server listed no tools")
    if args.preview:
        return {"profile": args.name, "build": build_digest(profile), "tools": tools}
    if args.replace:
        if not getattr(args, "_managed_directory", None):
            fail("Replacement requires a managed source checkout")
        if previous.get("package") != args.name:
            fail("The existing profile belongs to another package")
        if previous.get("offlineTestCommand") and not profile.get("offlineTestCommand"):
            fail("Supply the new release's verification command before replacement")
        if previous.get("contractTests"):
            profile["contractTests"] = previous["contractTests"]
            profile.pop("schemaOnly", None)
        if previous.get("schemaOnly"):
            profile["schemaOnly"] = True
        manifest = registered_manifest(api, args.name)
        if not manifest or any(
            name not in tools or contract.get("upstreamFingerprint") != tools[name]["fingerprint"]
            for name, contract in manifest["tools"].items()
        ):
            fail("Tool contracts changed; register the release under a new server name")
        status = api("GET", "/workspace")
        if "administer" not in status["permissions"] or not status["verified"]:
            raise Diagnostic("ACCESS_DENIED", exit_code=3)
        if not status["paused"] or status["activeRuns"]:
            raise Diagnostic("WORKSPACE_PAUSE_REQUIRED", exit_code=3)
        require_profile_workspaces_paused(args.name)
        build = build_digest(profile)
        args._keep_managed_directory = True
        backup = replace_profile(path, args.name, previous, profile)
        return {"profile": args.name, "build": build, "previousRegistry": str(backup),
                "restartServices": True, "approvalRequired": True}
    schema_only = profile.get("schemaOnly") and not args.review
    if schema_only:
        review = None
    elif args.review:
        try:
            review = parse_json(Path(args.review).read_bytes())
        except (OSError, ValueError, UnicodeError):
            fail("Cannot read review file")
    else:
        if not sys.stdin.isatty():
            fail("Use --review with a reviewed JSON file for noninteractive registration")
        review = interactive_review(tools)
    if schema_only:
        manifest = make_schema_manifest(args.name, tools)
        review = manifest["tools"]
    else:
        manifest, cases = make_manifest(args.name, tools, review)
        profile["contractTests"] = cases
    existing = registered_manifest(api, args.name)
    if existing is not None and existing != manifest:
        fail("This name has a different immutable package; register the release under a new server name")
    build = build_digest(profile)
    connection_id = api("GET", "/connections/new-id")["id"]
    contracts = {args.name + "." + name: tools[name]["fingerprint"] for name in review}
    connection = {"id": connection_id, "alias": args.name, "package": args.name,
                  "profile": args.name, "build": build, "enabled": True,
                  "allowedTools": list(contracts), "contracts": contracts, "policy": {}}
    if args.secret_id:
        requirements = profile.get("credentialRequirements", [])
        if requirements:
            connection["secretBindings"] = {requirements[0]["env"]: args.secret_id}
        else:
            connection["secretId"] = args.secret_id
    status = api("GET", "/workspace")
    if "administer" not in status["permissions"] or not status["verified"]:
        raise Diagnostic("ACCESS_DENIED", exit_code=3)
    shared = status.get("sharedWorkspaces", False)
    if shared and args.worker_unit:
        fail("Do not stop a shared worker for workspace registration")
    unit = None if shared else worker_unit(args, status["workspace"])
    if not args.review or args.use_definition_verification:
        sys.stderr.write(f"Server: {args.name}\nCommand: {profile['command']!r}\n"
                         f"Network: {bool(args.network)}\n"
                         f"Read-only mounts: {profile['readOnlyPaths']!r}\n")
        for name, selection in review.items():
            sys.stderr.write(f"  {name}: {selection.get('effect', 'write')}\n")
        if profile.get("credentialRequirements") or profile.get("credentialEnv"):
            sys.stderr.write("Bind required workspace secrets on the Connections page after registration.\n")
        if schema_only:
            sys.stderr.write("Tools are classified as writes. Verification checks schemas only.\n")
        if not status["paused"]:
            sys.stderr.write("Registration will pause workspace dispatch during verification, then resume it.\n")
        if unit:
            sys.stderr.write(f"Registration will stop and start {unit} for verification. "
                             "It will wait for active runs to finish first.\n")
        if ask("Register this server? [y/N]:").lower() != "y":
            raise Diagnostic("REGISTRATION_CANCELLED", exit_code=1)
    # Validate serialization before committing any changes.
    if path.suffix == ".toml":
        toml_value(profile)
    stage = "recovery files"
    recovery = None
    paused_here = False
    worker_stopped = False
    try:
        recovery = Path(tempfile.mkdtemp(prefix=f".orcheo-{args.name}-", dir=path.parent))
        (recovery / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        (recovery / "connections.json").write_text(json.dumps({"connections": [connection]}, indent=2) + "\n")
        stage = "profile"
        # A profile may refer to this directory even if a later step fails.
        args._keep_managed_directory = True
        save_profile(path, args.name, profile)
        stage = "pause"
        if not status["paused"]:
            paused_here = True
            api("POST", "/workspace/pause", {})
        if unit or shared:
            stage = "wait for active runs"
            wait_for_idle(api)
        if unit:
            stage = "stop worker"
            worker_stopped = True
            control_worker("stop", unit)
        stage = "package"
        api("POST", "/packages", {"manifest": manifest, "recommend": True})
        stage = "connection"
        body = {"connections": [connection], "dryRun": True}
        preview = api("POST", "/connections", body)
        if preview["blocked"]:
            raise Diagnostic("IMPACT_ACCEPTANCE_REQUIRED", exit_code=3)
        api("POST", "/connections", {**body, "dryRun": False})
        stage = "verify"
        check = (check_shared_runtime(api) if shared else
                 api("POST", "/runtime/check", {}, timeout=900))
        if not check["contractTestsPassed"] or check["blocked"]:
            raise Diagnostic("SERVER_REGISTRATION_CHECK_FAILED", exit_code=3)
        if worker_stopped:
            stage = "start worker"
            control_worker("start", unit)
            worker_stopped = False
        if paused_here:
            stage = "resume"
            api("POST", "/workspace/resume", {})
    except (Diagnostic, OSError, ValueError) as exc:
        if isinstance(exc, PermissionError) and recovery is None:
            fail(PROFILE_WRITE_HINT)
        code = exc.data["code"] if isinstance(exc, Diagnostic) else "INVALID_CONFIG"
        permission_hint = (PROFILE_WRITE_HINT if isinstance(exc, PermissionError) or
                           isinstance(exc, Diagnostic) and exc.data.get("reason") == PROFILE_WRITE_HINT else None)
        raise Diagnostic("SERVER_REGISTRATION_INCOMPLETE", exit_code=3, stage=stage,
                         cause=code, profile=args.name, profileFile=str(path),
                         **({"hint": permission_hint} if permission_hint else {}),
                         recoveryDirectory=str(recovery) if recovery else None,
                         connectionId=connection_id, workspaceMayBePaused=bool(status["paused"] or paused_here),
                         workerMayBeStopped=worker_stopped, workerUnit=unit) from None
    return {"profile": args.name, "connectionId": connection_id, "build": build,
            "tools": list(contracts), "verified": True,
            "verification": "schema-only" if schema_only else "contract-tests",
            "workspaceResumed": paused_here,
            "registrationFiles": str(recovery)}
