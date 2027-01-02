"""Read-only preflight for a manually installed or upgraded host.

`orcheo doctor` checks what the API and worker need before they start,
reading the same environment file the services load. It changes nothing: it
takes no history or worker lock, writes no execution state and runs no
migration, so it is safe beside running services. Each check passes, warns,
fails or is skipped. A failure carries the diagnostic code the services would
raise later, often far from its cause, with a hint for the fix.
"""

from __future__ import annotations

import hmac
import os
import re
import socket
import subprocess
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

from . import __version__, bundled
from .core import Diagnostic, parse_json
from .defaults import DEFAULT_API_PORT

BWRAP = "/usr/bin/bwrap"
# Kernel settings that decide whether an unprivileged user may create the
# namespaces bubblewrap needs. Reported only when bubblewrap fails.
USERNS_SYSCTLS = {
    "user.max_user_namespaces": "sys/user/max_user_namespaces",
    "kernel.unprivileged_userns_clone": "sys/kernel/unprivileged_userns_clone",
    "kernel.apparmor_restrict_unprivileged_userns": (
        "sys/kernel/apparmor_restrict_unprivileged_userns"
    ),
}
SCHEMA_VERSIONS = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14}
MIN_POSTGRESQL = 170000
# Repairs for the worker's own profile diagnostics, raised by launch().
PROFILE_HINTS = {
    "BUILD_ARTIFACTS_REQUIRED": "List the profile's server files in artifacts, "
    "as absolute paths.",
    "BUILD_ARTIFACT_UNAVAILABLE": "Install the profile's artifacts at the "
    "absolute paths it lists.",
    "INVALID_SERVER_PROFILE": "Set command to a list whose first item is an "
    "absolute path.",
    "INVALID_SANDBOX_MOUNT": "readOnlyPaths must be absolute and can't include "
    "/, /home, /root, /exports, /run or /var.",
    "EXPORT_VOLUME_REQUIRED": "Create exportDirectory and give the service "
    "account write access to it.",
}
LOAD_ENVIRONMENT = (
    "Load the workspace's environment file first, for example "
    "set -a; . /etc/orcheo/default.env; set +a."
)


class Report:
    def __init__(self):
        self.checks = []

    def add(self, check, status, code=None, hint=None, **detail):
        item = {"check": check, "status": status}
        if code:
            item["code"] = code
        if hint:
            item["hint"] = hint
        if detail:
            item["detail"] = detail
        self.checks.append(item)
        return status != "fail"

    def skip(self, check, reason):
        return self.add(check, "skip", reason=reason)

    def failed(self, check):
        return any(
            item["check"] == check and item["status"] == "fail" for item in self.checks
        )

    def result(self):
        counts = {status: 0 for status in ("pass", "warn", "fail", "skip")}
        diagnostics = []
        for item in self.checks:
            counts[item["status"]] += 1
            if item["status"] in ("warn", "fail"):
                diagnostics.append(
                    {
                        "code": item["code"],
                        "severity": "error" if item["status"] == "fail" else "warning",
                        "check": item["check"],
                        **({"hint": item["hint"]} if "hint" in item else {}),
                    }
                )
        return counts, diagnostics


def first_line(value):
    text = value.decode(errors="replace") if isinstance(value, bytes) else str(value)
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def check_user(report):
    if os.geteuid() == 0:
        return report.add(
            "user",
            "warn",
            "RUN_AS_SERVICE_ACCOUNT",
            "Run doctor as the service account, for example sudo -u orcheo. Root "
            "can create namespaces and write files the service account can't, "
            "so some checks pass here and fail for the services.",
            uid=0,
        )
    return report.add("user", "pass", uid=os.geteuid())


def browser_installed(env):
    """Whether the bundled server's Chromium is there, or None where this user
    can't tell."""
    try:
        return bundled.installed(env)
    except OSError:
        return None


def check_browser(report, env, run=subprocess.run):
    """Start the bundled browser server's Chromium in its sandbox. Every result
    is at most a warning: a workspace may call only other servers."""
    installed = browser_installed(env)
    if installed is None:
        return report.add(
            "browser",
            "warn",
            "BROWSER_START_FAILED",
            "This user can't read the directory that Chromium belongs in. Give "
            "it access to the installation, or to PLAYWRIGHT_BROWSERS_PATH.",
        )
    if not installed:
        return report.add(
            "browser",
            "warn",
            "BROWSER_NOT_INSTALLED",
            "Run orcheo browser install as the user who installed Orcheo. The "
            "browser tools fail until then.",
        )
    if os.uname().sysname != "Linux" or report.failed("sandbox"):
        return report.skip("browser", "needs the sandbox")
    problem = bundled.probe(environment=env, run=run)
    if problem is None:
        return report.add("browser", "pass")
    if problem == "BROWSER_SANDBOX_UNAVAILABLE":
        return report.add(
            "browser",
            "warn",
            "BROWSER_SANDBOX_UNAVAILABLE",
            "Chromium runs without its own sandbox, confined by bubblewrap "
            "alone. Its own needs user namespaces inside bubblewrap's, which "
            "Ubuntu's AppArmor rules can forbid.",
        )
    return report.add(
        "browser",
        "warn",
        "BROWSER_START_FAILED",
        "Chromium doesn't start in the sandbox. Install its system libraries "
        "as the operator guide describes.",
    )


def check_platform(report, root, local=True):
    system = os.uname().sysname
    if system != "Linux":
        report.add(
            "platform",
            "fail",
            "LINUX_SANDBOX_REQUIRED",
            "The worker runs tools under bubblewrap in a systemd cgroup, so the "
            "services need Linux. Authoring commands work anywhere.",
            system=system,
        )
        for check in ("systemd", "cgroup", "sandbox"):
            report.skip(check, "needs Linux")
        return False
    report.add("platform", "pass", system=system, release=os.uname().release)
    if (root / "run/systemd/system").is_dir():
        report.add("systemd", "pass")
    else:
        report.add(
            "systemd",
            "fail",
            "SYSTEMD_REQUIRED",
            "Run the services under systemd, which gives the worker one cgroup "
            "for its tool processes that it can confirm is empty.",
        )
    if (root / "sys/fs/cgroup/cgroup.controllers").is_file():
        report.add("cgroup", "pass", version=2)
    else:
        report.add(
            "cgroup",
            "fail",
            "CGROUP_V2_REQUIRED",
            "Boot with the unified cgroup v2 hierarchy, for example with "
            "systemd.unified_cgroup_hierarchy=1 on the kernel command line.",
        )
    # The sandbox confines local servers only.
    if local:
        check_sandbox(report, root)
    else:
        report.skip("sandbox", "no local server to run")
    return True


def check_sandbox(report, root, run=subprocess.run, bwrap=BWRAP):
    if not os.access(bwrap, os.X_OK):
        return report.add(
            "sandbox",
            "fail",
            "BUBBLEWRAP_REQUIRED",
            f"Install bubblewrap at {BWRAP}, for example apt install bubblewrap.",
        )
    true = next(
        (path for path in ("/usr/bin/true", "/bin/true") if os.access(path, os.X_OK)),
        "/usr/bin/true",
    )
    # The same namespaces the worker's sandbox creates, around a no-op.
    command = [
        bwrap,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/",
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--",
        true,
    ]
    try:
        result = run(
            command, capture_output=True, timeout=10, env={"PATH": "/usr/bin:/bin"}
        )
        error = None if result.returncode == 0 else first_line(result.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        error = first_line(exc) or type(exc).__name__
    if error is None:
        return report.add("sandbox", "pass", bubblewrap=bwrap)
    settings = {}
    for name, path in USERNS_SYSCTLS.items():
        try:
            settings[name] = (root / "proc" / path).read_text().strip()
        except OSError:
            pass
    return report.add(
        "sandbox",
        "fail",
        "USER_NAMESPACES_UNAVAILABLE",
        "bubblewrap couldn't create the sandbox's namespaces as this user. Allow "
        "unprivileged user namespaces: user.max_user_namespaces above 0, "
        "kernel.unprivileged_userns_clone=1 where it exists, and on Ubuntu "
        "23.10 and later an AppArmor profile that lets bwrap create them.",
        error=error,
        **({"sysctl": settings} if settings else {}),
    )


def check_configuration(report, env):
    missing = [
        name
        for name in ("ORCHEO_DSN", "ORCHEO_STATE_DIR", "ORCHEO_PAYLOAD_KEY")
        if not env.get(name)
    ]
    invalid = []
    ranges = {
        "ORCHEO_PORT": (str(DEFAULT_API_PORT), 1, 65535),
        "ORCHEO_RUN_TIMEOUT_SECONDS": ("600", 1, 3600),
        "ORCHEO_PAYLOAD_RETENTION_SECONDS": ("604800", 0, None),
    }
    for name, (default, low, high) in ranges.items():
        try:
            value = int(env.get(name, default))
            if value < low or (high is not None and value > high):
                raise ValueError
        except ValueError:
            invalid.append(name)
    workspace = env.get("ORCHEO_WORKSPACE", "default")
    if not workspace or any(
        c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
        for c in workspace
    ):
        invalid.append("ORCHEO_WORKSPACE")
    if missing or invalid:
        return report.add(
            "configuration",
            "fail",
            "SERVICE_CONFIGURATION_REQUIRED",
            " ".join(
                hint
                for hint, needed in (
                    (LOAD_ENVIRONMENT, missing),
                    (
                        "ORCHEO_PORT is 1 to 65535, ORCHEO_RUN_TIMEOUT_SECONDS 1 to "
                        "3600, ORCHEO_PAYLOAD_RETENTION_SECONDS 0 or more, and "
                        "ORCHEO_WORKSPACE letters, digits, _ and -.",
                        invalid,
                    ),
                )
                if needed
            ),
            **({"missing": missing} if missing else {}),
            **({"invalid": invalid} if invalid else {}),
        )
    return report.add("configuration", "pass", workspace=workspace)


def check_broker(report, env, connect=None):
    """Ping the configured Redis broker without exposing its address or errors."""
    from .broker import BrokerSettings

    try:
        settings = BrokerSettings.from_env(env)
    except ValueError:
        return report.add(
            "broker", "fail", "SERVICE_CONFIGURATION_REQUIRED",
            "Set ORCHEO_BROKER_URL to a Redis or TLS Redis URL.",
        )
    if connect is None:
        from redis import Redis

        def connect(url):
            return Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
    client = None
    try:
        client = connect(settings.url)
        if not client.ping():
            raise OSError
    except Exception:
        return report.add(
            "broker", "fail", "BROKER_UNAVAILABLE",
            "Check Redis availability, authentication and TLS for ORCHEO_BROKER_URL.",
        )
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    return report.add("broker", "pass")


def check_public_access(report, env):
    """Report the address agents and browsers use and the request limits in
    force, as the API reads them from the environment, and whether it can read
    its email sign-in settings."""
    from .auth import console_session_seconds, email_domains, mailer_from_env, public_origin
    from .web import Limits

    try:
        limits = Limits.from_env(env).report()
        email_domains(env.get("ORCHEO_EMAIL_DOMAINS"))
        console_session_seconds(env.get("ORCHEO_CONSOLE_SESSION_DAYS"))
        mailer_from_env(env)
    except Diagnostic as exc:
        return report.add(
            "public access",
            "fail",
            "SERVICE_CONFIGURATION_REQUIRED",
            f"{exc.data['setting']}: {exc.data['hint']}",
            invalid=[exc.data["setting"]],
        )
    port = env.get("ORCHEO_PORT", str(DEFAULT_API_PORT))
    raw = env.get("ORCHEO_PUBLIC_URL", f"http://localhost:{port}")
    try:
        origin = public_origin(raw)
    except ValueError as exc:
        return report.add(
            "public access", "fail", "SERVICE_CONFIGURATION_REQUIRED", str(exc)
        )
    trust = env.get("ORCHEO_TRUST_PROXY") == "1"
    detail = {"publicUrl": origin, "trustProxy": trust, "limits": limits}
    if origin.startswith("https://") and not trust:
        return report.add(
            "public access",
            "warn",
            "PROXY_NOT_TRUSTED",
            "ORCHEO_PUBLIC_URL is served through a proxy, but ORCHEO_TRUST_PROXY "
            "isn't 1, so rate limits count every client as the proxy's address. "
            "Set it once the API is reachable only through the proxy.",
            **detail,
        )
    return report.add("public access", "pass", **detail)


def check_payload_key(report, env):
    """Check the key's format. Whether it matches stored data is checked once
    the database is reachable."""
    from cryptography.fernet import Fernet

    try:
        Fernet(env["ORCHEO_PAYLOAD_KEY"])
    except (ValueError, TypeError):
        return report.add(
            "payload key",
            "fail",
            "INVALID_PAYLOAD_KEY",
            "ORCHEO_PAYLOAD_KEY must be the workspace's Fernet key: 32 bytes in "
            "URL-safe base64. Restore it from its backup; a new key can't read "
            "what the old one encrypted.",
        )
    return True


def data_directory_device(conn):
    """Compatibility with installed deployment helpers that require this symbol.

    Device separation is no longer required. The old helper interprets None as
    no separation requirement; do not query or infer the server's filesystem.
    Database connectivity and history are checked separately.
    """
    return None


def check_state_volume(report, path, data_directory=None, application_directory=None):
    """Check service access; accept the arguments used by older trusted helpers.

    The legacy device arguments are intentionally unused: state may share a disk
    with the application or a local PostgreSQL server.
    """
    directory = Path(path)
    if not directory.is_absolute() or not directory.is_dir():
        return report.add(
            "state volume", "fail", "STATE_VOLUME_UNAVAILABLE",
            "Set ORCHEO_STATE_DIR to an existing absolute directory writable by "
            "the service account.", path=str(path),
        )
    if not os.access(directory, os.W_OK | os.X_OK):
        return report.add(
            "state volume", "fail", "STATE_VOLUME_NOT_WRITABLE",
            "Give the service account write access to ORCHEO_STATE_DIR, including "
            "its lock files.", path=str(path),
        )
    if directory.stat().st_mode & 0o022:
        return report.add(
            "state volume", "fail", "STATE_VOLUME_PERMISSIONS",
            "Remove group and other write access to ORCHEO_STATE_DIR with chmod go-w "
            "on the directory. Keep it writable by the service account.",
            path=str(path),
        )
    return report.add("state volume", "pass", path=str(path))


def check_database(report, env, storage):
    """Connect as the services do and check the server, schema and history.

    Returns the open connection and workspace head when every database check
    passed, so later checks can read from it, else None.
    """
    import psycopg

    try:
        conn = storage.connect()
    except Diagnostic as exc:
        report.add(
            "database",
            "fail",
            exc.data["code"],
            exc.data.get("hint"),
            **{
                key: value
                for key, value in exc.data.items()
                if key not in ("code", "hint")
            },
        )
        return None
    except psycopg.Error as exc:
        report.add(
            "database",
            "fail",
            "DATABASE_UNAVAILABLE",
            "Check that PostgreSQL is running and that ORCHEO_DSN names its "
            "host, database and login.",
            error=first_line(exc),
        )
        return None
    try:
        version = conn.info.server_version
        settings = {
            row["name"]: row["setting"]
            for row in conn.execute(
                "SELECT name, setting FROM pg_settings "
                "WHERE name IN ('fsync', 'full_page_writes')"
            )
        }
        label = f"{version // 10000}.{version % 10000}"
        if version < MIN_POSTGRESQL:
            report.add(
                "database",
                "fail",
                "POSTGRESQL_VERSION_UNSUPPORTED",
                "Orcheo needs PostgreSQL 17 or later.",
                version=label,
            )
            conn.close()
            return None
        if any(settings.get(name) != "on" for name in ("fsync", "full_page_writes")):
            report.add(
                "database",
                "fail",
                "DURABLE_COMMITS_REQUIRED",
                "Turn fsync and full_page_writes on in postgresql.conf. Without "
                "them a crash can lose history that Orcheo reported committed.",
                settings=settings,
            )
            conn.close()
            return None
        report.add("database", "pass", version=label, encoding="UTF8")
        try:
            versions = {
                row["version"]
                for row in conn.execute("SELECT version FROM schema_migrations")
            }
        except psycopg.errors.UndefinedTable:
            conn.rollback()
            versions = set()
        if versions - SCHEMA_VERSIONS:
            report.add(
                "schema",
                "fail",
                "SCHEMA_NEWER_THAN_BUILD",
                "A newer Orcheo build migrated this database. Install that build "
                "again; older builds can't use its schema.",
                versions=sorted(versions),
            )
            conn.close()
            return None
        if versions != SCHEMA_VERSIONS:
            report.add(
                "schema",
                "fail",
                "SCHEMA_MIGRATION_REQUIRED",
                "Run orcheo migrate with this build before starting the API. "
                "orcheo init migrates a new database itself.",
                versions=sorted(versions),
            )
            conn.close()
            return None
        from .storage import exposed_tables, missing_invocation_paths

        if missing_invocation_paths(conn, storage.workspace):
            report.add(
                "schema", "fail", "SCHEMA_MIGRATION_REQUIRED",
                "Run orcheo migrate for this workspace to backfill invocation paths.",
            )
            conn.close()
            return None
        report.add("schema", "pass", version=max(versions))

        exposed = exposed_tables(conn)
        if exposed:
            report.add(
                "database permissions",
                "fail",
                "DATABASE_TABLES_EXPOSED",
                "Run orcheo migrate as the table owner. Remove any inherited "
                "web API privileges that remain, then run doctor again.",
                tables=exposed,
            )
        else:
            report.add("database permissions", "pass")
        row = conn.execute(
            "SELECT head FROM workspaces WHERE workspace_id=%s", (storage.workspace,)
        ).fetchone()
        if not row:
            known = [
                row["workspace_id"]
                for row in conn.execute(
                    "SELECT workspace_id FROM workspaces ORDER BY workspace_id LIMIT 20"
                )
            ]
            report.add(
                "workspace",
                "fail",
                "WORKSPACE_NOT_INITIALIZED",
                "Run orcheo init once for a new workspace, or set ORCHEO_WORKSPACE "
                "to an existing one.",
                workspace=storage.workspace,
                **({"existing": known} if known else {}),
            )
            conn.close()
            return None
        report.add("workspace", "pass", workspace=storage.workspace)
        return conn, row["head"]
    except psycopg.Error as exc:
        report.add(
            "database",
            "fail",
            "DATABASE_UNAVAILABLE",
            "The database answered the connection but not Orcheo's queries. "
            "Check the login's privileges on the Orcheo database.",
            error=first_line(exc),
        )
        conn.close()
        return None


def check_history(report, storage, head):
    """Compare the state volume's record with the database head without the
    repair or pause that the services' own verification would write."""
    if not storage.state_path.exists():
        return report.add(
            "history",
            "fail",
            "HISTORY_UNVERIFIED",
            "The state volume has no record of this workspace's history. If the "
            "volume was replaced or the database was restored, follow the "
            "restore checklist in the operator guide before starting the "
            "services.",
        )
    try:
        state = storage.state()
    except Diagnostic as exc:
        return report.add(
            "history",
            "fail",
            exc.data["code"],
            "The state file is there but can't be read. Fix its ownership, "
            "permissions or disk.",
        )
    verified = state["pending"] == head or (
        state["pending"] is None and state["committed"] == head
    )
    if not verified:
        return report.add(
            "history",
            "fail",
            "HISTORY_UNVERIFIED",
            "The database and the state volume disagree about the latest "
            "history. The services will stay paused. Follow the restore "
            "checklist in the operator guide.",
            paused=state["paused"],
        )
    return report.add("history", "pass", paused=state["paused"])


def check_stored_payloads(report, service, conn):
    """Prove the key is the one that signed locks and encrypted run inputs."""
    from cryptography.fernet import InvalidToken

    checked = []
    row = conn.execute(
        "SELECT record->'lock' AS lock FROM revisions WHERE workspace_id=%s "
        "ORDER BY created DESC LIMIT 1",
        (service.workspace,),
    ).fetchone()
    if row and isinstance(row["lock"], dict) and "serviceSignature" in row["lock"]:
        if not hmac.compare_digest(
            str(row["lock"]["serviceSignature"]), service.sign_lock(row["lock"])
        ):
            return mismatch(report)
        checked.append("revision")
    row = conn.execute(
        "SELECT record->>'inputs' AS inputs FROM runs WHERE workspace_id=%s "
        "AND record ? 'inputs' ORDER BY created DESC LIMIT 1",
        (service.workspace,),
    ).fetchone()
    if row and row["inputs"]:
        try:
            service.decrypt(row["inputs"])
        except (InvalidToken, ValueError):
            return mismatch(report)
        checked.append("run")
    return report.add("payload key", "pass", matched=checked)


def mismatch(report):
    return report.add(
        "payload key",
        "fail",
        "PAYLOAD_KEY_MISMATCH",
        "ORCHEO_PAYLOAD_KEY isn't the key this workspace's revisions and runs "
        "were written with. Restore the original key from its backup: with "
        "another key, publishing fails and queued runs can't read their inputs.",
    )


def load_profiles(report, env):
    """The server profiles by name. {} when no file is named, which only
    matters to local connections, and None when the file can't be read."""
    from .profile_store import configured_profile_path, read_profiles

    path = None
    try:
        path = configured_profile_path(env)
        if path is None:
            return {}
        profiles = read_profiles(path)
        if not isinstance(profiles, dict) or not all(
            isinstance(value, dict) for value in profiles.values()
        ):
            raise Diagnostic("INVALID_CONFIG")
    except (Diagnostic, KeyError, TypeError) as exc:
        hint = exc.data.get("hint") if isinstance(exc, Diagnostic) else None
        report.add(
            "profiles",
            "fail",
            "INVALID_CONFIG",
            hint or ("ORCHEO_PROFILES must name a TOML or JSON file with a [profiles] "
                     "table, as in deploy/profiles.example.toml."),
            path=path,
        )
        return None
    report.add("profiles", "pass", path=path, profiles=sorted(profiles))
    return profiles


def artifact_detail(profile, code):
    """Name the first artifact that isn't installed, for the operator."""
    if code != "BUILD_ARTIFACT_UNAVAILABLE":
        return {}
    for name in profile.get("artifacts", []):
        if not isinstance(name, str) or not Path(name).is_absolute():
            return {"path": name}
        if not Path(name).exists():
            return {"path": name}
    return {}


def profile_problem(profile, env, linux):
    """The first error, else the first warning, for one server profile."""
    from .mcp import build_digest, launch

    if profile.get("synthetic"):
        return "fail", {
            "code": "SYNTHETIC_PROFILE",
            "hint": "This profile is marked synthetic, for controlled tests only. "
            "The worker never launches it.",
        }
    try:
        build = build_digest(profile)
        if linux:
            # The worker's own launch rules, without starting anything.
            launch(profile, {"package": profile.get("package"), "build": build},
                   profile_inspection=True)
    except Diagnostic as exc:
        code = exc.data["code"]
        return "fail", {
            "code": code,
            "hint": PROFILE_HINTS.get(
                code, "Check the profile against deploy/profiles.example.toml."
            ),
            **artifact_detail(profile, code),
        }
    command = profile.get("command")
    if (
        not isinstance(command, list)
        or not command
        or not isinstance(command[0], str)
        or not Path(command[0]).is_absolute()
    ):
        return "fail", {
            "code": "INVALID_SERVER_PROFILE",
            "hint": "Set command to a list whose first item is an absolute path.",
        }
    if not os.access(command[0], os.X_OK):
        return "fail", {
            "code": "SERVER_COMMAND_UNAVAILABLE",
            "hint": "The profile's command isn't an executable file for this user.",
            "path": command[0],
        }
    for path in profile.get("readOnlyPaths", []):
        if not isinstance(path, str) or not Path(path).exists():
            return "fail", {
                "code": "SANDBOX_MOUNT_UNAVAILABLE",
                "hint": "Each of readOnlyPaths must exist on this host, since the "
                "sandbox mounts it.",
                "path": path,
            }
    if profile.get("package") == "filesystem":
        export = profile.get("exportDirectory")
        if not isinstance(export, str) or not os.access(export, os.W_OK | os.X_OK):
            return "fail", {
                "code": "EXPORT_VOLUME_REQUIRED",
                "hint": "Create exportDirectory and give the service account "
                "write access to it.",
                **({"path": export} if export else {}),
            }
        test = profile.get("testExportDirectory")
        if not isinstance(test, str) or not Path(test).is_dir():
            return "warn", {
                "code": "EXPORT_VOLUME_REQUIRED",
                "hint": "Create testExportDirectory, separate from "
                "exportDirectory. orcheo runtime check writes there.",
            }
        test, live = Path(test).resolve(), Path(export).resolve()
        if test == live or live in test.parents or test in live.parents:
            return "warn", {
                "code": "DISPOSABLE_VOLUME_REQUIRED",
                "hint": "testExportDirectory must not contain or sit inside "
                "exportDirectory.",
            }
    return "pass", {"build": build}


def check_profiles(report, env, profiles, linux):
    for name in sorted(profiles):
        status, detail = profile_problem(profiles[name], env, linux)
        if status == "pass":
            report.add(f"profile {name}", "pass", **detail)
        else:
            report.add(
                f"profile {name}",
                status,
                detail.pop("code"),
                detail.pop("hint"),
                **detail,
            )


def remote_rows(conn, workspace, columns):
    """Stored remote sign-ins, or none before the schema that holds them."""
    if not conn.execute(
        "SELECT to_regclass('remote_credentials') AS name"
    ).fetchone()["name"]:
        return []
    return conn.execute(
        f"SELECT {columns} FROM remote_credentials WHERE workspace_id=%s",
        (workspace,),
    ).fetchall()


def remote_statuses(conn, workspace):
    return {
        row["connection_id"]: row["status"]
        for row in remote_rows(conn, workspace, "connection_id, status")
    }


def check_credential_key(report, env, conn, workspace):
    """ORCHEO_CREDENTIAL_KEY decrypts stored sign-ins and workspace secrets, and is
    kept apart from the payload key."""
    from cryptography.fernet import Fernet, InvalidToken

    rows = remote_rows(conn, workspace, "connection_id, sealed")
    exists = conn.execute("SELECT to_regclass('workspace_secrets') AS name").fetchone()["name"]
    secret_rows = conn.execute(
        "SELECT id,sealed FROM workspace_secrets WHERE workspace_id=%s AND NOT revoked",
        (workspace,)).fetchall() if exists else []
    key = env.get("ORCHEO_CREDENTIAL_KEY")
    if not key:
        if rows or secret_rows:
            return report.add(
                "credential key",
                "fail",
                "CREDENTIAL_KEY_REQUIRED",
                "Set ORCHEO_CREDENTIAL_KEY to the key that encrypted this "
                "workspace's sign-ins and secrets. Restore the original key. "
                "If it is lost, configure a new key and restart services. Revoke provider access and disconnect affected "
                "connections, or remove and recreate workspace secrets and rebind them.",
                signIns=len(rows),
                workspaceSecrets=len(secret_rows),
            )
        return report.skip("credential key", "not set: sign-ins and workspace secrets unavailable")
    try:
        cipher = Fernet(key)
    except (ValueError, TypeError):
        return report.add(
            "credential key",
            "fail",
            "INVALID_CREDENTIAL_KEY",
            "ORCHEO_CREDENTIAL_KEY must be a Fernet key: 32 bytes in URL-safe "
            "base64, generated like the payload key.",
        )
    if key == env.get("ORCHEO_PAYLOAD_KEY"):
        return report.add(
            "credential key",
            "fail",
            "CREDENTIAL_KEY_REUSED",
            "Use a credential key of its own, kept apart from the payload key.",
        )
    def unreadable_ids(records, id_field):
        result = []
        for row in records:
            try:
                cipher.decrypt(row["sealed"].encode())
            except InvalidToken:
                result.append(row[id_field])
        return sorted(result)

    connections = unreadable_ids(rows, "connection_id")
    secrets = unreadable_ids(secret_rows, "id")
    if connections or secrets:
        return report.add(
            "credential key",
            "fail",
            "CREDENTIAL_KEY_MISMATCH",
            "ORCHEO_CREDENTIAL_KEY cannot decrypt these sign-ins or workspace secrets. "
            "Restore it from backup. If it is lost, configure a new key and restart services. Revoke provider access and "
            "disconnect affected connections before signing in again. Revoke and "
            "recreate affected workspace secrets, then rebind their connections.",
            connections=connections,
            workspaceSecrets=secrets,
        )
    return report.add("credential key", "pass", signIns=len(rows), workspaceSecrets=len(secret_rows))


def check_connections(report, env, profiles, conn, workspace):
    """Each enabled connection's approved build is the installed one and its
    credential is set: otherwise a run is accepted and then fails."""
    from .catalog import Catalog
    from .mcp import build_digest, get_profile

    packaged = Catalog().manifests
    for row in conn.execute(
        "SELECT package, version, manifest FROM packages WHERE package=ANY(%s) ORDER BY package,version",
        (list(bundled.SERVERS),),
    ).fetchall():
        current = packaged.get((row["package"], row["version"]))
        if bundled.reserved(row["package"], row["version"]) and row["manifest"] != current:
            report.add(
                f"package {row['package']} {row['version']}",
                "warn",
                "PACKAGE_NAME_IN_USE",
                "The built-in server uses its shipped contract. Existing local "
                "connections retain this registered contract. If migrating them "
                "to the built-in server, review and publish workflows again.",
            )
    rows = conn.execute(
        "SELECT a.alias, c.record FROM connections c LEFT JOIN aliases a "
        "ON a.workspace_id=c.workspace_id AND a.connection_id=c.id "
        "WHERE c.workspace_id=%s ORDER BY a.alias, c.id",
        (workspace,),
    ).fetchall()
    statuses = remote_statuses(conn, workspace)
    unset = env.get("ORCHEO_PROFILES") is None
    local = []
    for row in rows:
        record = row["record"]
        if record.get("removed"):
            if record["id"] in statuses:
                report.add(
                    f"connection {record['id']}",
                    "warn",
                    "CONNECTION_REMOVED",
                    "Its removal stopped before its sign-in was revoked and "
                    "deleted. Finish it: POST /connections/<id>/remove with an "
                    "administrator's token.",
                )
            continue
        name = f"connection {row['alias'] or record.get('alias') or record['id']}"
        if not record.get("enabled"):
            report.skip(name, "disabled")
            continue
        if record.get("kind") == "remote":
            # Doctor never contacts the server: it checks the stored sign-in.
            if record["auth"] == "none" or statuses.get(record["id"]) == "active":
                report.add(name, "pass", remote=record["package"], auth=record["auth"])
            else:
                report.add(
                    name,
                    "fail",
                    "SIGN_IN_REQUIRED",
                    "Sign in to this connection, or enter its access token, on "
                    "the console's Connections page.",
                    remote=record["package"],
                )
            continue
        if bundled.is_builtin(record):
            secret_id = record.get("secretId")
            if record["package"] == "inference" and secret_id is None:
                report.add(name, "fail", "WORKSPACE_SECRET_UNBOUND",
                           "Bind a workspace secret on the Connections page before execution.")
                continue
            if record["package"] == "inference" and secret_id is not None:
                found = conn.execute(
                    "SELECT 1 FROM workspace_secrets WHERE workspace_id=%s AND id=%s "
                    "AND NOT revoked AND sealed IS NOT NULL", (workspace, secret_id)
                ).fetchone()
                if not found:
                    report.add(name, "fail", "WORKSPACE_SECRET_UNAVAILABLE",
                               "Bind an active workspace secret to the inference connection.")
                    continue
            report.add(name, "pass", builtin=record["package"])
            continue
        if record.get("package") == "github":
            report.add(
                name,
                "fail",
                "SERVER_PROFILE_UNAVAILABLE",
                "Local GitHub support was retired. Migrate the workflow to a "
                "hosted GitHub connection as described in the operator guide.",
            )
            continue
        if unset or profiles is None:
            # Reported once, by the profiles check.
            local.append(row["alias"] or record.get("alias") or record["id"])
            report.skip(name, "no profile file" if unset else "profile file unreadable")
            continue
        profile_name = record.get("profile")
        profile = get_profile(profiles, profile_name)
        if profile is None:
            report.add(
                name,
                "fail",
                "SERVER_PROFILE_MISSING",
                "Add the connection's profile to ORCHEO_PROFILES.",
                **({"profile": profile_name} if isinstance(profile_name, str) else {}),
            )
            continue
        try:
            installed = build_digest(profile)
        except Diagnostic as exc:
            code = exc.data["code"]
            report.add(
                name,
                "fail",
                code,
                PROFILE_HINTS.get(code),
                profile=record["profile"],
                **artifact_detail(profile, code),
            )
            continue
        if installed != record["build"]:
            report.add(
                name,
                "fail",
                "SERVER_BUILD_MISMATCH",
                "The installed server artifacts differ from the approved build. "
                "Reinstall the approved build, or with execution paused approve "
                f"this one: orcheo servers approve {record['profile']} --build "
                f"{installed}.",
                approved=record["build"],
                installed=installed,
            )
            continue
        if record.get("credentialRef"):
            report.add(name, "fail", "WORKSPACE_SECRET_MIGRATION_REQUIRED",
                       "Create a workspace secret and replace credentialRef with secretId.")
            continue
        if "credentialRequirements" in profile:
            bindings = record.get("secretBindings", {})
            unbound = []
            unavailable = []
            for requirement in profile["credentialRequirements"]:
                secret_id = bindings.get(requirement["env"])
                if secret_id is None:
                    if requirement["required"]:
                        unbound.append(requirement["env"])
                    continue
                found = isinstance(secret_id, str) and conn.execute(
                    "SELECT 1 FROM workspace_secrets WHERE workspace_id=%s AND id=%s "
                    "AND NOT revoked AND sealed IS NOT NULL", (workspace, secret_id)
                ).fetchone()
                if not found:
                    unavailable.append(requirement["env"])
            if unavailable:
                report.add(name, "fail", "WORKSPACE_SECRET_UNAVAILABLE",
                           "Replace unavailable workspace secrets on the Connections page.",
                           unavailable=unavailable, unbound=unbound)
            elif unbound:
                report.add(name, "fail", "WORKSPACE_SECRET_UNBOUND",
                           "Bind the required workspace secrets on the Connections page "
                           "before executing this connection.", unbound=unbound)
            else:
                report.add(name, "pass", build=installed)
            continue
        secret_id = record.get("secretId")
        if secret_id is not None:
            if not isinstance(secret_id, str) or not re.fullmatch(r"secret_[0-9a-f]{32}", secret_id):
                report.add(name, "fail", "WORKSPACE_SECRET_UNAVAILABLE",
                           "Check the workspace secret binding.")
                continue
            found = conn.execute(
                "SELECT 1 FROM workspace_secrets WHERE workspace_id=%s AND id=%s AND NOT revoked AND sealed IS NOT NULL",
                (workspace, secret_id)).fetchone()
            if not found or not profile.get("credentialEnv"):
                report.add(name, "fail", "WORKSPACE_SECRET_UNAVAILABLE",
                           "Check the workspace secret and the profile credentialEnv.")
                continue
        elif profile.get("credentialEnv"):
            report.add(name, "fail", "WORKSPACE_SECRET_UNBOUND",
                       "Bind a workspace secret on the Connections page before executing "
                       "this connection.")
            continue
        report.add(name, "pass", build=installed)
    if unset and local:
        report.add(
            "profiles",
            "fail",
            "SERVER_PROFILES_REQUIRED",
            "Set ORCHEO_PROFILES to the reviewed server profile file. The worker "
            "launches local tools only from its profiles.",
            connections=local,
        )
    elif unset:
        report.skip("profiles", "not set: no local connections")


def check_recipes(report, service, conn):
    rows = conn.execute(
        "SELECT id, head FROM recipes WHERE workspace_id=%s AND head IS NOT NULL "
        "AND deleted_at IS NULL "
        "ORDER BY id",
        (service.workspace,),
    ).fetchall()
    blocked = []
    for row in rows:
        try:
            service.executable(conn, service.revision(conn, row["id"], row["head"]))
        except Diagnostic as exc:
            blocked.append({"recipe": row["id"], "revision": row["head"], **exc.data})
    if blocked:
        return report.add(
            "recipes",
            "warn",
            "RECIPES_BLOCKED",
            "These head revisions can't run yet. After installing a new Orcheo "
            "build or server build, *_EVIDENCE_REQUIRED clears once you pause "
            "execution, stop the worker and run orcheo runtime check. A "
            "PIN_CONFLICT needs a revision republished with refreshed pins, and "
            "so does CONNECTION_REMOVED.",
            blocked=blocked,
            ready=len(rows) - len(blocked),
        )
    return report.add("recipes", "pass", ready=len(rows))


def check_port(report, env, timeout=2):
    try:
        port = int(env.get("ORCHEO_PORT", DEFAULT_API_PORT))
        if not 0 < port < 65536:
            raise ValueError
    except ValueError:
        return report.skip("port", "ORCHEO_PORT is invalid")
    try:
        socket.create_connection(("127.0.0.1", port), timeout=timeout).close()
    except ConnectionRefusedError:
        return report.add("port", "pass", port=port, listening=False)
    except OSError as exc:
        return report.add(
            "port",
            "warn",
            "PORT_UNREACHABLE",
            "Nothing answered on the API's loopback port in time. Check local "
            "firewall rules.",
            port=port,
            error=first_line(exc) or type(exc).__name__,
        )
    # Something listens. An Orcheo API answers an anonymous request with its
    # versioned envelope; no credential is sent to whatever holds the port.
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(
            f"http://127.0.0.1:{port}/workspace", timeout=timeout
        ) as reply:
            body = reply.read()
    except HTTPError as exc:
        body = exc.read()
    except (URLError, OSError):
        body = b""
    try:
        value = parse_json(body)
        orcheo = isinstance(value, dict) and value.get("version") == 1 and "ok" in value
    except ValueError:
        orcheo = False
    if orcheo:
        return report.add("port", "pass", port=port, listening=True, service="orcheo")
    return report.add(
        "port",
        "fail",
        "PORT_IN_USE",
        f"Another program listens on 127.0.0.1:{port}. Stop it, or give this "
        "workspace its own ORCHEO_PORT.",
        port=port,
    )


def diagnose(env=None, *, root=Path("/")):
    """Run every check and return the result data and diagnostics."""
    from .service import Service
    from .storage import Storage

    env = os.environ if env is None else env
    report = Report()
    check_user(report)
    profiles = load_profiles(report, env)
    # Connection checks must use the same registry selection as profile checks.
    selected = next((item.get("detail", {}).get("path") for item in report.checks
                     if item["check"] == "profiles"), None)
    if selected is not None and "ORCHEO_PROFILES" not in env:
        env = {**env, "ORCHEO_PROFILES": selected}
    # A profile file that can't be read may configure local servers, and the
    # bundled browser needs the sandbox too.
    linux = check_platform(
        report, root, local=profiles != {} or browser_installed(env) is not False
    )
    check_browser(report, env)
    configured = check_configuration(report, env)
    key_valid = configured and check_payload_key(report, env)
    if configured:
        check_broker(report, env)
    else:
        report.skip("broker", "configuration incomplete")
    check_public_access(report, env)
    if profiles:
        check_profiles(report, env, profiles, linux)
    check_port(report, env)
    workspace = env.get("ORCHEO_WORKSPACE", "default")
    runtime = None
    if not configured:
        for check in ("database", "state volume"):
            report.skip(check, "configuration incomplete")
    else:
        storage = Storage(env["ORCHEO_DSN"], workspace, env["ORCHEO_STATE_DIR"])
        opened = check_database(report, env, storage)
        conn = opened[0] if opened else None
        try:
            volume_ok = check_state_volume(report, env["ORCHEO_STATE_DIR"])
            if conn is not None:
                if volume_ok:
                    verified = check_history(report, storage, opened[1])
                else:
                    verified = report.skip("history", "state volume unusable") and False
                service = None
                if key_valid:
                    service = Service(
                        storage,
                        env["ORCHEO_PAYLOAD_KEY"],
                        profiles or {},
                        run_timeout=int(env.get("ORCHEO_RUN_TIMEOUT_SECONDS", "600")),
                    )
                    runtime = service.runtime
                    check_stored_payloads(report, service, conn)
                check_connections(report, env, profiles, conn, workspace)
                check_credential_key(report, env, conn, workspace)
                if service is not None and verified:
                    check_recipes(report, service, conn)
                else:
                    report.skip("recipes", "history or payload key unusable")
        finally:
            if conn is not None:
                conn.rollback()
                conn.close()
    if key_valid and not any(item["check"] == "payload key" for item in report.checks):
        report.add("payload key", "pass", matched=[])
    if env.get("ORCHEO_PROFILES") is None and not any(
        item["check"] == "profiles" for item in report.checks
    ):
        report.skip("profiles", "not set: connections unavailable")
    counts, diagnostics = report.result()
    data = {
        "orcheo": __version__,
        "workspace": workspace,
        **({"runtime": runtime} if runtime else {}),
        "summary": counts,
        "checks": report.checks,
    }
    return data, diagnostics, 1 if counts["fail"] else 0
