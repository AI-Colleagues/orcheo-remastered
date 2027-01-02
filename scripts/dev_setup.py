"""Interactive first-run configuration for the local development launcher."""

import base64
import getpass
import os
import secrets
import shlex
import subprocess
import sys
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit


REQUIRED = ("ORCHEO_DSN", "ORCHEO_STATE_DIR", "ORCHEO_PAYLOAD_KEY", "ORCHEO_TOKEN")


def ask(prompt, default):
    value = input(f"{prompt} [{default}]: ").strip()
    return value or default


def database_url(value):
    """Accept a session URL without credentials that should be entered privately."""
    try:
        parts = urlsplit(value)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if (parts.scheme not in ("postgres", "postgresql") or not parts.hostname
                or not parts.username or parts.password is not None or parts.fragment
                or any(k.lower() in ("password", "passfile", "sslpassword") for k in query)
                or (parts.hostname.endswith(".supabase.com") and parts.port == 6543)):
            raise ValueError
        if parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            query["sslmode"] = "verify-full"
        return urlunsplit(parts._replace(query=urlencode(query)))
    except ValueError:
        raise ValueError("Enter a PostgreSQL session URL without a password.") from None


def database_credentials(value):
    """Accept a complete URL and keep its password out of the saved DSN."""
    try:
        parts = urlsplit(value)
        password = None
        if parts.password is not None:
            userinfo, host = parts.netloc.rsplit("@", 1)
            username, encoded = userinfo.split(":", 1)
            password = unquote(encoded, errors="strict")
            if not password or any(c in password for c in "\r\n\0"):
                raise ValueError
            parts = parts._replace(netloc=username + "@" + host)
        return database_url(urlunsplit(parts)), password
    except (ValueError, UnicodeError):
        raise ValueError("Enter a valid PostgreSQL session URL.") from None


def save_settings(path, values):
    """Append new assignments to a private regular file without following links."""
    if any(any(c in value for c in "\r\n\0") for value in values.values()):
        raise ValueError("Environment values cannot contain newlines or NUL characters.")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    if path.is_symlink():
        raise ValueError("The environment file must not be a symbolic link.")
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write("\n# Local development setup\n")
        for key, value in values.items():
            file.write(f"{key}={shlex.quote(value)}\n")
        file.flush()
        os.fsync(file.fileno())


def workspace_status(settings):
    import psycopg
    from orcheo.database import supabase_connection_url

    options = {"connect_timeout": 5}
    dsn = settings["ORCHEO_DSN"]
    if settings.get("PGPASSWORD") and urlsplit(dsn).password is None:
        options["password"] = settings["PGPASSWORD"]
    try:
        with psycopg.connect(supabase_connection_url(dsn), **options) as conn:
            if not conn.execute("SELECT to_regclass('workspaces')").fetchone()[0]:
                return False, False
            row = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM workspaces WHERE workspace_id=%s), "
                "EXISTS(SELECT 1 FROM workspaces)",
                (settings.get("ORCHEO_WORKSPACE", "default"),),
            ).fetchone()
            return bool(row[0]), bool(row[1])
    except psycopg.Error:
        raise ValueError("Could not connect to PostgreSQL. Check the URL and credentials.") from None


def bind_admin_email(settings, email, root):
    """Use the configured operator token to update its own grant safely."""
    code = """
import os, sys
from orcheo.cli import local_service
service = local_service()
token = os.environ['ORCHEO_TOKEN']
actor = service.identify(token)['actor']
service.change_grant(token, actor, None, email=sys.argv[1])
"""
    result = subprocess.run(
        [sys.executable, "-c", code, email], cwd=root, env=settings,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        raise ValueError("Could not update the operator grant. Check the administrator token and workspace history.")


def prepare_environment(settings, env_file, root):
    """Configure missing values and initialize a new workspace with consent."""
    interactive = sys.stdin.isatty()
    missing = [key for key in REQUIRED if not settings.get(key)]
    if missing:
        if not interactive:
            raise ValueError("Missing " + ", ".join(missing) + ". Run interactively to configure them.")
        print("[dev] First-time workspace setup", flush=True)
        added = {}
        if "ORCHEO_DSN" in missing:
            while True:
                try:
                    value = getpass.getpass(
                        "PostgreSQL session URL [postgresql://orcheo@localhost/orcheo_dev]: "
                    ).strip() or "postgresql://orcheo@localhost/orcheo_dev"
                    url, password = database_credentials(value)
                    added["ORCHEO_DSN"] = url
                    if password is not None:
                        added["PGPASSWORD"] = password
                    break
                except ValueError as exc:
                    print(str(exc), file=sys.stderr)
        dsn = added.get("ORCHEO_DSN", settings.get("ORCHEO_DSN", ""))
        has_password = "://" in dsn and urlsplit(dsn).password is not None
        if not added.get("PGPASSWORD") and not settings.get("PGPASSWORD") and not has_password and "://" in dsn:
            password = getpass.getpass("Database password (leave empty for local trust or .pgpass): ")
            if password:
                added["PGPASSWORD"] = password
        if "ORCHEO_STATE_DIR" in missing:
            added["ORCHEO_STATE_DIR"] = ask("State directory", str(root / ".orcheo-dev"))
        exists, has_workspaces = workspace_status({**settings, **added})
        if "ORCHEO_PAYLOAD_KEY" in missing:
            if has_workspaces:
                added["ORCHEO_PAYLOAD_KEY"] = getpass.getpass("Existing payload key: ")
                try:
                    key = base64.urlsafe_b64decode(added["ORCHEO_PAYLOAD_KEY"])
                    if len(key) != 32:
                        raise ValueError
                except (ValueError, TypeError):
                    raise ValueError("A valid existing Fernet payload key is required.") from None
            else:
                added["ORCHEO_PAYLOAD_KEY"] = base64.urlsafe_b64encode(os.urandom(32)).decode()
        if "ORCHEO_TOKEN" in missing:
            if exists:
                added["ORCHEO_TOKEN"] = getpass.getpass("Existing workspace token: ")
                if len(added["ORCHEO_TOKEN"]) < 32 or any(c.isspace() for c in added["ORCHEO_TOKEN"]):
                    raise ValueError("A valid existing workspace token is required.")
            else:
                added["ORCHEO_TOKEN"] = secrets.token_urlsafe(32)
        if not has_workspaces and not settings.get("ORCHEO_CREDENTIAL_KEY"):
            added["ORCHEO_CREDENTIAL_KEY"] = base64.urlsafe_b64encode(os.urandom(32)).decode()
        save_settings(env_file, added)
        settings.update(added)
        print(f"[dev] Configuration saved to {env_file}", flush=True)

    from orcheo.defaults import DEFAULT_API_PORT
    from orcheo.public_url import prompt_public_url, public_origin

    if not settings.get("ORCHEO_PUBLIC_URL") and interactive:
        default = f"http://localhost:{settings.get('ORCHEO_PORT', DEFAULT_API_PORT)}"
        public_url = prompt_public_url(default)
        save_settings(env_file, {"ORCHEO_PUBLIC_URL": public_url})
        settings["ORCHEO_PUBLIC_URL"] = public_url
        print(f"[dev] Public URL saved to {env_file}", flush=True)
    elif settings.get("ORCHEO_PUBLIC_URL"):
        public_origin(settings["ORCHEO_PUBLIC_URL"])

    exists, _ = workspace_status(settings)
    if not exists:
        if not interactive:
            raise ValueError("Workspace is not initialized. Run interactively to initialize it.")
        answer = input("Initialize the development workspace and migrate the database? [Y/n]: ")
        if answer.strip().lower() not in ("", "y", "yes"):
            raise ValueError("Workspace initialization cancelled.")
    smtp_host = settings.get("ORCHEO_SMTP_HOST")
    smtp_credentials_complete = bool(
        settings.get("ORCHEO_SMTP_USERNAME") and settings.get("ORCHEO_SMTP_PASSWORD")
    )
    if interactive and (not smtp_host or not smtp_credentials_complete):
        from orcheo.smtp_setup import prompt_admin_email, prompt_smtp

        smtp = prompt_smtp(settings)
        if smtp:
            if exists and not smtp_host:
                # The console switches to email sign-in when SMTP is enabled.
                # Bind the operator's address before enabling it.
                bind_admin_email(settings, prompt_admin_email(), root)
            save_settings(env_file, smtp)
            settings.update(smtp)
            print(f"[dev] SMTP settings saved to {env_file}", flush=True)
    if not exists:
        admin_email = settings.get("ORCHEO_BOOTSTRAP_EMAIL")
        if settings.get("ORCHEO_SMTP_HOST") and not admin_email:
            from orcheo.smtp_setup import prompt_admin_email

            admin_email = prompt_admin_email()
        command = [sys.executable, "-m", "orcheo.cli", "init", "--actor", "operator"]
        if admin_email:
            command.extend(["--email", admin_email])
        result = subprocess.run(
            command,
            cwd=root, env=settings, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if result.returncode:
            raise ValueError("Workspace initialization failed. Check database permissions and state directory access.")
        print("[dev] Workspace initialized", flush=True)
