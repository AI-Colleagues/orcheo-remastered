"""Install and upgrade a single Ubuntu Orcheo workspace using systemd."""

from __future__ import annotations

import argparse
import base64
import contextlib
import getpass
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import subprocess
import stat
import tempfile
import sys
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from .core import Diagnostic, envelope, parse_json
from .defaults import DEFAULT_API_PORT
from .public_url import prompt_public_url, public_origin
from .profile_store import SYSTEM_PROFILE_PATH, read_profiles, registry_toml
from .smtp_setup import prompt_admin_email, prompt_smtp


RELEASES = Path("/opt")
ROOT = Path("/opt/orcheo")
CONFIG = Path("/etc/orcheo/default.env")
PROFILES = SYSTEM_PROFILE_PATH
SETTINGS = Path("/etc/orcheo/deploy.json")
ENTRY = Path("/usr/local/bin/orcheo-deploy")
CLI_ENTRY = Path("/usr/local/bin/orcheo")
CLI_TARGET = ROOT / ".venv/bin/orcheo"
HELPER = Path("/usr/local/lib/orcheo-deploy")
UNIT_DIR = Path("/etc/systemd/system")
INSTALL_JOURNAL = Path("/etc/orcheo/install-in-progress.json")
UPGRADE_JOURNAL = Path("/etc/orcheo/upgrade-in-progress.json")
UNINSTALL_JOURNAL = Path("/var/lib/orcheo-deploy-uninstall.json")
MANAGED_SERVERS = Path("/opt/orcheo-servers")
SERVICE_HOME = Path("/var/lib/orcheo")
BACKUPS = Path("/var/backups/orcheo")
UV = Path("/opt/orcheo-tools/uv/bin/uv")
SUPABASE_CA = Path("/opt/orcheo-tools/supabase-root-2021.crt")
# Public CA from https://supabase-downloads.s3-ap-southeast-1.amazonaws.com/prod/ssl/prod-ca-2021.crt
# SHA-256: 807025AD50D4ED219D2C9C7D299C004F824EB00CF7F65AFEF607D07B72E6CAFA
SUPABASE_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIDxDCCAqygAwIBAgIUbLxMod62P2ktCiAkxnKJwtE9VPYwDQYJKoZIhvcNAQEL
BQAwazELMAkGA1UEBhMCVVMxEDAOBgNVBAgMB0RlbHdhcmUxEzARBgNVBAcMCk5l
dyBDYXN0bGUxFTATBgNVBAoMDFN1cGFiYXNlIEluYzEeMBwGA1UEAwwVU3VwYWJh
c2UgUm9vdCAyMDIxIENBMB4XDTIxMDQyODEwNTY1M1oXDTMxMDQyNjEwNTY1M1ow
azELMAkGA1UEBhMCVVMxEDAOBgNVBAgMB0RlbHdhcmUxEzARBgNVBAcMCk5ldyBD
YXN0bGUxFTATBgNVBAoMDFN1cGFiYXNlIEluYzEeMBwGA1UEAwwVU3VwYWJhc2Ug
Um9vdCAyMDIxIENBMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAqQXW
QyHOB+qR2GJobCq/CBmQ40G0oDmCC3mzVnn8sv4XNeWtE5XcEL0uVih7Jo4Dkx1Q
DmGHBH1zDfgs2qXiLb6xpw/CKQPypZW1JssOTMIfQppNQ87K75Ya0p25Y3ePS2t2
GtvHxNjUV6kjOZjEn2yWEcBdpOVCUYBVFBNMB4YBHkNRDa/+S4uywAoaTWnCJLUi
cvTlHmMw6xSQQn1UfRQHk50DMCEJ7Cy1RxrZJrkXXRP3LqQL2ijJ6F4yMfh+Gyb4
O4XajoVj/+R4GwywKYrrS8PrSNtwxr5StlQO8zIQUSMiq26wM8mgELFlS/32Uclt
NaQ1xBRizkzpZct9DwIDAQABo2AwXjALBgNVHQ8EBAMCAQYwHQYDVR0OBBYEFKjX
uXY32CztkhImng4yJNUtaUYsMB8GA1UdIwQYMBaAFKjXuXY32CztkhImng4yJNUt
aUYsMA8GA1UdEwEB/wQFMAMBAf8wDQYJKoZIhvcNAQELBQADggEBAB8spzNn+4VU
tVxbdMaX+39Z50sc7uATmus16jmmHjhIHz+l/9GlJ5KqAMOx26mPZgfzG7oneL2b
VW+WgYUkTT3XEPFWnTp2RJwQao8/tYPXWEJDc0WVQHrpmnWOFKU/d3MqBgBm5y+6
jB81TU/RG2rVerPDWP+1MMcNNy0491CTL5XQZ7JfDJJ9CCmXSdtTl4uUQnSuv/Qx
Cea13BX2ZgJc7Au30vihLhub52De4P/4gonKsNHYdbWjg7OWKwNv/zitGDVDB9Y2
CMTyZKG3XEu5Ghl1LEnI3QmEKsqaCLv12BnVjbkSeZsMnevJPs1Ye6TjjJwdik5P
o/bKiIz+Fq8=
-----END CERTIFICATE-----
"""
PG_BIN = Path("/usr/lib/postgresql/17/bin")
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
DEFAULT_STATE = "/var/lib/orcheo-state/workspace"
UNITS = ("api", "worker", "beat")
# Reviewed unit policy. Updating a unit requires updating the trusted helper.
UNIT_HASHES = {
    "api": "c1c960f0374990ca72318f175229e09aa3de7e8f16485d1f5326c7635cbdedf2",
    "worker": "68c606f399d62a836bc12eb24b45bbdc293d71f79e5a85a249ecf3418b5d567d",
    "beat": "3f9f7d8b82de11b76f5ac122cddda3f99c9191aced9475b8661a0d179b3cc117",
}
# Ubuntu 24.04 Chromium and tools packages from Playwright 1.66.1.
# Install these with apt; never run code from a staged release as root.
CHROMIUM_PACKAGES = (
    "xvfb", "fonts-noto-color-emoji", "fonts-unifont", "libfontconfig1",
    "libfreetype6", "xfonts-cyrillic", "xfonts-scalable", "fonts-liberation",
    "fonts-ipafont-gothic", "fonts-wqy-zenhei", "fonts-tlwg-loma-otf",
    "fonts-freefont-ttf", "libasound2t64", "libatk-bridge2.0-0t64",
    "libatk1.0-0t64", "libatspi2.0-0t64", "libcairo2", "libcups2t64",
    "libdbus-1-3", "libdrm2", "libgbm1", "libglib2.0-0t64", "libnspr4",
    "libnss3", "libpango-1.0-0", "libx11-6", "libxcb1", "libxcomposite1",
    "libxdamage1", "libxext6", "libxfixes3", "libxkbcommon0", "libxrandr2",
)


def add_arguments(commands):
    install = commands.add_parser("install", help="Install a new Ubuntu workspace")
    install.add_argument("--source", help="Git checkout (defaults to the current checkout)")
    install.add_argument(
        "--state-dir", default=DEFAULT_STATE,
        help=f"State directory (default {DEFAULT_STATE})",
    )
    install.add_argument("--public-url", help="Browser-facing origin (prompted if omitted)")
    upgrade = commands.add_parser("upgrade", help="Deploy the latest main revision")
    upgrade.add_argument("--source", help="Git checkout, needed when adopting an installation")
    upgrade.add_argument("--resume", action="store_true", help="Continue the recorded upgrade after operator recovery")
    for parser in (install, upgrade):
        parser.add_argument("--deploy-user", help="Unprivileged user with Git access")
    commands.add_parser("status", help="Show the installed release and service states")
    commands.add_parser("doctor", help="Run the host checks with the workspace configuration")
    uninstall = commands.add_parser("uninstall", help="Preview or remove the managed installation")
    uninstall.add_argument("--confirm", metavar="DIGEST", help="Confirm the inventory digest returned by preview")
    uninstall.add_argument("--state-dir", help="Verified active state directory to remove")
    uninstall.add_argument("--delete-backups", action="store_true", help="Also remove managed database backup files")
    uninstall.add_argument("--remove-account", action="store_true", help="Also remove the installer-created service account")
    uninstall.add_argument("--delete-server-release", action="append", default=[], metavar="PATH",
                           help="Remove a proven owned release; attests no external database or registry uses it (repeatable)")


def failed(step, **details):
    raise Diagnostic("DEPLOY_FAILED", exit_code=1, step=step, **details)


def run(step, args, *, input=None, stdin=None, stdout=subprocess.PIPE, message=None):
    try:
        if message:
            progress(message)
            with subprocess.Popen(
                [str(arg) for arg in args], stdin=subprocess.PIPE if input is not None else stdin,
                stdout=stdout, stderr=subprocess.DEVNULL,
            ) as process:
                while True:
                    try:
                        output, _ = process.communicate(input=input, timeout=30)
                        break
                    except subprocess.TimeoutExpired:
                        input = None
                        progress(message + " (still running)")
                if process.returncode:
                    failed(step)
                return output
        result = subprocess.run([str(arg) for arg in args], input=input, stdin=stdin,
                               stdout=stdout, stderr=subprocess.DEVNULL, check=False)
    except OSError:
        failed(step)
    if result.returncode:
        failed(step)
    return result.stdout


def progress(message):
    print(message, file=sys.stderr, flush=True)


def as_user(user, *args):
    return ["runuser", "-u", user, "--", *args]


def checkout_launcher():
    """Recognize an explicit invocation of the deployment checkout's script."""
    module = Path(__file__).resolve()
    launcher = module.parents[2] / "deploy/orcheo-deploy.py"
    return (module.name == "deploy.py" and module.parent.name == "orcheo"
            and module.parents[1].name == "src" and launcher.is_file()
            and Path(sys.argv[0]).resolve() == launcher)


def require_root():
    if sys.platform != "linux" or os.geteuid() != 0:
        failed("run-with-sudo-on-ubuntu")
    module = Path(__file__).resolve()
    installed = module == HELPER / "orcheo/deploy.py"
    if not installed and not checkout_launcher():
        failed("trusted-deployment-helper-required")
    if not sys.flags.isolated:
        failed("isolated-system-python-required")
    if installed:
        launcher = HELPER / "run"
        files = [module.parent / name for name in (
            "deploy.py", "core.py", "defaults.py", "public_url.py", "smtp_setup.py", "profile_store.py", "__init__.py",
        )]
        for path in (*files, launcher, *launcher.parents, *module.parents):
            if path.is_symlink():
                failed("unsafe-deployment-helper")
            info = path.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                failed("unsafe-deployment-helper")
    # Root commands must not resolve executables or systemd settings from a
    # deployment user's environment. Preserve the SSH agent for Git as that user.
    retained = {key: os.environ[key] for key in ("SUDO_USER", "SSH_AUTH_SOCK") if key in os.environ}
    os.environ.clear()
    os.environ.update({
        "PATH": SYSTEM_PATH, "HOME": "/root", "LANG": "C.UTF-8", **retained,
    })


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
    return run("systemctl " + action, [SYSTEMCTL, action, *units])


def status():
    services = {}
    for unit in UNITS:
        try:
            result = subprocess.run(
                [SYSTEMCTL, "--no-pager", "is-active", f"orcheo-{unit}@default"],
                env={"PATH": SYSTEM_PATH, "LANG": "C.UTF-8"},
                capture_output=True, text=True, check=False,
            ) if sys.platform == "linux" else None
        except OSError:
            result = None
        services[unit] = result.stdout.strip() if result else "unavailable"
    return {
        "release": str(ROOT.resolve()) if ROOT.exists() else None,
        "services": services,
        "configured": CONFIG.exists(),
    }


def prerequisites(installing):
    progress("Installing Ubuntu prerequisites")
    env = ["env", "DEBIAN_FRONTEND=noninteractive"]
    run("apt update", [*env, "apt-get", "update"], message="Updating Ubuntu package lists")
    packages = ["git", "ca-certificates", "curl", "python3.12", "python3.12-venv",
                "bubblewrap", "libatomic1", "postgresql-common"]
    if installing:
        packages.append("redis-server")
    run("install prerequisites", [*env, "apt-get", "install", "-y", *packages],
        message="Installing Ubuntu packages")
    postgres_client(17)
    if not uv_binary():
        UV.parent.parent.parent.mkdir(parents=True, exist_ok=True)
        run("create uv environment", ["/usr/bin/python3.12", "-m", "venv", UV.parents[1]],
            message="Creating the uv environment")
        run("install uv", [UV.parents[1] / "bin/python", "-m", "pip", "install", "uv"],
            message="Installing uv")
    if installing:
        systemctl("enable", "--now", "redis-server")


def service_account(marker=None):
    import pwd

    try:
        return pwd.getpwnam("orcheo")
    except KeyError:
        run("create service account", [
            "useradd", "--system", "--user-group", "--create-home", "--home-dir",
            "/var/lib/orcheo", "--shell", "/usr/sbin/nologin", *(["--comment", marker] if marker else []), "orcheo",
        ])
        return pwd.getpwnam("orcheo")


def install_service_account(journal):
    """Recognize only the account created with the durable installation intent."""
    import pwd

    intent = journal.get("accountIntent")
    if intent:
        account = service_account(intent)
    else:
        # A previously existing account may be used, but must never be recreated
        # without an ownership intent if it disappeared during recovery.
        try:
            account = pwd.getpwnam("orcheo")
        except KeyError:
            failed("custom-service-account")
    if intent:
        if account.pw_gecos != intent:
            failed("custom-service-account")
        identity = {"uid": account.pw_uid, "marker": intent}
        if journal.get("accountIdentity") not in (None, identity):
            failed("custom-service-account")
        journal["accountOwned"] = True
        journal["accountIdentity"] = identity
    return account


def verify_owned_account(account, identity):
    """A name, home and shell alone cannot establish installation ownership."""
    if (not isinstance(identity, dict) or type(identity.get("uid")) is not int
            or identity["uid"] <= 0 or not isinstance(identity.get("marker"), str)
            or not re.fullmatch(r"orcheo-install-[0-9a-f]{32}", identity["marker"])):
        failed("service-account-not-owned")
    if (account.pw_uid != identity["uid"] or account.pw_gecos != identity["marker"]
            or account.pw_dir != str(SERVICE_HOME) or account.pw_shell != "/usr/sbin/nologin"):
        failed("custom-service-account")


def owned_registry_id(settings):
    """Recognize the registry created by this installation even after registration edits."""
    identity = settings.get("installationId")
    if not isinstance(identity, str) or not re.fullmatch(r"orcheo-install-[0-9a-f]{32}", identity):
        return None
    try:
        for path in (SETTINGS, PROFILES):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return None
        with PROFILES.open() as file:
            return identity if file.readline() == "# " + identity + "\n" else None
    except OSError:
        return None


def mark_managed_server(release, name, registry):
    """Record provenance only for a release staged for this install's own registry."""
    if Path(registry) != PROFILES or not SETTINGS.exists():
        return
    info = SETTINGS.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        return
    identity = owned_registry_id(read_settings())
    if not identity:
        return
    if (release.parent != MANAGED_SERVERS / ".releases" / name
            or not re.fullmatch(r"[a-z][a-z0-9_-]*", name)
            or not re.fullmatch(r"[0-9a-f]{32}", release.name)):
        failed("unsafe-managed-server-release")
    marker = release / ".orcheo-deploy-owner.json"
    try:
        with marker.open("x") as file:
            json.dump({"installationId": identity, "name": name}, file)
        marker.chmod(0o644)
    except OSError:
        failed("unsafe-managed-server-release")


def server_release_inventory(selected, settings):
    """Verify provenance and ensure the owned registry has no other references."""
    identity = owned_registry_id(settings)
    if not identity:
        failed("server-release-ownership-unproven")
    releases = {}
    for raw in selected:
        path = Path(raw)
        name = path.parent.name
        if (str(path) != str(raw) or path.parent.parent != MANAGED_SERVERS / ".releases"
                or not re.fullmatch(r"[a-z][a-z0-9_-]*", name)
                or not re.fullmatch(r"[0-9a-f]{32}", path.name) or path in releases):
            failed("unsafe-managed-server-release")
        if not protected_server_release(path):
            failed("unsafe-managed-server-release")
        marker = path / ".orcheo-deploy-owner.json"
        try:
            info = marker.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                failed("server-release-ownership-unproven")
            owner = json.loads(marker.read_text())
        except (OSError, ValueError):
            failed("server-release-ownership-unproven")
        if owner != {"installationId": identity, "name": name}:
            failed("server-release-ownership-unproven")
        releases[path] = name
    try:
        profiles = read_profiles(PROFILES)
    except Diagnostic:
        failed("server-release-ownership-unproven")
    referenced = False
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            failed("server-release-shared")
        if any(not isinstance(profile.get(key, []), list)
               or any(not isinstance(p, str) for p in profile.get(key, []))
               for key in ("command", "offlineTestCommand", "artifacts", "readOnlyPaths")):
            failed("server-release-shared")
        values = [p for key in ("command", "offlineTestCommand", "artifacts", "readOnlyPaths")
                  for p in (profile.get(key) or []) if isinstance(p, str) and p.startswith("/")]
        locations = {location for value in values for location in
                     (Path(os.path.normpath(value)), Path(value).resolve())}
        matches = {path for path in releases for location in locations
                   if location == path or path in location.parents or location in path.parents}
        if matches:
            referenced = True
            if any(releases[path] != name for path in matches):
                failed("server-release-shared")
            if any(location in path.parents for location in locations for path in matches):
                failed("server-release-shared")
            release_root = MANAGED_SERVERS / ".releases"
            if any(release_root in location.parents and not any(
                    location == path or path in location.parents for path in releases)
                   for location in locations):
                failed("server-release-shared")
        # Removing the registry is safe only when every entry belongs to a selected release.
    remove_registry = referenced and all(
        any(owner == name and any(
            isinstance(value, str) and (value == str(path) or value.startswith(str(path) + "/"))
            for key in ("command", "offlineTestCommand", "artifacts", "readOnlyPaths")
            for value in (profile.get(key) or [])) for path, owner in releases.items())
        for name, profile in profiles.items())
    if referenced and not remove_registry:
        failed("server-release-shared")
    return list(releases), remove_registry


def protected_server_release(path):
    """Check root control without following links inside the sealed server tree."""
    try:
        if path.is_symlink() or not path.is_dir() or path.parent.resolve(strict=True) != path.parent:
            return False
        for parent in (path.parent, *path.parent.parents):
            info = parent.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                return False
        for directory, dirs, files in os.walk(path, followlinks=False, onerror=lambda exc: (_ for _ in ()).throw(exc)):
            for entry in [Path(directory), *(Path(directory) / n for n in dirs + files)]:
                info = entry.lstat()
                if info.st_uid != 0 or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022):
                    return False
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                        or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                    return False
        return True
    except OSError:
        return False


def check_uninstall_state_workspaces(path):
    """Reject other workspaces and unknown state before removing shared keys."""
    allowed = {"default.json", "default.lock", "default.worker.lock",
               "default.worker-active", "default.exports"}
    for entry in path.iterdir():
        mode = entry.lstat().st_mode
        expected = stat.S_ISDIR(mode) if entry.name == "default.exports" else stat.S_ISREG(mode)
        if entry.name not in allowed or not expected:
            failed("multiple-workspaces-require-manual-uninstall")


def sandbox_preflight(user):
    """Check the worker's namespace access before staging the release."""
    command = as_user(user.pw_name, "/usr/bin/bwrap", "--unshare-all", "--die-with-parent",
                      "--new-session", "--ro-bind", "/", "/", "--proc", "/proc",
                      "--dev", "/dev", "--tmpfs", "/tmp", "--", "/usr/bin/true")
    try:
        result = subprocess.run(command, capture_output=True, timeout=10, check=False)
        available = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        available = False
    if not available:
        failed("sandbox-preflight", codes=["USER_NAMESPACES_UNAVAILABLE"],
               guidance="Allow Bubblewrap to create user namespaces for the orcheo account. "
                        "On Ubuntu, review the bwrap-userns-restrict AppArmor profile in "
                        "apparmor-profiles. See the operator guide before retrying install.")


def postgres_client(major):
    directory = Path("/usr/lib/postgresql") / str(major) / "bin"
    if (directory / "pg_dump").exists():
        return directory
    env = ["env", "DEBIAN_FRONTEND=noninteractive"]
    script = Path("/usr/share/postgresql-common/pgdg/apt.postgresql.org.sh")
    if not script.exists():
        run("install PostgreSQL package tools", [
            *env, "apt-get", "install", "-y", "postgresql-common",
        ], message="Installing PostgreSQL package tools")
    if not Path("/etc/apt/sources.list.d/pgdg.sources").exists() and not Path(
        "/etc/apt/sources.list.d/pgdg.list"
    ).exists():
        run("configure PostgreSQL packages", [script], input=b"\n",
            message="Configuring PostgreSQL packages")
    run("update PostgreSQL packages", [*env, "apt-get", "update"],
        message="Updating PostgreSQL package lists")
    run("install PostgreSQL client", [
        *env, "apt-get", "install", "-y", f"postgresql-client-{major}",
    ], message="Installing the PostgreSQL client")
    return directory


def uv_binary():
    # A root user's PATH may select an executable under /root, which the
    # deployment user cannot traverse. Use the shared installation only.
    return UV if UV.is_file() and os.access(UV, os.X_OK) else None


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
    git = as_user(user.pw_name, "git", "--no-replace-objects", "-C", source)
    run("fetch main", [*git, "fetch", "origin", "refs/heads/main:refs/remotes/origin/main"])
    revision = run("resolve main", [*git, "rev-parse", "--verify", "origin/main^{commit}"])
    revision = revision.decode().strip()
    if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        failed("resolve main")
    run("main-must-include-deployment-cli", [
        *git, "cat-file", "-e", revision + ":deploy/orcheo-deploy.py",
    ])
    return revision


def protected_release(release, owner=0):
    """Check every entry and its ancestors without following directory links."""
    try:
        if (release.is_symlink() or not release.is_dir()
                or release.parent.resolve(strict=True) != release.parent):
            return False
        for parent in (release.parent, *release.parent.parents):
            info = parent.stat()
            if info.st_uid != owner or info.st_mode & 0o022:
                return False
        base = release.resolve(strict=True)

        def onerror(exc):
            raise exc

        for directory, dirs, files in os.walk(release, followlinks=False, onerror=onerror):
            for entry in [Path(directory), *(Path(directory) / n for n in dirs + files)]:
                info = entry.lstat()
                if info.st_uid != owner:
                    return False
                if stat.S_ISLNK(info.st_mode):
                    target = entry.resolve(strict=True)
                    if target != base and base not in target.parents:
                        if target != Path("/usr/bin/python3.12"):
                            return False
                        for path in (target, *target.parents):
                            st = path.stat()
                            if st.st_uid != owner or st.st_mode & 0o022:
                                return False
                elif (not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                      or info.st_mode & 0o022
                      or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
                    return False
        return True
    except (OSError, RuntimeError):
        return False


def seal_release(release, uid, *, private=False):
    """Copy the build to new root-owned inodes before making it reusable.

    Chown alone cannot revoke writable descriptors held by the build user.
    Open source entries relative to directory descriptors without following
    links; never copy special files or hard links.
    """
    holding = Path(tempfile.mkdtemp(prefix=".orcheo-build-", dir=release.parent))
    build = holding / "tree"
    release.rename(build)
    release.mkdir(mode=0o700 if private else 0o755)
    release.chmod(0o700 if private else 0o755)

    def onerror(exc):
        raise exc

    # Do not create any destination links while the source can still change.
    # A source link can become a directory between fwalk's yields; creating
    # the link early would let a later root write traverse it outside release.
    links = []
    copied_dirs = {Path(".")}
    for directory, dirs, files, fd in os.fwalk(build, follow_symlinks=False, onerror=onerror):
        relative = Path(directory).relative_to(build)
        if relative not in copied_dirs:
            failed("unsafe-release-build")
        dest = release / relative
        if os.fstat(fd).st_uid != uid:
            failed("unsafe-release-build")
        for name in dirs + files:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if info.st_uid != uid:
                failed("unsafe-release-build")
            target = dest / name
            if stat.S_ISLNK(info.st_mode):
                links.append((target, os.readlink(name, dir_fd=fd)))
            elif stat.S_ISDIR(info.st_mode):
                target.mkdir(mode=0o700 if private else 0o755)
                target.chmod(0o700 if private else 0o755)
                copied_dirs.add(relative / name)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                source_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(source_fd, "rb") as source:
                    current = os.fstat(source.fileno())
                    if (not stat.S_ISREG(current.st_mode) or current.st_uid != uid
                            or current.st_nlink != 1):
                        failed("unsafe-release-build")
                    with target.open("xb") as out:
                        shutil.copyfileobj(source, out)
                    target.chmod((0o600 if private else 0o644) | (current.st_mode & 0o111))
            else:
                failed("unsafe-release-build")
    # Every parent above was created as a directory by this process. Reject
    # names that became directories during the walk before creating links.
    if any(target.exists() or target.is_symlink() for target, _ in links):
        failed("unsafe-release-build")
    for target, value in links:
        target.symlink_to(value)
    if not protected_release(release):
        failed("release-protection-required")
    shutil.rmtree(holding)


def verify_units(source, user, revision, release):
    # The fetched commit is not a trusted policy for root systemd directives.
    for unit in UNITS:
        name = f"deploy/orcheo-{unit}@.service"
        expected = run("read release unit", as_user(
            user.pw_name, "git", "--no-replace-objects", "-C", source,
            "show", revision + ":" + name,
        ))
        contents = (release / name).read_bytes()
        if contents != expected:
            failed("release-unit-mismatch", unit=unit)
        if hashlib.sha256(contents).hexdigest() != UNIT_HASHES[unit]:
            failed("unapproved-systemd-unit", unit=unit)


def stage(source, user, revision):
    release = RELEASES / ("orcheo-release-" + revision[:7])
    marker_name = ".orcheo-deploy-revision"
    # Never trust a marker until the whole tree and its parent are protected.
    candidates = [release, *release.parent.glob(release.name + "-*")]
    for candidate in candidates:
        if protected_release(candidate):
            marker = candidate / marker_name
            if not marker.is_symlink() and marker.is_file() and marker.read_text().strip() == revision:
                verify_units(source, user, revision, candidate)
                return candidate
    if release.exists() or release.is_symlink():
        # Leave an incomplete or untrusted build untouched.
        release = release.with_name(release.name + "-" + secrets.token_hex(8))
    progress("Preparing release " + revision[:7])
    release.mkdir(mode=0o755)
    release.chmod(0o755)
    os.chown(release, user.pw_uid, user.pw_gid)
    git = as_user(user.pw_name, "git", "--no-replace-objects", "-C", source, "archive", revision)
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
        ), message="Installing locked Python dependencies")
        browser_path = b"0"
        if CONFIG.exists():
            browser_path = run("read browser location", service_command(
                ["/usr/bin/python3", "-I", "-c",
                 "import os; print(os.environ.get('PLAYWRIGHT_BROWSERS_PATH') or '0')"],
                root=True, release=release,
            )).strip()
        browser = [release / ".venv/bin/orcheo", "browser", "install", "--json"]
        if browser_path == b"0":
            run("install Chromium", as_user(user.pw_name, "env", "PLAYWRIGHT_BROWSERS_PATH=0", *browser),
                message="Downloading Chromium")
        else:
            run("install Chromium", service_command(browser, release=release), message="Downloading Chromium")
        seal_release(release, user.pw_uid)
        verify_units(source, user, revision, release)
        run("install Chromium system libraries", [
            "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y",
            *CHROMIUM_PACKAGES,
        ], message="Installing Chromium system libraries")
        marker = release / marker_name
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w") as file:
            file.write(revision + "\n")
    except Diagnostic as exc:
        exc.data["release"] = str(release)
        raise
    except OSError:
        failed("stage-release", release=str(release))
    return release


def supabase_host(host):
    return bool(host and (host.endswith(".supabase.co") or host.endswith(".pooler.supabase.com")))


def database_url(value):
    try:
        parts = urlsplit(value)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if (parts.scheme not in ("postgres", "postgresql") or not parts.hostname
                or not parts.username or parts.password or parts.fragment
                or any(k.lower() in ("password", "passfile", "sslpassword") for k in query)
                or (parts.hostname.endswith(".supabase.com") and parts.port == 6543)):
            failed("invalid-database-url")
        # Access the port even for non-Supabase URLs to reject invalid ports.
        _ = parts.port
        if parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            query["sslmode"] = "verify-full"
            query.setdefault("sslrootcert", str(SUPABASE_CA) if supabase_host(parts.hostname)
                             else "/etc/ssl/certs/ca-certificates.crt")
        return urlunsplit(parts._replace(query=urlencode(query)))
    except ValueError:
        failed("invalid-database-url")


def database_credentials(value):
    """Separate an optional URL password before storing the connection settings."""
    try:
        parts = urlsplit(value)
        password = None
        if parts.password is not None:
            userinfo, host = parts.netloc.rsplit("@", 1)
            username, encoded = userinfo.split(":", 1)
            password = unquote(encoded, errors="strict")
            if not password or any(c in password for c in ("\n", "\r", "\0")):
                failed("invalid-database-url")
            parts = parts._replace(netloc=username + "@" + host)
        return database_url(urlunsplit(parts)), password
    except (ValueError, UnicodeError):
        failed("invalid-database-url")


def ensure_supabase_ca(values):
    """Install the bundled public CA for Supabase connections using the default path."""
    if not values:
        return
    parts = urlsplit(values["ORCHEO_DSN"])
    if (not supabase_host(parts.hostname)
            or dict(parse_qsl(parts.query)).get("sslrootcert") != str(SUPABASE_CA)):
        return
    ensure_state_parent(SUPABASE_CA.parent)
    contents = SUPABASE_CA_PEM.encode()
    if SUPABASE_CA.exists() or SUPABASE_CA.is_symlink():
        info = SUPABASE_CA.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or SUPABASE_CA.read_bytes() != contents):
            failed("supabase-ca-file-conflict")
        return
    fd, name = tempfile.mkstemp(dir=SUPABASE_CA.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            os.fchmod(file.fileno(), 0o644)
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        os.link(name, SUPABASE_CA)
        sync_directory(SUPABASE_CA.parent)
    finally:
        os.unlink(name)


def env_value(value):
    if any(c in value for c in ("\n", "\r", "\0")):
        failed("invalid-configuration-value")
    return '"' + "".join("\\" + c if c in '\\\"$`' else c for c in value) + '"'


def write_config(values, group):
    CONFIG.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    os.chown(CONFIG.parent, 0, group)
    os.chmod(CONFIG.parent, 0o750)
    contents = "".join(key + "=" + env_value(value) + "\n" for key, value in values.items())
    fd, name = tempfile.mkstemp(dir=CONFIG.parent)
    try:
        with os.fdopen(fd, "w") as file:
            os.fchown(file.fileno(), 0, group)
            os.fchmod(file.fileno(), 0o640)
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        os.link(name, CONFIG)  # Publish a complete file without replacing an existing one.
        sync_directory(CONFIG.parent)
    finally:
        os.unlink(name)


def initialize_profiles(group, marker=None):
    """Create the host registry without replacing an existing file."""
    PROFILES.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    if not root_controlled_directory(PROFILES.parent):
        failed("unsafe-profile-registry")
    if PROFILES.exists() or PROFILES.is_symlink():
        info = PROFILES.lstat()
        readable = bool(info.st_mode & 0o004 or (info.st_gid == group and info.st_mode & 0o040))
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022 or not readable):
            failed("unsafe-profile-registry")
        try:
            read_profiles(PROFILES)
        except Diagnostic:
            failed("invalid-profile-registry")
        if marker:
            # Only a registry bearing this installation's durable intent is exclusive.
            with PROFILES.open() as file:
                owned = file.readline() == "# " + marker + "\n"
            if owned:
                return {"device": info.st_dev, "inode": info.st_ino,
                        "ctimeNs": info.st_ctime_ns, "exclusive": True}
        return None  # Existing registries may be shared.
    contents = "[profiles]\n"
    legacy = PROFILES.with_suffix(".json")
    if legacy.is_symlink():
        failed("unsafe-profile-registry")
    migrated = legacy.exists()
    if migrated:
        info = legacy.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            failed("unsafe-profile-registry")
        try:
            contents = registry_toml(parse_json(legacy.read_bytes()))
        except (Diagnostic, OSError, ValueError, UnicodeError):
            failed("invalid-profile-registry")
    if marker and not migrated:
        contents = "# " + marker + "\n" + contents
    fd, name = tempfile.mkstemp(dir=PROFILES.parent)
    try:
        with os.fdopen(fd, "w") as file:
            os.fchown(file.fileno(), 0, group)
            os.fchmod(file.fileno(), 0o640)
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        os.link(name, PROFILES)
        sync_directory(PROFILES.parent)
    finally:
        os.unlink(name)
    info = PROFILES.lstat()
    if migrated:
        return None  # The imported registry may be shared with other installations.
    return {"device": info.st_dev, "inode": info.st_ino, "ctimeNs": info.st_ctime_ns,
            "exclusive": True}


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def root_controlled_directory(path):
    try:
        for directory in (path, *path.parents):
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                    or info.st_mode & 0o022):
                return False
        return True
    except OSError:
        return False


def absolute_state_path(value):
    """Validate the operator's input before canonicalizing it."""
    path = Path(value)
    if not path.is_absolute():
        failed("state-directory-must-be-absolute")
    return path.resolve()


def ensure_state_parent(path):
    """Create missing parents only under a root controlled directory."""
    missing = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        current = current.parent
    if not root_controlled_directory(current):
        failed("unsafe-state-parent")
    for directory in reversed(missing):
        directory.mkdir(mode=0o755)
        os.chown(directory, 0, 0)
        os.chmod(directory, 0o755)


def install_journal():
    if not INSTALL_JOURNAL.exists() and not INSTALL_JOURNAL.is_symlink():
        return None
    info = INSTALL_JOURNAL.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        failed("unsafe-install-journal")
    try:
        value = json.loads(INSTALL_JOURNAL.read_text())
        if value["phase"] not in ("prepared", "initializing", "initialized"):
            failed("unsafe-install-journal")
        for key in ("state", "source", "release", "revision", "deployUser"):
            if not isinstance(value[key], str) or not value[key]:
                failed("unsafe-install-journal")
        return value
    except (ValueError, KeyError, TypeError):
        failed("unsafe-install-journal")


def save_install_journal(value):
    save_journal(INSTALL_JOURNAL, value)


def save_journal(path, value):
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(value, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def upgrade_journal():
    if not UPGRADE_JOURNAL.exists() and not UPGRADE_JOURNAL.is_symlink():
        return None
    info = UPGRADE_JOURNAL.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        failed("unsafe-upgrade-journal")
    try:
        value = json.loads(UPGRADE_JOURNAL.read_text())
        if value["phase"] not in ("prepared", "switching", "switched", "ready"):
            failed("unsafe-upgrade-journal")
        for key in ("source", "release", "previous", "revision", "deployUser", "backup"):
            if not isinstance(value[key], str) or not value[key]:
                failed("unsafe-upgrade-journal")
        return value
    except (ValueError, KeyError, TypeError):
        failed("unsafe-upgrade-journal")


def database_preflight(release, values):
    # Only fixed reason strings may leave the child. Driver errors can contain
    # connection details, so never return their text.
    code = """
import json, os, sys
v = json.load(sys.stdin) if sys.argv[1] == 'stdin' else os.environ
try:
    import psycopg
except ImportError:
    print('driver-unavailable')
    sys.exit(0)
try:
    with psycopg.connect(v['ORCHEO_DSN'], password=v['PGPASSWORD'], connect_timeout=10) as conn:
        exists = conn.execute("SELECT to_regclass('workspaces')").fetchone()[0] is not None
    print('workspace-table-exists' if exists else 'ok')
except Exception as exc:
    message = str(exc).lower()
    state = getattr(exc, 'sqlstate', None)
    if 'certificate verify failed' in message or 'certificate verification failed' in message:
        reason = 'tls-verification-failed'
    elif 'root certificate' in message or 'sslrootcert' in message:
        reason = 'ca-certificate-unavailable'
    elif state == '28P01' or 'password authentication failed' in message:
        reason = 'authentication-failed'
    elif state == '3D000' or ('database ' in message and 'does not exist' in message):
        reason = 'database-not-found'
    elif 'could not translate host name' in message or 'name or service not known' in message:
        reason = 'dns-failed'
    elif 'network is unreachable' in message or 'no route to host' in message:
        reason = 'network-unreachable'
    elif 'connection refused' in message:
        reason = 'connection-refused'
    elif 'timeout' in message or 'timed out' in message:
        reason = 'connection-timeout'
    elif state == '42501':
        reason = 'permission-denied'
    elif state == '28000' or 'tenant or user not found' in message:
        reason = 'authorization-failed'
    else:
        reason = 'database-error'
    print(reason)
"""
    command = [release / ".venv/bin/python", "-I", "-c", code]
    try:
        if values is None:
            # Resume from the protected systemd environment file without reading it
            # in the helper or exposing its contents in arguments.
            result = run("database-preflight", service_command([*command, "environment"], release=release))
        else:
            result = run("database-preflight", as_user("orcheo", *command, "stdin"),
                         input=json.dumps(values).encode())
    except Diagnostic as exc:
        exc.data["reason"] = "preflight-process-failed"
        raise
    reason = (result or b"").decode("ascii", errors="replace").strip()
    if reason != "ok":
        known = {
            "driver-unavailable", "workspace-table-exists", "tls-verification-failed",
            "ca-certificate-unavailable", "authentication-failed", "database-not-found",
            "dns-failed", "network-unreachable", "connection-refused", "connection-timeout",
            "permission-denied", "authorization-failed", "database-error",
        }
        failed("database-preflight", reason=reason if reason in known else "preflight-process-failed")


def initialization_state(release):
    # Inspect without repairing, pausing or writing either history store.
    code = """
import json, os
from orcheo.cli import local_service
from orcheo.service import token_hash
s = local_service().storage
with s.connect() as conn:
    table = conn.execute("SELECT to_regclass('workspaces') AS name").fetchone()['name']
    row = conn.execute('SELECT head FROM workspaces WHERE workspace_id=%s',
                       (s.workspace,)).fetchone() if table else None
    grant = conn.execute('SELECT token_hash FROM grants WHERE workspace_id=%s AND actor=%s',
                         (s.workspace, 'operator')).fetchone() if row else None
if not s.state_path.exists() and not row:
    print('empty')
else:
    state = s.state() if s.state_path.exists() else {}
    ready = (row and grant and grant['token_hash'] == token_hash(os.environ['ORCHEO_TOKEN'])
             and state.get('pending') is None and state.get('committed') == row['head'])
    print('ready' if ready else 'unknown')
"""
    result = run("inspect-initialization", service_command(
        [release / ".venv/bin/python", "-I", "-c", code], release=release,
    )).decode().strip()
    if result not in ("empty", "ready", "unknown"):
        failed("inspect-initialization")
    return result


def recorded_uninstall_release(journal):
    """Verify the sealed release named by a protected deployment journal."""
    release = Path(journal["release"])
    marker = release / ".orcheo-deploy-revision"
    revision = journal["revision"]
    if (release.parent != RELEASES or not re.fullmatch(r"[0-9a-f]{40,64}", revision)
            or not re.fullmatch(r"orcheo-release-[0-9a-f]{7}(?:-[0-9a-f]{16})?", release.name)
            or not revision.startswith(release.name[15:22]) or not protected_release(release)
            or marker.is_symlink() or not marker.is_file() or marker.read_text().strip() != revision):
        failed("unsafe-install-release")
    return release


def install_uninstall_release(journal):
    """Verify the staged code and active link for an interrupted install."""
    release = recorded_uninstall_release(journal)
    if ((ROOT.exists() or ROOT.is_symlink()) and
            (not ROOT.is_symlink() or ROOT.resolve() != release)):
        failed("unsafe-install-release")
    return release


def require_install_uninstall_workspaces(release, phase, state_path=None):
    """Check workspace IDs and the selected state path without exposing configuration."""
    code = """
import json, os, sys, psycopg
configured = os.environ.get('ORCHEO_STATE_DIR', '')
matches = (bool(configured) and os.path.isabs(configured) and
           os.path.realpath(configured) == os.path.realpath(sys.argv[1]))
with psycopg.connect(os.environ['ORCHEO_DSN'], password=os.environ['PGPASSWORD'], connect_timeout=10) as conn:
    conn.execute('SET TRANSACTION READ ONLY')
    exists = conn.execute("SELECT to_regclass('workspaces')").fetchone()[0]
    if exists:
        ids = [r[0] for r in conn.execute('SELECT workspace_id FROM workspaces ORDER BY workspace_id')]
    else:
        # A missing workspaces table is safe only in an otherwise empty database.
        tables = conn.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                              "WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')").fetchone()[0]
        ids = [] if not tables else None
    print(json.dumps({'ids': ids, 'stateMatches': matches}))
"""
    output = run("inspect-install-workspaces", service_command(
        [release / ".venv/bin/python", "-I", "-c", code, str(state_path or "")], release=release,
    ))
    try:
        result = json.loads(output)
        ids = result["ids"]
        matches = result["stateMatches"]
    except (ValueError, TypeError, KeyError):
        failed("inspect-install-workspaces")
    if matches is not True:
        failed("state-directory-mismatch")
    allowed = (["default"],) if phase == "installed" else (([],) if phase == "prepared" else ([], ["default"]))
    if ids not in allowed:
        failed("shared-workspace-uninstall-requires-manual-coordination")


def effective_unit(unit):
    try:
        result = subprocess.run([
            SYSTEMCTL, "show", f"orcheo-{unit}@default.service", "--no-pager", "--all",
            "--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload",
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
    except OSError:
        failed("read-systemd-unit", unit=unit)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (set(values) != {"LoadState", "FragmentPath", "DropInPaths", "NeedDaemonReload"}
            or (result.returncode and values["LoadState"] != "not-found")):
        failed("read-systemd-unit", unit=unit)
    return values


def system_unit_paths():
    # The manager's search path includes generator and vendor directories.
    # An absent unit may not report global drop-ins until its template exists.
    output = run("read-systemd-unit-paths", [
        SYSTEMCTL, "show", "--property=UnitPath", "--value", "--no-pager",
    ]).decode().split()
    if not output or any(not path.startswith("/") for path in output):
        failed("read-systemd-unit-paths")
    return [Path(path) for path in output]


def missing_unit_dropins(unit, paths):
    names = ("service.d", "orcheo-.service.d", f"orcheo-{unit}@.service.d",
             f"orcheo-{unit}@default.service.d")
    return sorted({str(path) for base in paths for name in names
                   for path in (base / name).glob("*.conf")})


def custom_unit(unit, paths):
    failed("custom-systemd-unit", unit=unit, paths=paths,
           guidance="Inspect the effective unit and drop-ins; remove or adjust unapproved "
                    "overrides only after reviewing their hardening settings, then daemon-reload.")


def check_units(release=None, *, units=UNITS):
    paths = None
    for unit in units:
        name = f"orcheo-{unit}@.service"
        target = UNIT_DIR / name
        if release is not None:
            source = release / "deploy" / name
            if hashlib.sha256(source.read_bytes()).hexdigest() != UNIT_HASHES[unit]:
                failed("unapproved-systemd-unit", unit=unit)
        if target.is_symlink():
            custom_unit(unit, [str(target)])
        if target.exists():
            info = target.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_mode & 0o022
                    or hashlib.sha256(target.read_bytes()).hexdigest() != UNIT_HASHES[unit]):
                custom_unit(unit, [str(target)])
        effective = effective_unit(unit)
        if effective["DropInPaths"]:
            custom_unit(unit, effective["DropInPaths"].split())
        if not target.exists():
            if paths is None:
                paths = system_unit_paths()
            dropins = missing_unit_dropins(unit, paths)
            if dropins:
                custom_unit(unit, dropins)
        if (effective["DropInPaths"] or effective["NeedDaemonReload"] != "no"
                or (target.exists() and (
                    effective["LoadState"] != "loaded"
                    or effective["FragmentPath"] != str(target)
                ))
                or (not target.exists() and (
                    effective["LoadState"] != "not-found" or effective["FragmentPath"]
                ))):
            custom_unit(unit, [effective["FragmentPath"] or str(target)])
    if any(path.name != "default.env" for path in CONFIG.parent.glob("*.env")):
        failed("multiple-workspaces-require-manual-upgrade")


def switch_release(release):
    check_units(release)
    for unit in UNITS:
        source = release / f"deploy/orcheo-{unit}@.service"
        run("install systemd units", ["install", "-m", "0644", source, "/etc/systemd/system/"])
    systemctl("daemon-reload")
    check_units(release)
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
subprocess.run([sys.argv[1] + "/pg_dump", "-Fc"], env=env,
               stdout=sys.stdout.buffer, stderr=subprocess.DEVNULL, check=True)
"""


def backup(release):
    progress("Backing up PostgreSQL")
    version = run("read PostgreSQL version", service_command(
        [release / ".venv/bin/python", "-c",
         "import os,psycopg; "
         "c=psycopg.connect(os.environ['ORCHEO_DSN']); "
         "print(c.info.server_version // 10000); c.close()"],
        release=release,
    ))
    try:
        major = int(version.strip())
    except ValueError:
        failed("read PostgreSQL version")
    if not 17 <= major <= 99:
        failed("unsupported-PostgreSQL-version")
    bin_dir = postgres_client(major)
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = BACKUPS.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        failed("backup-directory-permissions")
    path = BACKUPS / ("pre-deploy-" + str(time.time_ns()) + ".dump")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            run("database backup", service_command(
                [release / ".venv/bin/python", "-c", BACKUP_CODE, bin_dir],
                release=release,
            ), stdout=out)
        with path.open("rb") as dump:
            run("verify database backup", as_user("orcheo", bin_dir / "pg_restore", "-l"),
                stdin=dump, stdout=subprocess.DEVNULL)
    except (Diagnostic, OSError):
        path.unlink(missing_ok=True)
        raise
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
        if args.operation == "uninstall":
            require_ubuntu()
            return uninstall(args), [], 0
        if UNINSTALL_JOURNAL.exists() or UNINSTALL_JOURNAL.is_symlink():
            failed("uninstall-in-progress-run-uninstall")
        return execute_locked(args), [], 0


def uninstall_mounts():
    """Include bind mounts, which ismount alone cannot identify."""
    if sys.platform != "linux":
        return set()
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
        return {Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
                for line in lines}
    except (OSError, IndexError):
        failed("read-mount-table")


def uninstall_plan(args):
    """Inventory only paths with established ownership; never load environment files."""
    import pwd

    if SETTINGS.exists() or SETTINGS.is_symlink():
        info = SETTINGS.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            failed("unsafe-deployment-settings")
    settings = read_settings()
    pending_install = install_journal()
    install_check = None
    if pending_install:
        release = install_uninstall_release(pending_install)
        if CONFIG.exists():
            install_check = {"release": str(release), "revision": pending_install["revision"],
                             "phase": pending_install["phase"]}
        settings.setdefault("state", pending_install["state"])
        settings.setdefault("accountOwned", pending_install.get("accountOwned", False))
        settings.setdefault("accountIdentity", pending_install.get("accountIdentity"))
        settings.setdefault("profileOwned", pending_install.get("profileOwned"))
        # Recover creation interrupted between the OS operation and journal update.
        if pending_install.get("accountIntent") and not settings.get("accountOwned"):
            try:
                account = pwd.getpwnam("orcheo")
            except KeyError:
                pass
            else:
                if account.pw_gecos == pending_install["accountIntent"]:
                    settings["accountOwned"] = True
                    settings["accountIdentity"] = {
                        "uid": account.pw_uid, "marker": pending_install["accountIntent"]}
        if pending_install.get("profileIntent") and not settings.get("profileOwned"):
            if PROFILES.exists() and not PROFILES.is_symlink():
                info = PROFILES.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022:
                    with PROFILES.open() as file:
                        if file.readline() == "# " + pending_install["profileIntent"] + "\n":
                            settings["profileOwned"] = {
                                "device": info.st_dev, "inode": info.st_ino,
                                "ctimeNs": info.st_ctime_ns, "exclusive": True}
    if any(p.name != "default.env" for p in CONFIG.parent.glob("*.env")):
        failed("multiple-workspaces-require-manual-uninstall")
    check_uninstall_instances()
    check_units()
    paths = []
    def add(path, kind):
        if path.exists() or path.is_symlink():
            paths.append({"path": str(path), "kind": kind})

    for unit in UNITS:
        add(UNIT_DIR / f"orcheo-{unit}@.service", "unit")
    pending_link = ROOT.parent / ".orcheo-next"
    if pending_link.exists() or pending_link.is_symlink():
        # A switch can stop after symlink creation and before replace. Only
        # a protected journal can authorize removing this link.
        upgrade = None if pending_install else upgrade_journal()
        if pending_install and pending_install["phase"] == "prepared":
            target = install_uninstall_release(pending_install)
        elif upgrade and upgrade["phase"] == "switching":
            target = recorded_uninstall_release(upgrade)
        else:
            failed("custom-deployment-link", path=str(pending_link))
        if (not pending_link.is_symlink() or pending_link.lstat().st_uid != 0 or
                Path(os.path.abspath(pending_link.parent / os.readlink(pending_link))) != target):
            failed("custom-deployment-link", path=str(pending_link))
        add(pending_link, "link")
    for link, target in ((ROOT, None), (CLI_ENTRY, CLI_TARGET), (ENTRY, HELPER / "run")):
        if (link == ROOT and link.is_dir() and not link.is_symlink()
                and ENTRY.is_symlink()
                and Path(os.path.abspath(ENTRY.parent / os.readlink(ENTRY)))
                == ROOT / "deploy/orcheo-deploy.py"
                and (ROOT / "deploy/orcheo-deploy.py").is_file()):
            # A legacy checkout is not a managed release. Remove only its
            # verified entry link, leaving the checkout for the operator.
            continue
        if link.is_symlink():
            actual = Path(os.path.abspath(link.parent / os.readlink(link)))
            allowed = {target}
            if link == ENTRY:
                # install_helper accepts this exact legacy link during adoption.
                allowed.add(ROOT / "deploy/orcheo-deploy.py")
            if target is not None and actual not in allowed:
                failed("custom-deployment-link", path=str(link))
            if link == ROOT and actual.parent != RELEASES:
                failed("custom-deployment-link", path=str(link))
            add(link, "link")
        elif link.exists():
            failed("custom-deployment-link", path=str(link))
    for release in sorted(RELEASES.glob("orcheo-release-*")):
        if not re.fullmatch(r"orcheo-release-[0-9a-f]{7}(?:-[0-9a-f]{16})?", release.name):
            continue
        marker = release / ".orcheo-deploy-revision"
        if not protected_release(release) or marker.is_symlink() or not marker.is_file():
            continue
        revision = marker.read_text().strip()
        if re.fullmatch(r"[0-9a-f]{40,64}", revision) and revision.startswith(release.name[15:22]):
            add(release, "release")
    for path in (HELPER, *sorted(HELPER.parent.glob(HELPER.name + ".previous-*"))):
        if path.exists() or path.is_symlink():
            if (path != HELPER and not re.fullmatch(re.escape(HELPER.name) + r"\.previous-[0-9a-f]{16}", path.name)
                    or not protected_release(path)):
                failed("unsafe-deployment-helper")
            add(path, "helper")
    # Only the TOML file created by this installation has ownership evidence.
    # JSON registries and independently created TOML files can be shared.
    owned_profile = settings.get("profileOwned")
    if owned_profile and (PROFILES.exists() or PROFILES.is_symlink()):
        info = PROFILES.lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                and owned_profile == {"device": info.st_dev, "inode": info.st_ino,
                                      "ctimeNs": info.st_ctime_ns, "exclusive": True}):
            add(PROFILES, "configuration")
    for path in (CONFIG, SETTINGS, INSTALL_JOURNAL, UPGRADE_JOURNAL):
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                failed("unsafe-deployment-configuration", path=str(path))
            add(path, "configuration")
    selected_servers = getattr(args, "delete_server_release", [])
    if selected_servers:
        if not CONFIG.exists():
            failed("workspace-configuration-required-for-uninstall")
        server_paths, remove_registry = server_release_inventory(selected_servers, settings)
        for path in server_paths:
            add(path, "server release")
        if remove_registry and not any(item["path"] == str(PROFILES) for item in paths):
            add(PROFILES, "configuration")
        # A server release may not be removed while its registry is retained.
        if remove_registry and not any(item["path"] == str(PROFILES) for item in paths):
            failed("server-release-shared")
    if args.delete_backups and BACKUPS.exists():
        if not root_controlled_directory(BACKUPS):
            failed("unsafe-backup-directory")
        for path in sorted(BACKUPS.glob("pre-deploy-*.dump")):
            if not re.fullmatch(r"pre-deploy-[0-9]+\.dump", path.name) or not stat.S_ISREG(path.lstat().st_mode):
                failed("unsafe-backup-directory")
            add(path, "backup")
    recorded = settings.get("state")
    # A supported state move retains the old directory for recovery. The
    # environment is deliberately never read, so require the operator to
    # confirm the active path and reconcile the record before removing it.
    if recorded and not args.state_dir:
        failed("active-state-directory-confirmation-required")
    if recorded and str(Path(args.state_dir)) != recorded:
        failed("state-directory-mismatch")
    state = args.state_dir
    if not state and (CONFIG.exists() or recorded):
        failed("active-state-directory-confirmation-required")
    if state:
        path = Path(state)
        if (not path.is_absolute() or path == Path("/")
                or path != Path(os.path.normpath(path)) or not root_controlled_directory(path.parent)):
            failed("unsafe-state-directory")
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if (not CONFIG.exists() and pending_install and pending_install["phase"] == "prepared"
                    and stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                    and not info.st_mode & 0o022 and not any(path.iterdir())):
                # The installer accepts a preexisting empty root-owned directory.
                # Before configuration creation it has no ownership evidence.
                state = None
            elif not CONFIG.exists():
                failed("workspace-configuration-required-for-uninstall")
            else:
                try:
                    account = pwd.getpwnam("orcheo")
                except KeyError:
                    failed("service-account-missing")
                if (pending_install and pending_install["phase"] == "prepared" and stat.S_ISDIR(info.st_mode)
                        and info.st_uid == 0 and not info.st_mode & 0o077 and not any(path.iterdir())
                        and info.st_uid != account.pw_uid):
                    # mkdir may have completed before chown. Preserve it.
                    state = None
                elif not stat.S_ISDIR(info.st_mode) or info.st_uid != account.pw_uid or info.st_mode & 0o077:
                    failed("unsafe-state-directory")
            if state is not None:
                check_uninstall_state_workspaces(path)
                add(path, "state")
        elif CONFIG.exists() and not (pending_install and pending_install["phase"] in ("prepared", "initializing")):
            failed("active-state-directory-missing")
    if args.remove_account:
        if settings.get("accountOwned") is not True:
            failed("service-account-not-owned")
        try:
            account = pwd.getpwnam("orcheo")
        except KeyError:
            failed("service-account-missing")
        verify_owned_account(account, settings.get("accountIdentity"))
    mounts = uninstall_mounts()
    for item in paths:
        path = Path(item["path"])
        if item["kind"] not in ("link", "unit", "configuration", "backup"):
            if any(m == path or path in m.parents for m in mounts):
                failed("mounted-resource-requires-manual-removal", path=str(path))
        info = path.lstat()
        item.update(device=info.st_dev, inode=info.st_ino)
        # Identity alone does not detect edits made in place. Never read the
        # configuration contents to establish whether they changed.
        if item["kind"] in ("configuration", "unit", "link", "backup"):
            item["ctimeNs"] = info.st_ctime_ns
        elif stat.S_ISDIR(info.st_mode):
            # Compare directory changes at confirmation time. State can change
            # while services stop, so this is not a removal-time constraint.
            item["previewCtimeNs"] = info.st_ctime_ns
            item["directoryMode"] = info.st_mode
            item["directoryOwner"] = info.st_uid
            if item["kind"] in ("release", "helper", "server release"):
                item["treeDigest"] = uninstall_tree_digest(path)
    return {"resources": paths, "removeAccount": settings["accountIdentity"] if args.remove_account else None,
            "activeStatePath": str(Path(args.state_dir)) if args.state_dir else None,
            "workspaceCheck": CONFIG.exists(), "installWorkspaceCheck": install_check,
            "stateUnrecorded": not bool(args.state_dir),
            "serverReleaseAttestation": bool(selected_servers),
            "preserved": ["PostgreSQL databases and roles", "shared packages, Redis and uv",
                          "bootstrap and source checkouts", "shared server releases and unowned profiles",
                          "unselected backups and custom resources"]}


def uninstall_digest(plan):
    """Bind confirmation to the complete, deterministic preview inventory."""
    data = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(("orcheo-uninstall-v4\n" + data).encode()).hexdigest()


def uninstall_tree_digest(path):
    """Fingerprint directory metadata without opening file contents or following links."""
    digest = hashlib.sha256()

    def visit(directory):
        try:
            for child in sorted(directory.iterdir()):
                info = child.lstat()
                relative = str(child.relative_to(path))
                record = [relative, info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns]
                digest.update(json.dumps(record, ensure_ascii=True).encode() + b"\n")
                if stat.S_ISDIR(info.st_mode):
                    visit(child)
        except OSError:
            failed("uninstall-resource-unreadable", path=str(directory))

    visit(path)
    return digest.hexdigest()


def uninstall_unit_state(unit):
    try:
        result = subprocess.run([
            SYSTEMCTL, "show", f"orcheo-{unit}@default.service", "--no-pager", "--all",
            "--property=LoadState,ActiveState,UnitFileState",
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
    except OSError:
        failed("read-systemd-unit", unit=unit)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (set(values) != {"LoadState", "ActiveState", "UnitFileState"}
            or (result.returncode and values["LoadState"] != "not-found")):
        failed("read-systemd-unit", unit=unit)
    return values


def check_uninstall_instances():
    """Reject additional instances even when no workspace environment file exists."""
    for action, options in (("list-units", ["--all", "--plain"]),
                            ("list-unit-files", [])):
        output = run("list-systemd-units", [SYSTEMCTL, action, *options, "--no-legend",
                                             "--no-pager", "orcheo-*@*.service"]).decode()
        for line in output.splitlines():
            fields = line.split()
            if not fields:
                continue
            name = fields[0]
            for unit in UNITS:
                prefix = f"orcheo-{unit}@"
                if (name.startswith(prefix) and name.endswith(".service")
                        and name not in (prefix + ".service", prefix + "default.service")):
                    failed("additional-systemd-instances-require-manual-uninstall", unit=unit)


def uninstall_units_present(plan):
    """Check every managed unit against the confirmed inventory, including absences."""
    check_uninstall_instances()
    templates = {Path(item["path"]): item for item in plan["resources"] if item["kind"] == "unit"}
    present, check = [], []
    for unit in UNITS:
        path = UNIT_DIR / f"orcheo-{unit}@.service"
        item = templates.get(path)
        if path.exists() or path.is_symlink():
            if item is None:
                failed("uninstall-resource-changed", path=str(path))
            uninstall_resource_info(item, set())
            present.append(unit)
            check.append(unit)
            continue
        # A removed template may remain cached until daemon-reload. Never
        # issue a stop against a unit whose template cannot be verified.
        values = uninstall_unit_state(unit)
        if (values["ActiveState"] != "inactive"
                or values["UnitFileState"] not in ("", "disabled", "masked")):
            custom_unit(unit, [str(path)])
        # Check absent units too, except a previously inventoried template
        # removed during this uninstall, which can still be cached.
        if item is None:
            check.append(unit)
        else:
            effective = effective_unit(unit)
            if (effective["DropInPaths"] or effective["NeedDaemonReload"] not in ("yes", "no")
                    or (effective["LoadState"], effective["FragmentPath"])
                    not in (("not-found", ""), ("loaded", str(path)))):
                custom_unit(unit, [effective["FragmentPath"] or str(path)])
    check_units(units=check)
    return present


def verify_uninstall_units_stopped(plan):
    uninstall_units_present(plan)
    for unit in UNITS:
        values = uninstall_unit_state(unit)
        if (values["ActiveState"] != "inactive"
                or values["UnitFileState"] not in ("", "disabled", "masked")):
            failed("uninstall-unit-not-stopped", unit=unit)


def check_uninstall_switch_link(plan):
    """Reject a switch link introduced or replaced after the preview."""
    path = ROOT.parent / ".orcheo-next"
    if path.exists() or path.is_symlink():
        item = next((item for item in plan["resources"]
                     if item["kind"] == "link" and item["path"] == str(path)), None)
        if item is None:
            failed("custom-deployment-link", path=str(path))
        uninstall_resource_info(item, set())


def stop_uninstall_units(plan):
    """Stop again on resume: an operator may have restarted services."""
    present = uninstall_units_present(plan)
    if present:
        names = [f"orcheo-{unit}@default" for unit in present]
        systemctl("stop", *names)
        systemctl("disable", *names)
    verify_uninstall_units_stopped(plan)


def uninstall_resource_info(item, mounts):
    path = Path(item["path"])
    if not path.exists() and not path.is_symlink():
        return None
    info = path.lstat()
    if ((info.st_dev, info.st_ino) != (item["device"], item["inode"])
            or ("ctimeNs" in item and info.st_ctime_ns != item["ctimeNs"])):
        failed("uninstall-resource-changed", path=str(path))
    if ("directoryMode" in item and (info.st_mode != item["directoryMode"]
            or info.st_uid != item["directoryOwner"])):
        failed("uninstall-resource-changed", path=str(path))
    if (item["kind"] in ("release", "helper", "server release") and "previewCtimeNs" in item
            and info.st_ctime_ns != item["previewCtimeNs"]):
        failed("uninstall-resource-changed", path=str(path))
    if item["kind"] not in ("link", "unit", "configuration", "backup"):
        if any(m == path or path in m.parents for m in mounts):
            failed("mounted-resource-requires-manual-removal", path=str(path))
    if "treeDigest" in item and uninstall_tree_digest(path) != item["treeDigest"]:
        failed("uninstall-resource-changed", path=str(path))
    return info


def uninstall_deletion_tomb(path, pending):
    if pending["path"] != str(path):
        failed("unsafe-uninstall-journal")
    tomb = Path(pending["tomb"])
    if tomb.parent != path.parent or not re.fullmatch(r"\.orcheo-uninstall-[0-9a-f]{32}", tomb.name):
        failed("unsafe-uninstall-journal")
    return tomb


def check_uninstall_tomb(item, tomb, mounts):
    info = tomb.lstat()
    if ((info.st_dev, info.st_ino) != (item["device"], item["inode"])
            or not stat.S_ISDIR(info.st_mode)
            or ("directoryMode" in item and (info.st_mode != item["directoryMode"]
                or info.st_uid != item["directoryOwner"]))):
        failed("uninstall-resource-changed", path=str(tomb))
    if any(m == tomb or tomb in m.parents for m in mounts):
        failed("mounted-resource-requires-manual-removal", path=str(tomb))
    if item["kind"] == "state":
        check_uninstall_state_workspaces(tomb)


def complete_uninstall_resource(item, journal):
    """Record completion only after the removal and parent directory are synced."""
    completed = journal["completed"]
    path = item["path"]
    if path in completed:
        failed("unsafe-uninstall-journal")
    completed.append(path)
    if journal.get("deletion", {}).get("path") == path:
        del journal["deletion"]
    save_journal(UNINSTALL_JOURNAL, journal)


def check_uninstall_completion(plan, journal, mounts):
    """Require evidence for every absent resource before removing anything else."""
    items = {item["path"]: item for item in plan["resources"]}
    completed = journal.get("completed")
    if (len(items) != len(plan["resources"]) or not isinstance(completed, list)
            or any(not isinstance(path, str) or path not in items for path in completed)
            or len(set(completed)) != len(completed)):
        failed("unsafe-uninstall-journal")
    pending = journal.get("deletion")
    if pending is not None:
        if (not isinstance(pending, dict) or pending.get("path") not in items
                or pending["path"] in completed or pending.get("phase") not in ("renaming", "deleting")
                or not isinstance(pending.get("tomb"), str)):
            failed("unsafe-uninstall-journal")
        tomb = uninstall_deletion_tomb(Path(pending["path"]), pending)
        if tomb.exists() or tomb.is_symlink():
            check_uninstall_tomb(items[pending["path"]], tomb, mounts)
        elif pending["phase"] == "deleting":
            # A missing tomb could have been moved externally. The deleting
            # intent alone cannot prove that rmtree completed.
            failed("uninstall-removal-unverified", path=str(tomb))
    for path, item in items.items():
        present = Path(path).exists() or Path(path).is_symlink()
        if path in completed:
            if present:
                failed("uninstall-resource-changed", path=path)
        elif pending and pending["path"] == path:
            tomb = uninstall_deletion_tomb(Path(path), pending)
            tomb_present = tomb.exists() or tomb.is_symlink()
            if present and tomb_present or not present and not tomb_present:
                failed("uninstall-removal-unverified", path=path)
            if pending["phase"] == "deleting" and present:
                failed("uninstall-resource-changed", path=path)
            if present:
                uninstall_resource_info(item, mounts)
        elif not present:
            failed("uninstall-removal-unverified", path=path)
        else:
            uninstall_resource_info(item, mounts)


def remove_uninstall_directory(item, journal, mounts):
    """Rename a verified tree before deletion so a partial rmtree can resume."""
    path = Path(item["path"])
    pending = journal.get("deletion")
    if pending is None:
        if uninstall_resource_info(item, mounts) is None:
            failed("uninstall-removal-unverified", path=str(path))
        if item["kind"] == "state":
            check_uninstall_state_workspaces(path)
        tomb = path.with_name(".orcheo-uninstall-" + secrets.token_hex(16))
        pending = {"path": str(path), "tomb": str(tomb), "phase": "renaming"}
        journal["deletion"] = pending
        save_journal(UNINSTALL_JOURNAL, journal)
    tomb = uninstall_deletion_tomb(path, pending)
    if pending["phase"] == "renaming":
        if not tomb.exists() and not tomb.is_symlink():
            if uninstall_resource_info(item, mounts) is None:
                failed("uninstall-resource-changed", path=str(path))
            path.rename(tomb)
            sync_directory(path.parent)
        elif path.exists() or path.is_symlink():
            failed("uninstall-resource-changed", path=str(path))
        info = tomb.lstat()
        if ((info.st_dev, info.st_ino) != (item["device"], item["inode"])
                or not stat.S_ISDIR(info.st_mode)
                or ("directoryMode" in item and (info.st_mode != item["directoryMode"]
                    or info.st_uid != item["directoryOwner"]))
                or ("treeDigest" in item and uninstall_tree_digest(tomb) != item["treeDigest"])):
            failed("uninstall-resource-changed", path=str(tomb))
        # A previous process may have stopped immediately after rename.
        sync_directory(path.parent)
        pending["phase"] = "deleting"
        save_journal(UNINSTALL_JOURNAL, journal)
    if pending["phase"] != "deleting":
        failed("unsafe-uninstall-journal")
    if path.exists() or path.is_symlink():
        failed("uninstall-resource-changed", path=str(path))
    if not tomb.exists() and not tomb.is_symlink():
        failed("uninstall-removal-unverified", path=str(tomb))
    check_uninstall_tomb(item, tomb, mounts)
    shutil.rmtree(tomb)
    sync_directory(tomb.parent)
    complete_uninstall_resource(item, journal)


def remove_uninstall_file(item, journal, mounts):
    path = Path(item["path"])
    info = uninstall_resource_info(item, mounts)
    if info is None:
        failed("uninstall-removal-unverified", path=str(path))
    if item["kind"] == "empty directory":
        path.rmdir()
    else:
        path.unlink()
    sync_directory(path.parent)
    complete_uninstall_resource(item, journal)


def uninstall_workspace_check(plan):
    """Check the database using the retained configuration and release."""
    state = plan.get("activeStatePath")
    if plan.get("workspaceCheck") and not state:
        failed("active-state-directory-confirmation-required")
    if plan.get("installWorkspaceCheck"):
        check = plan["installWorkspaceCheck"]
        release = install_uninstall_release(check)
        require_install_uninstall_workspaces(release, check["phase"], state)
    elif plan.get("workspaceCheck"):
        require_install_uninstall_workspaces(ROOT, "installed", state)


def uninstall(args):
    """Stop services before removing the confirmed inventory; resume from a root-only journal."""
    journal = None
    if UNINSTALL_JOURNAL.exists() or UNINSTALL_JOURNAL.is_symlink():
        info = UNINSTALL_JOURNAL.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            failed("unsafe-uninstall-journal")
        try:
            journal = json.loads(UNINSTALL_JOURNAL.read_text())
            if (journal.get("version") != 6 or journal["phase"] not in ("stopping", "removing", "finalizing", "account")
                    or not isinstance(journal["plan"]["resources"], list)):
                failed("unsafe-uninstall-journal")
        except (ValueError, KeyError, TypeError):
            failed("unsafe-uninstall-journal")
    plan = journal["plan"] if journal else uninstall_plan(args)
    digest = uninstall_digest(plan)
    if not args.confirm:
        return {"preview": plan, "digest": digest, "interrupted": bool(journal), "confirmationRequired": True}
    if (not isinstance(args.confirm, str) or not re.fullmatch(r"[0-9a-f]{64}", args.confirm)
            or not secrets.compare_digest(args.confirm, digest)):
        failed("uninstall-preview-changed-run-preview")
    check_uninstall_switch_link(plan)
    progress("Permanent removal preview: " + json.dumps(plan, sort_keys=True))
    if not journal:
        journal = {"version": 6, "phase": "stopping", "plan": plan, "completed": []}
        save_journal(UNINSTALL_JOURNAL, journal)
    mounts = uninstall_mounts()
    check_uninstall_completion(plan, journal, mounts)
    if journal["phase"] == "account" and len(journal["completed"]) != len(plan["resources"]):
        failed("unsafe-uninstall-journal")
    if journal["phase"] in ("stopping", "removing"):
        # Check unit files before asking systemd to stop them, as a changed
        # unit could have different stop commands.
        for item in plan["resources"]:
            if (item["path"] not in journal["completed"]
                    and journal.get("deletion", {}).get("path") != item["path"]):
                info = uninstall_resource_info(item, mounts)
                if item["kind"] == "state" and info is not None:
                    check_uninstall_state_workspaces(Path(item["path"]))
    if journal["phase"] in ("stopping", "removing"):
        stop_uninstall_units(plan)
        uninstall_workspace_check(plan)
        if journal["phase"] == "stopping":
            journal["phase"] = "removing"
            save_journal(UNINSTALL_JOURNAL, journal)
    # Keep the configuration and executable releases available until all
    # state has been removed. A crash can occur after any individual unlink.
    deferred = {"configuration", "release", "helper", "link"}
    if journal["phase"] == "removing":
        # Check shared state before deleting configuration or keys on resume.
        for item in plan["resources"]:
            if item["kind"] == "state":
                path = Path(item["path"])
                pending = journal.get("deletion")
                if pending and pending["path"] == str(path):
                    tomb = uninstall_deletion_tomb(path, pending)
                    if tomb.exists() or tomb.is_symlink():
                        check_uninstall_tomb(item, tomb, mounts)
                if path.is_dir():
                    check_uninstall_state_workspaces(path)
        for item in plan["resources"]:
            if item["kind"] in deferred or item["path"] in journal["completed"]:
                continue
            if item["kind"] == "state":
                verify_uninstall_units_stopped(plan)
            path = Path(item["path"])
            if (journal.get("deletion", {}).get("path") == str(path)
                    or (path.is_dir() and not path.is_symlink())) and item["kind"] != "empty directory":
                remove_uninstall_directory(item, journal, mounts)
                continue
            remove_uninstall_file(item, journal, mounts)
        systemctl("daemon-reload")
        journal["phase"] = "finalizing"
        save_journal(UNINSTALL_JOURNAL, journal)
    if journal["phase"] == "finalizing":
        # No units or state may remain in this phase. Verify stopped units
        # without issuing another stop after configuration has been removed.
        for item in plan["resources"]:
            if item["kind"] not in deferred and (Path(item["path"]).exists()
                    or Path(item["path"]).is_symlink()):
                failed("uninstall-resource-changed", path=item["path"])
            if item["kind"] in deferred and journal.get("deletion", {}).get("path") != item["path"]:
                uninstall_resource_info(item, uninstall_mounts())
        stop_uninstall_units(plan)
        if CONFIG.exists() or CONFIG.is_symlink():
            uninstall_workspace_check(plan)
        # Configuration is removed first, while the executable still exists.
        # After that point only non-state resources remain on interruption.
        remaining = [item for item in plan["resources"] if item["kind"] in deferred]
        remaining.sort(key=lambda item: Path(item["path"]) != CONFIG)
        for item in remaining:
            path = Path(item["path"])
            if item["path"] in journal["completed"]:
                continue
            if path == CONFIG:
                verify_uninstall_units_stopped(plan)
            if (journal.get("deletion", {}).get("path") == str(path)
                    or (path.is_dir() and not path.is_symlink())):
                remove_uninstall_directory(item, journal, mounts=uninstall_mounts())
            else:
                remove_uninstall_file(item, journal, uninstall_mounts())
        journal["phase"] = "account"
        save_journal(UNINSTALL_JOURNAL, journal)
    if plan["removeAccount"] is not None:
        verify_uninstall_units_stopped(plan)
        import pwd
        try:
            account = pwd.getpwnam("orcheo")
        except KeyError:
            account = None
        if account:
            verify_owned_account(account, plan["removeAccount"])
            run("remove service account", ["userdel", "orcheo"])
    UNINSTALL_JOURNAL.unlink()
    sync_directory(UNINSTALL_JOURNAL.parent)
    return {"removed": True, "preserved": plan["preserved"], "stateUnrecorded": plan["stateUnrecorded"]}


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


def record_installation(source, user, ownership=None):
    install_helper()
    install_cli_entry()
    previous = read_settings()
    data = {"source": str(source), "deployUser": user.pw_name}
    for key in ("state", "accountOwned", "accountIdentity", "profileOwned", "installationId"):
        if key in previous:
            data[key] = previous[key]
    if ownership:
        data.update(ownership)
    SETTINGS.write_text(json.dumps(data) + "\n")


def check_cli_entry():
    """Reserve the standard command name without replacing a custom installation."""
    for parent in (CLI_ENTRY.parent, *CLI_ENTRY.parent.parents):
        info = parent.stat()
        if parent.resolve() != parent or info.st_uid != 0 or info.st_mode & 0o022:
            failed("unsafe-cli-entry-directory")
    if CLI_ENTRY.is_symlink():
        target = Path(os.path.abspath(CLI_ENTRY.parent / os.readlink(CLI_ENTRY)))
        if target == CLI_TARGET:
            return True
    elif not CLI_ENTRY.exists():
        return False
    failed("custom-cli-entry", path=str(CLI_ENTRY))


def install_cli_entry():
    if not CLI_TARGET.is_file() or not os.access(CLI_TARGET, os.X_OK):
        failed("missing-installed-cli")
    if not check_cli_entry():
        # Creating a symlink fails if another process has occupied the path.
        CLI_ENTRY.symlink_to(CLI_TARGET)


def install_helper():
    """Keep privileged code independent of releases fetched by the build user."""
    source = Path(__file__).resolve().parent
    modules = ("deploy.py", "core.py", "defaults.py", "public_url.py", "smtp_setup.py", "profile_store.py")
    if HELPER.exists() or HELPER.is_symlink():
        if not protected_release(HELPER):
            failed("unsafe-deployment-helper")
    # An explicit checkout invocation can refresh the installed helper.
    # Routine upgrades through the installed helper keep its reviewed policy.
    refresh = (checkout_launcher() and HELPER.exists() and any(
        not (HELPER / "orcheo" / name).is_file()
        or (HELPER / "orcheo" / name).read_bytes() != (source / name).read_bytes()
        for name in modules
    ))
    if not HELPER.exists() or refresh:
        # The parent must be controlled by root before creating the snapshot.
        for parent in (HELPER.parent, *HELPER.parent.parents):
            info = parent.stat()
            if parent.resolve() != parent or info.st_uid != 0 or info.st_mode & 0o022:
                failed("unsafe-deployment-helper")
        temp = Path(tempfile.mkdtemp(prefix=".orcheo-helper-", dir=HELPER.parent))
        package = temp / "orcheo"
        package.mkdir()
        package.chmod(0o755)
        (package / "__init__.py").write_text("")
        for name in modules:
            shutil.copyfile(source / name, package / name)
        launcher = temp / "run"
        launcher.write_text(
            "#!/usr/bin/python3 -I\n"
            "import sys\nfrom pathlib import Path\n"
            "sys.dont_write_bytecode = True\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
            "from orcheo.deploy import standalone_main\n"
            "raise SystemExit(standalone_main())\n"
        )
        launcher.chmod(0o755)
        for module in package.iterdir():
            module.chmod(0o644)
        temp.chmod(0o755)
        if not protected_release(temp):
            failed("unsafe-deployment-helper")
        run("verify deployment helper", ["/usr/bin/python3", "-I", temp / "run", "status"])
        previous = None
        if refresh:
            previous = HELPER.with_name(HELPER.name + ".previous-" + secrets.token_hex(8))
            HELPER.rename(previous)
        try:
            temp.rename(HELPER)
        except OSError:
            if previous is not None:
                previous.rename(HELPER)
            raise
    if ENTRY.exists() or ENTRY.is_symlink():
        if ENTRY.is_symlink() and ENTRY.resolve() == HELPER / "run":
            return
        if not ENTRY.is_symlink() or os.readlink(ENTRY) != str(ROOT / "deploy/orcheo-deploy.py"):
            failed("custom-deployment-entry")
    link = ENTRY.with_name("." + ENTRY.name + "-" + secrets.token_hex(8))
    link.symlink_to(HELPER / "run")
    os.replace(link, ENTRY)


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


def require_single_workspace(release, *, operation="upgrade"):
    """The managed upgrade controls the default units only."""
    code = (
        "import json; from orcheo.cli import local_service; "
        "from orcheo.workspaces import all_ids; s=local_service(); "
        "print(json.dumps(all_ids(s.storage)))"
    )
    output = run("list workspaces", service_command(
        [release / ".venv/bin/python", "-c", code], release=release,
    ))
    try:
        ids = json.loads(output)
    except ValueError:
        failed("list workspaces")
    if ids != ["default"]:
        failed(f"shared-workspace-{operation}-requires-manual-coordination")


def check_state_filesystem(release):
    # Check with the staged build and service account before changing history.
    code = """
import os
from orcheo.doctor import Report, check_state_volume
report = Report()
valid = check_state_volume(report, os.environ['ORCHEO_STATE_DIR'])
print("ok" if valid else report.checks[-1].get("code", ""))
"""
    result = run("state-directory-unusable", service_command(
        [release / ".venv/bin/python", "-c", code], release=release,
    ))
    status = result.decode().strip()
    if status != "ok":
        step = {
            "STATE_VOLUME_PERMISSIONS": "state-directory-permissions",
            "STATE_VOLUME_NOT_WRITABLE": "state-directory-not-writable",
            "STATE_VOLUME_UNAVAILABLE": "state-directory-unavailable",
        }.get(status, "state-directory-unusable")
        failed(step)


def stop_background_services():
    group = run("read worker cgroup", [
        SYSTEMCTL, "show", "-p", "ControlGroup", "--value", "orcheo-worker@default",
    ]).decode().strip()
    if group and (not group.startswith("/") or ".." in Path(group).parts):
        failed("read worker cgroup")
    systemctl("stop", "orcheo-beat@default", "orcheo-worker@default")
    if not group:
        return  # systemd has no cgroup for an already stopped worker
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


def pause_for_upgrade():
    state = service_json("workspace", "pause")
    if state.get("data", {}).get("paused") is not True or state["data"].get("verified") is not True:
        failed("workspace-recovery-required")


def check_runtime_for_upgrade():
    progress("Checking runtime compatibility")
    result = service_json("runtime", "check")
    superseded = result.get("data", {}).get("superseded", [])
    if superseded:
        progress("Historical revisions with obsolete policies cannot run: " + ", ".join(superseded))
        progress("Re-point any schedules or webhooks using them to reviewed replacements.")


def continue_upgrade(journal):
    """Continue only the sealed, recorded release. Fail closed at each checkpoint."""
    import pwd

    release = Path(journal["release"])
    marker = release / ".orcheo-deploy-revision"
    if (release.parent != RELEASES or not protected_release(release) or marker.is_symlink()
            or not marker.is_file() or marker.read_text().strip() != journal["revision"]):
        failed("unsafe-upgrade-release")
    check_units(release)
    check_state_filesystem(release)
    # Refusing once the release has switched would strand the upgrade.
    if ROOT.resolve() != release:
        require_single_workspace(release)

    def checkpoint(phase):
        journal["phase"] = phase
        save_journal(UPGRADE_JOURNAL, journal)

    if journal["phase"] == "prepared":
        if ROOT.resolve() != Path(journal["previous"]):
            failed("upgrade-release-mismatch")
        pause_for_upgrade()
        checkpoint("switching")
    if journal["phase"] == "switching":
        if ROOT.resolve() not in (Path(journal["previous"]), release):
            failed("upgrade-release-mismatch")
        stop_background_services()
        systemctl("stop", "orcheo-api@default")
        if ROOT.resolve() != release:
            # Recheck after the API stops so workspace creation cannot race
            # the release switch.
            require_single_workspace(release)
            switch_release(release)
        checkpoint("switched")
    if ROOT.resolve() != release:
        failed("upgrade-release-mismatch")
    if journal["phase"] == "switched":
        # Migration is idempotent; an interrupted attempt may already have started the API.
        systemctl("stop", "orcheo-api@default")
        service_json("migrate")
        systemctl("start", "orcheo-api@default")
        wait_for_api()
        checkpoint("ready")
    # A previous attempt may have resumed just before failing to start services.
    # Pause again and stop background services before repeating checks.
    systemctl("start", "orcheo-api@default")
    wait_for_api()
    pause_for_upgrade()
    stop_background_services()
    check_runtime_for_upgrade()
    service_json("doctor")
    service_json("workspace", "resume")
    systemctl("enable", "--now", "orcheo-worker@default", "orcheo-beat@default")
    for unit in UNITS:
        systemctl("is-active", f"orcheo-{unit}@default")
    record_installation(Path(journal["source"]), pwd.getpwnam(journal["deployUser"]))
    UPGRADE_JOURNAL.unlink()
    sync_directory(UPGRADE_JOURNAL.parent)
    return {"release": journal["revision"], "changed": True, "backup": journal["backup"]}


def execute_locked(args):
    require_ubuntu()
    check_cli_entry()
    pending = upgrade_journal()
    if getattr(args, "resume", False):
        if not pending or args.source or args.deploy_user:
            failed("resume-requires-recorded-upgrade-without-options")
        return continue_upgrade(pending)
    if pending:
        failed("upgrade-in-progress-run-upgrade-resume")
    settings = read_settings()
    installing = args.operation == "install"
    journal = install_journal()
    if journal and not installing:
        failed("installation-in-progress-run-install")
    if installing and not journal and (ROOT.exists() or ROOT.is_symlink() or CONFIG.exists()):
        failed("installation-already-exists")
    if not installing and (not ROOT.is_dir() or not CONFIG.is_file()):
        failed("installation-not-found")
    if journal:
        settings = {"source": journal["source"], "deployUser": journal["deployUser"]}
        if journal["phase"] != "prepared" and not CONFIG.is_file():
            failed("installation-configuration-missing")
    source_arg = args.source or settings.get("source") or discover_source()
    source = Path(source_arg).expanduser().resolve()
    if journal and (str(source) != journal["source"]
                    or (args.deploy_user and args.deploy_user != journal["deployUser"])):
        failed("install-source-mismatch")
    if not (source / ".git").exists():
        failed("locate-git-checkout")
    user = deployment_user(args, settings)
    values = None
    if installing:
        requested_state = absolute_state_path(args.state_dir)
        state = absolute_state_path(journal["state"]) if journal else requested_state
        if journal and args.state_dir != DEFAULT_STATE and requested_state != state:
            failed("install-state-directory-mismatch")
        if state == Path("/"):
            failed("invalid-state-directory")
        ensure_state_parent(state.parent)
        if state.exists() and (not state.is_dir() or (
                (not journal or journal["phase"] == "prepared") and any(state.iterdir()))):
            failed("state-directory-not-empty")
        if state.exists() and not journal:
            info = state.lstat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                failed("unsafe-state-directory")
    # Read the live manager's effective configuration before package installation
    # or release staging. Repeat against the staged units before switching.
    check_units(None)
    if installing and not (journal and CONFIG.exists()):
        if not sys.stdin.isatty():
            failed("interactive-credentials-required")
        url, password = database_credentials(getpass.getpass(
            "PostgreSQL session URL (password optional): "
        ).strip())
        if password is None:
            password = getpass.getpass("Database password: ")
        if not password:
            failed("database-password-required")
        try:
            public_url = (public_origin(args.public_url) if args.public_url else
                          prompt_public_url(f"http://localhost:{DEFAULT_API_PORT}"))
        except ValueError:
            failed("invalid-public-url")
        values = {
            "ORCHEO_DSN": url, "PGPASSWORD": password,
            "ORCHEO_STATE_DIR": str(state), "ORCHEO_PUBLIC_URL": public_url,
            "ORCHEO_PROFILES": str(PROFILES),
            "ORCHEO_PORT": str(DEFAULT_API_PORT),
            "ORCHEO_SHARED_WORKSPACES": "1",
            "ORCHEO_PAYLOAD_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(),
            "ORCHEO_CREDENTIAL_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(),
            "ORCHEO_TOKEN": secrets.token_urlsafe(32),
            "ORCHEO_BROKER_URL": "redis://127.0.0.1:6379/0",
        }
        values.update(prompt_smtp())
        if values.get("ORCHEO_SMTP_HOST"):
            values["ORCHEO_BOOTSTRAP_EMAIL"] = prompt_admin_email()
    if (installing and not journal) or not uv_binary() or not (PG_BIN / "pg_dump").exists():
        prerequisites(installing and not journal)
    if journal:
        revision = journal["revision"]
        release = Path(journal["release"])
        marker = release / ".orcheo-deploy-revision"
        if (not protected_release(release) or marker.is_symlink() or not marker.is_file()
                or marker.read_text().strip() != revision
                or ((ROOT.exists() or ROOT.is_symlink()) and ROOT.resolve() != release)):
            failed("unsafe-install-release")
    else:
        revision = source_revision(source, user)
        release = stage(source, user, revision)
    check_units(release)
    if not installing:
        check_state_filesystem(release)
        require_single_workspace(release)
        workspace_ready()
    if not installing and ROOT.resolve() == release:
        for unit in UNITS:
            systemctl("is-active", f"orcheo-{unit}@default")
        service_json("doctor")
        record_installation(source, user)
        return {"release": revision, "changed": False}
    if installing:
        import pwd
        if not CONFIG.exists() and not values:
            failed("installation-configuration-required")
        if not journal:
            try:
                pwd.getpwnam("orcheo")
                account_intent = None
            except KeyError:
                account_intent = "orcheo-install-" + secrets.token_hex(16)
            journal = {
                "phase": "prepared", "state": str(state), "source": str(source),
                "release": str(release), "revision": revision, "deployUser": user.pw_name,
                "accountOwned": False, "profileOwned": None,
                "accountIntent": account_intent, "profileIntent": "orcheo-install-" + secrets.token_hex(16),
            }
            save_install_journal(journal)
        account = install_service_account(journal)
        save_install_journal(journal)
        sandbox_preflight(account)
        if journal["phase"] == "prepared":
            ensure_supabase_ca(values)
            database_preflight(release, values if not CONFIG.exists() else None)
        if not CONFIG.exists():
            journal["profileOwned"] = initialize_profiles(account.pw_gid, journal.get("profileIntent"))
            save_install_journal(journal)
            write_config(values, account.pw_gid)
        if journal["phase"] == "prepared":
            state.mkdir(mode=0o700, exist_ok=True)
            os.chown(state, account.pw_uid, account.pw_gid)
            os.chmod(state, 0o700)
        check_state_filesystem(release)
        if not ROOT.is_symlink():
            switch_release(release)
        if journal["phase"] == "initializing":
            observed = initialization_state(release)
            if observed == "unknown":
                failed("initialization-outcome-unknown")
            if observed == "ready":
                journal["phase"] = "initialized"
                save_install_journal(journal)
        if journal["phase"] == "prepared" or (
                journal["phase"] == "initializing" and observed == "empty"):
            journal["phase"] = "initializing"
            save_install_journal(journal)
            progress("Initializing the workspace")
            service_json("init", "--actor", "operator")
            journal["phase"] = "initialized"
            save_install_journal(journal)
        service_json("doctor")
        systemctl("enable", "--now", "orcheo-api@default")
        wait_for_api()
        service_json("workspace", "pause")
    else:
        backup_path = backup(release)
        journal = {
            "phase": "prepared", "source": str(source), "deployUser": user.pw_name,
            "release": str(release), "previous": str(ROOT.resolve()),
            "revision": revision, "backup": backup_path,
        }
        save_journal(UPGRADE_JOURNAL, journal)
        return continue_upgrade(journal)
    check_runtime_for_upgrade()
    service_json("doctor")
    service_json("workspace", "resume")
    systemctl("enable", "--now", "orcheo-worker@default", "orcheo-beat@default")
    for unit in UNITS:
        systemctl("is-active", f"orcheo-{unit}@default")
    if installing:
        record_installation(source, user, {"state": str(state), "accountOwned": bool(journal.get("accountOwned")),
                                           "accountIdentity": journal.get("accountIdentity"),
                                           "profileOwned": journal.get("profileOwned"),
                                           "installationId": journal.get("profileIntent") if journal.get("profileOwned") else None})
    else:
        record_installation(source, user)
    if installing:
        INSTALL_JOURNAL.unlink()
        sync_directory(INSTALL_JOURNAL.parent)
    return {"release": revision, "changed": True, **(
        {"backup": backup_path} if not installing else {"nextSteps": [
            f"For local access: ssh -L {DEFAULT_API_PORT}:127.0.0.1:{DEFAULT_API_PORT} USER@HOST, "
            f"then open http://localhost:{DEFAULT_API_PORT}/ui/",
            "For public access: open the configured HTTPS public URL followed by /ui/.",
            "Retrieve ORCHEO_TOKEN from the protected configuration using your privileged "
            "secret management process; enter it in the console sign-in form.",
        ]}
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
    except (EOFError, KeyboardInterrupt):
        result, code = envelope(diagnostics=[{"code": "DEPLOY_FAILED", "step": "setup-cancelled"}], ok=False), 1
    except (OSError, ValueError, KeyError):
        result, code = envelope(diagnostics=[{"code": "DEPLOY_FAILED", "step": "host-operation"}], ok=False), 1
    print(json.dumps(result))
    return code
