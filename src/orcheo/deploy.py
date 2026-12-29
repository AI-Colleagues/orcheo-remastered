"""Install and upgrade a single Ubuntu Orcheo workspace using systemd."""

from __future__ import annotations

import argparse
import base64
import contextlib
import getpass
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .core import Diagnostic, envelope


ROOT = Path("/opt/orcheo")
CONFIG = Path("/etc/orcheo/default.env")
SETTINGS = Path("/etc/orcheo/deploy.json")
ENTRY = Path("/usr/local/bin/orcheo-deploy")
BACKUPS = Path("/var/backups/orcheo")
UV = Path("/opt/orcheo-tools/uv/bin/uv")
PG_BIN = Path("/usr/lib/postgresql/17/bin")
DEFAULT_STATE = "/mnt/orcheo-state/workspace"
UNITS = ("api", "worker", "beat")


def add_arguments(commands):
    install = commands.add_parser("install", help="Install a new Ubuntu workspace")
    install.add_argument("--source", help="Git checkout (defaults to the current checkout)")
    install.add_argument(
        "--state-dir", default=DEFAULT_STATE,
        help=f"Directory on the state volume (default {DEFAULT_STATE})",
    )
    install.add_argument("--public-url", default="http://localhost:8745")
    upgrade = commands.add_parser("upgrade", help="Deploy the latest main revision")
    upgrade.add_argument("--source", help="Git checkout, needed when adopting an installation")
    for parser in (install, upgrade):
        parser.add_argument("--deploy-user", help="Unprivileged user with Git access")
    commands.add_parser("status", help="Show the installed release and service states")
    commands.add_parser("doctor", help="Run the host checks with the workspace configuration")


def failed(step, **details):
    raise Diagnostic("DEPLOY_FAILED", exit_code=1, step=step, **details)


def run(step, args, *, input=None, stdin=None, stdout=subprocess.PIPE):
    try:
        result = subprocess.run(
            [str(arg) for arg in args], input=input, stdin=stdin, stdout=stdout,
            stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        failed(step)
    if result.returncode:
        failed(step)
    return result.stdout


def progress(message):
    print(message, file=sys.stderr, flush=True)


def as_user(user, *args):
    return ["runuser", "-u", user, "--", *args]


def require_root():
    if sys.platform != "linux" or os.geteuid() != 0:
        failed("run-with-sudo-on-ubuntu")


def require_ubuntu():
    import platform

    try:
        release = platform.freedesktop_os_release()
    except OSError:
        failed("ubuntu-24.04-required")
    if release.get("ID") != "ubuntu" or release.get("VERSION_ID") != "24.04":
        failed("ubuntu-24.04-required")


def read_settings():
    if not SETTINGS.exists():
        return {}
    try:
        return json.loads(SETTINGS.read_text())
    except (OSError, ValueError):
        failed("read-deployment-settings")


def service_command(command, *, root=False, release=ROOT):
    args = [
        "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
        "-p", "EnvironmentFile=" + str(CONFIG),
        "-p", "WorkingDirectory=" + str(release),
    ]
    if not root:
        args += ["-p", "User=orcheo"]
    return [*args, *command]


def service_json(*command, release=ROOT, allow_failed=False):
    step = " ".join(command[:2])
    try:
        result = subprocess.run(
            [str(arg) for arg in service_command(
                [release / ".venv/bin/orcheo", *command, "--json"], release=release,
            )],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        )
        response = json.loads(result.stdout)
    except (OSError, TypeError, ValueError):
        failed(step)
    if not allow_failed and (result.returncode or not response.get("ok")):
        failed(step, codes=[d.get("code") for d in response.get("diagnostics", [])])
    return response


def systemctl(action, *units):
    return run("systemctl " + action, ["systemctl", action, *units])


def status():
    services = {}
    for unit in UNITS:
        result = subprocess.run(
            ["systemctl", "is-active", f"orcheo-{unit}@default"],
            capture_output=True, text=True, check=False,
        ) if sys.platform == "linux" else None
        services[unit] = result.stdout.strip() if result else "unavailable"
    return {
        "release": str(ROOT.resolve()) if ROOT.exists() else None,
        "services": services,
        "configured": CONFIG.exists(),
    }


def prerequisites(installing):
    progress("Installing Ubuntu prerequisites")
    env = ["env", "DEBIAN_FRONTEND=noninteractive"]
    run("apt update", [*env, "apt-get", "update"])
    packages = ["git", "ca-certificates", "curl", "python3.12", "python3.12-venv",
                "bubblewrap", "libatomic1", "postgresql-common"]
    if installing:
        packages.append("redis-server")
    run("install prerequisites", [*env, "apt-get", "install", "-y", *packages])
    postgres_client(17)
    if not uv_binary():
        UV.parent.parent.parent.mkdir(parents=True, exist_ok=True)
        run("create uv environment", ["/usr/bin/python3.12", "-m", "venv", UV.parents[1]])
        run("install uv", [UV.parents[1] / "bin/python", "-m", "pip", "install", "uv"])
    if installing:
        systemctl("enable", "--now", "redis-server")


def postgres_client(major):
    directory = Path("/usr/lib/postgresql") / str(major) / "bin"
    if (directory / "pg_dump").exists():
        return directory
    env = ["env", "DEBIAN_FRONTEND=noninteractive"]
    script = Path("/usr/share/postgresql-common/pgdg/apt.postgresql.org.sh")
    if not script.exists():
        run("install PostgreSQL package tools", [
            *env, "apt-get", "install", "-y", "postgresql-common",
        ])
    if not Path("/etc/apt/sources.list.d/pgdg.sources").exists() and not Path(
        "/etc/apt/sources.list.d/pgdg.list"
    ).exists():
        run("configure PostgreSQL packages", [script], input=b"\n")
    run("update PostgreSQL packages", [*env, "apt-get", "update"])
    run("install PostgreSQL client", [
        *env, "apt-get", "install", "-y", f"postgresql-client-{major}",
    ])
    return directory


def uv_binary():
    return UV if UV.exists() else shutil.which("uv")


def deployment_user(args, settings):
    import pwd

    name = args.deploy_user or settings.get("deployUser") or os.environ.get("SUDO_USER")
    try:
        user = pwd.getpwnam(name or "")
    except KeyError:
        failed("select-deploy-user")
    if user.pw_uid == 0:
        failed("select-deploy-user")
    return user


def discover_source():
    here = Path.cwd()
    candidates = [here, *here.parents, Path(__file__).resolve().parents[2]]
    for candidate in candidates:
        if ((candidate / ".git").exists()
                and (candidate / "deploy/orcheo-deploy.py").is_file()
                and (candidate / "src/orcheo/deploy.py").is_file()):
            return candidate
    failed("source-required")


def source_revision(source, user):
    if not (source / ".git").exists():
        failed("locate-git-checkout")
    git = as_user(user.pw_name, "git", "-C", source)
    run("fetch main", [*git, "fetch", "origin", "refs/heads/main:refs/remotes/origin/main"])
    revision = run("resolve main", [*git, "rev-parse", "--verify", "origin/main^{commit}"])
    revision = revision.decode().strip()
    if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        failed("resolve main")
    run("main-must-include-deployment-cli", [
        *git, "cat-file", "-e", revision + ":deploy/orcheo-deploy.py",
    ])
    return revision


def stage(source, user, revision):
    release = Path("/opt") / ("orcheo-release-" + revision[:7])
    marker = release / ".orcheo-deploy-revision"
    if release.exists():
        if marker.is_file() and marker.read_text().strip() == revision:
            return release
        failed("release-directory-already-exists", release=str(release))
    progress("Preparing release " + revision[:7])
    release.mkdir(mode=0o755)
    os.chown(release, user.pw_uid, user.pw_gid)
    git = as_user(user.pw_name, "git", "-C", source, "archive", revision)
    try:
        archive = subprocess.Popen(git, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            run("extract release", as_user(user.pw_name, "tar", "-x", "-C", release),
                stdin=archive.stdout)
        finally:
            archive.stdout.close()
        if archive.wait():
            failed("archive release")
        run("install Python dependencies", as_user(
            user.pw_name, uv_binary(), "sync", "--project", release, "--locked", "--no-dev",
            "--python", "/usr/bin/python3.12", "--link-mode", "copy",
        ))
        browser_path = b"0"
        if CONFIG.exists():
            browser_path = run("read browser location", service_command(
                ["/usr/bin/python3", "-c",
                 "import os; print(os.environ.get('PLAYWRIGHT_BROWSERS_PATH') or '0')"],
                root=True, release=release,
            )).strip()
        browser = [release / ".venv/bin/orcheo", "browser", "install", "--json"]
        if browser_path == b"0":
            run("install Chromium", as_user(user.pw_name, "env", "PLAYWRIGHT_BROWSERS_PATH=0", *browser))
        else:
            run("install Chromium", service_command(browser, release=release))
        run("protect release", ["chown", "-R", "-h", "root:root", release])
        run("install Chromium system libraries", [
            "env", "DEBIAN_FRONTEND=noninteractive", release / ".venv/bin/python",
            "-I", "-m", "playwright", "install-deps", "chromium",
        ])
        marker.write_text(revision + "\n")
    except Diagnostic as exc:
        exc.data["release"] = str(release)
        raise
    except OSError:
        # Preserve the directory for inspection if staging fails.
        failed("stage-release", release=str(release))
    return release


def database_url(value):
    try:
        parts = urlsplit(value)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if (parts.scheme not in ("postgres", "postgresql") or not parts.hostname
                or not parts.username or parts.password or parts.fragment
                or any(k.lower() in ("password", "passfile", "sslpassword") for k in query)
                or (parts.hostname.endswith(".supabase.com") and parts.port == 6543)):
            failed("invalid-database-url")
        if parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            query["sslmode"] = "verify-full"
            query.setdefault("sslrootcert", "/etc/ssl/certs/ca-certificates.crt")
        return urlunsplit(parts._replace(query=urlencode(query)))
    except ValueError:
        failed("invalid-database-url")


def env_value(value):
    if any(c in value for c in ("\n", "\r", "\0")):
        failed("invalid-configuration-value")
    return '"' + "".join("\\" + c if c in '\\\"$`' else c for c in value) + '"'


def write_config(values, group):
    CONFIG.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    os.chown(CONFIG.parent, 0, group)
    os.chmod(CONFIG.parent, 0o750)
    fd = os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    with os.fdopen(fd, "w") as file:
        os.fchown(file.fileno(), 0, group)
        for key, value in values.items():
            file.write(key + "=" + env_value(value) + "\n")


def check_units(release):
    for unit in UNITS:
        source = release / f"deploy/orcheo-{unit}@.service"
        target = Path("/etc/systemd/system") / source.name
        # Preserve existing units when they match the previous release.
        if target.exists() and ROOT.exists():
            previous = ROOT / "deploy" / source.name
            if not previous.exists() or target.read_bytes() != previous.read_bytes():
                failed("custom-systemd-unit", unit=unit)
        elif target.exists() and target.read_bytes() != source.read_bytes():
            failed("custom-systemd-unit", unit=unit)
    if any(path.name != "default.env" for path in CONFIG.parent.glob("*.env")):
        failed("multiple-workspaces-require-manual-upgrade")


def switch_release(release):
    check_units(release)
    for unit in UNITS:
        source = release / f"deploy/orcheo-{unit}@.service"
        run("install systemd units", ["install", "-m", "0644", source, "/etc/systemd/system/"])
    systemctl("daemon-reload")
    link = ROOT.parent / ".orcheo-next"
    if link.exists() or link.is_symlink():
        failed("release-link-already-exists")
    link.symlink_to(release)
    # A manually installed release may be a directory. Preserve it for recovery.
    previous = None
    if ROOT.is_dir() and not ROOT.is_symlink():
        previous = ROOT.parent / ("orcheo-before-" + str(time.time_ns()))
        ROOT.rename(previous)
    try:
        os.replace(link, ROOT)
    except OSError:
        if previous is not None:
            previous.rename(ROOT)
        link.unlink(missing_ok=True)
        raise


# Runs with the workspace environment supplied by systemd. Connection details
# stay in the child environment and never appear in command arguments.
BACKUP_CODE = """
import os, subprocess, sys
from psycopg import pq
from psycopg.conninfo import conninfo_to_dict
params = conninfo_to_dict(os.environ["ORCHEO_DSN"])
names = {o.keyword.decode(): o.envvar.decode()
         for o in pq.Conninfo.get_defaults() if o.envvar}
if any(k not in names for k in params):
    sys.exit(1)
env = dict(os.environ)
env.update({names[k]: v for k, v in params.items()})
path, bin_dir = sys.argv[1:]
os.umask(0o077)
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    with os.fdopen(fd, "wb") as out:
        subprocess.run([bin_dir + "/pg_dump", "-Fc"], env=env, stdout=out,
                       stderr=subprocess.DEVNULL, check=True)
    subprocess.run([bin_dir + "/pg_restore", "-l", path],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
except Exception:
    os.unlink(path)
    sys.exit(1)
"""


def backup(release):
    progress("Backing up PostgreSQL")
    version = run("read PostgreSQL version", service_command(
        [release / ".venv/bin/python", "-c",
         "import os,psycopg; "
         "c=psycopg.connect(os.environ['ORCHEO_DSN']); "
         "print(c.info.server_version // 10000); c.close()"],
        root=True, release=release,
    ))
    try:
        major = int(version.strip())
    except ValueError:
        failed("read PostgreSQL version")
    if not 17 <= major <= 99:
        failed("unsupported-PostgreSQL-version")
    bin_dir = postgres_client(major)
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    if BACKUPS.stat().st_uid != 0 or BACKUPS.stat().st_mode & 0o077:
        failed("backup-directory-permissions")
    path = BACKUPS / ("pre-deploy-" + str(time.time_ns()) + ".dump")
    run("database backup", service_command(
        [release / ".venv/bin/python", "-c", BACKUP_CODE, path, bin_dir],
        root=True, release=release,
    ))
    return str(path)


def execute(args):
    if args.operation == "status":
        return status(), [], 0
    require_root()
    if args.operation == "doctor":
        response = service_json("doctor", allow_failed=True)
        data = response["data"]
        checks = [{"check": c["check"], "status": c["status"]} for c in data["checks"]]
        diagnostics = [
            {k: d[k] for k in ("code", "severity", "check") if k in d}
            for d in response["diagnostics"]
        ]
        return {"checks": checks}, diagnostics, 0 if response["ok"] else 1
    with deployment_lock():
        return execute_locked(args), [], 0


@contextlib.contextmanager
def deployment_lock():
    import fcntl

    fd = os.open("/run/lock/orcheo-deploy.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            failed("deployment-already-running")
        yield
    finally:
        os.close(fd)


def record_installation(source, user):
    SETTINGS.write_text(json.dumps({"source": str(source), "deployUser": user.pw_name}) + "\n")
    if not ENTRY.exists() and not ENTRY.is_symlink():
        ENTRY.symlink_to(ROOT / "deploy/orcheo-deploy.py")


def workspace_ready():
    # This also works with an installation that predates the status command.
    code = (
        'import json; from orcheo.cli import api; '
        's = api("GET", "/workspace"); '
        'print(json.dumps({k: s.get(k) for k in ("paused", "verified")}))'
    )
    output = run("read workspace state", service_command(
        [ROOT / ".venv/bin/python", "-c", code],
    ))
    try:
        state = json.loads(output)
    except ValueError:
        failed("read workspace state")
    if state.get("paused") is not False or state.get("verified") is not True:
        failed("workspace-recovery-required")
    for unit in UNITS:
        systemctl("is-active", f"orcheo-{unit}@default")


def check_state_filesystem(release):
    # Check with the staged build and service account before changing history.
    code = """
import os, sys, psycopg
from psycopg.rows import dict_row
from orcheo.doctor import Report, check_state_volume, data_directory_device
with psycopg.connect(os.environ['ORCHEO_DSN'], row_factory=dict_row) as conn:
    device = data_directory_device(conn)
    valid = device is not False and check_state_volume(
        Report(), os.environ['ORCHEO_STATE_DIR'], device)
sys.exit(0 if valid else 1)
"""
    run("independent-state-filesystem-required", service_command(
        [release / ".venv/bin/python", "-c", code], release=release,
    ))


def stop_background_services():
    group = run("read worker cgroup", [
        "systemctl", "show", "-p", "ControlGroup", "--value", "orcheo-worker@default",
    ]).decode().strip()
    if not group.startswith("/") or ".." in Path(group).parts:
        failed("read worker cgroup")
    systemctl("stop", "orcheo-beat@default", "orcheo-worker@default")
    events = Path("/sys/fs/cgroup") / group.lstrip("/") / "cgroup.events"
    if events.exists() and "populated 0" not in events.read_text().splitlines():
        failed("worker-cgroup-still-active")


def wait_for_api():
    for _ in range(30):
        try:
            service_json("workspace", "status")
            return
        except Diagnostic:
            time.sleep(1)
    failed("api-readiness")


def execute_locked(args):
    import pwd

    require_ubuntu()
    settings = read_settings()
    installing = args.operation == "install"
    if installing and (ROOT.exists() or ROOT.is_symlink() or CONFIG.exists()):
        failed("installation-already-exists")
    if not installing and (not ROOT.is_dir() or not CONFIG.is_file()):
        failed("installation-not-found")
    source_arg = args.source or settings.get("source") or discover_source()
    source = Path(source_arg).expanduser().resolve()
    if not (source / ".git").exists():
        failed("locate-git-checkout")
    user = deployment_user(args, settings)
    values = None
    if installing:
        state = Path(args.state_dir).expanduser().resolve()
        if not state.parent.is_dir() or state == Path("/"):
            failed("invalid-state-directory")
        if state.exists() and (not state.is_dir() or any(state.iterdir())):
            failed("state-directory-not-empty")
        device = (state if state.exists() else state.parent).stat().st_dev
        if device == Path("/").stat().st_dev:
            failed("independent-state-volume-required")
        if not sys.stdin.isatty():
            failed("interactive-credentials-required")
        print("PostgreSQL session URL (without password): ", end="", file=sys.stderr, flush=True)
        url = database_url(input().strip())
        password = getpass.getpass("Database password: ")
        if not password:
            failed("database-password-required")
        public = urlsplit(args.public_url)
        if (not public.hostname or public.username or public.password or public.query
                or public.fragment or public.path not in ("", "/")
                or (public.scheme != "https" and not (
                    public.scheme == "http" and public.hostname in ("localhost", "127.0.0.1")
                ))):
            failed("invalid-public-url")
        values = {
            "ORCHEO_DSN": url, "PGPASSWORD": password,
            "ORCHEO_STATE_DIR": str(state), "ORCHEO_PUBLIC_URL": args.public_url.rstrip("/"),
            "ORCHEO_PAYLOAD_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(),
            "ORCHEO_CREDENTIAL_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(),
            "ORCHEO_TOKEN": secrets.token_urlsafe(32),
            "ORCHEO_BROKER_URL": "redis://127.0.0.1:6379/0",
        }
    if installing or not uv_binary() or not (PG_BIN / "pg_dump").exists():
        prerequisites(installing)
    revision = source_revision(source, user)
    release = stage(source, user, revision)
    check_units(release)
    if not installing:
        check_state_filesystem(release)
        workspace_ready()
    if not installing and ROOT.resolve() == release:
        for unit in UNITS:
            systemctl("is-active", f"orcheo-{unit}@default")
        service_json("doctor")
        record_installation(source, user)
        return {"release": revision, "changed": False}
    if installing:
        try:
            account = pwd.getpwnam("orcheo")
        except KeyError:
            run("create service account", [
                "useradd", "--system", "--user-group", "--create-home", "--home-dir",
                "/var/lib/orcheo", "--shell", "/usr/sbin/nologin", "orcheo",
            ])
            account = pwd.getpwnam("orcheo")
        state.mkdir(mode=0o700, exist_ok=True)
        os.chown(state, account.pw_uid, account.pw_gid)
        os.chmod(state, 0o700)
        write_config(values, account.pw_gid)
        check_state_filesystem(release)
        switch_release(release)
        progress("Initializing the workspace")
        service_json("init", "--actor", "operator")
        service_json("doctor")
        systemctl("enable", "--now", "orcheo-api@default")
        wait_for_api()
        service_json("workspace", "pause")
    else:
        backup_path = backup(release)
        progress("Pausing and stopping services")
        service_json("workspace", "pause")
        stop_background_services()
        systemctl("stop", "orcheo-api@default")
        switch_release(release)
        service_json("migrate")
        systemctl("start", "orcheo-api@default")
        wait_for_api()
    progress("Checking runtime compatibility")
    service_json("runtime", "check")
    service_json("doctor")
    service_json("workspace", "resume")
    systemctl("enable", "--now", "orcheo-worker@default", "orcheo-beat@default")
    for unit in UNITS:
        systemctl("is-active", f"orcheo-{unit}@default")
    record_installation(source, user)
    return {"release": revision, "changed": True, **(
        {"backup": backup_path} if not installing else {}
    )}


def standalone_main():
    parser = argparse.ArgumentParser(prog="orcheo-deploy")
    add_arguments(parser.add_subparsers(dest="operation", required=True))
    args = parser.parse_args()
    try:
        data, diagnostics, code = execute(args)
        result = envelope(data, diagnostics, ok=code == 0)
    except Diagnostic as exc:
        result, code = envelope(diagnostics=[exc.data], ok=False), exc.exit_code
    except (OSError, ValueError, KeyError):
        result, code = envelope(diagnostics=[{"code": "DEPLOY_FAILED", "step": "host-operation"}], ok=False), 1
    print(json.dumps(result))
    return code
