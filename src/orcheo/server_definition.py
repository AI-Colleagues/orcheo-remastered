"""Read a server-owned, versioned registration definition beside an executable."""

from pathlib import Path
import re
import tomllib

from .core import Diagnostic

ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


def invalid(reason):
    raise Diagnostic("SERVER_REGISTRATION_INVALID", reason=reason)


def locate(command):
    """Check the executable directory, then the root of a .venv installation."""
    parent = Path(command[0]).parent
    candidates = [parent / "orcheo-server.toml"]
    if parent.name == "bin" and parent.parent.name == ".venv":
        candidates.append(parent.parent.parent / "orcheo-server.toml")
    found = [p for p in candidates if p.is_file()]
    if len(found) > 1:
        invalid("Multiple server definitions found; keep one beside the executable or at the project root")
    return found[0] if found else None


def load(path, *, contents=None):
    try:
        data = tomllib.loads(contents.decode("utf-8") if contents is not None
                             else path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        invalid("Cannot read or parse orcheo-server.toml")
    if set(data) - {"version", "name", "server", "install", "secrets", "build", "sandbox", "verification"}:
        invalid("Unknown server definition field")
    if type(data.get("version")) is not int or data["version"] != 1:
        invalid("Unsupported server definition version")
    if "name" in data and (not isinstance(data["name"], str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", data["name"])):
        invalid("Invalid server definition name")

    def relative(value):
        if not isinstance(value, str) or not value:
            invalid("Definition paths must be nonempty strings")
        return str((path.parent / value).absolute())

    def argv(value, label, *, project_path=False):
        if not isinstance(value, list) or not value or not all(isinstance(p, str) and p for p in value):
            invalid(f"Invalid {label} command")
        executable = value[0]
        if project_path or "/" in executable:
            executable = relative(executable)
        return [executable, *value[1:]]

    server, install = data.get("server", {}), data.get("install", {})
    if not isinstance(server, dict) or set(server) - {"command"}:
        invalid("Invalid server command definition")
    if not isinstance(install, dict) or set(install) - {"command"}:
        invalid("Invalid installation definition")
    if "command" in server:
        server["command"] = argv(server["command"], "server", project_path=True)
    if "command" in install:
        install["command"] = argv(install["command"], "installation")

    secrets = data.get("secrets", [])
    if not isinstance(secrets, list):
        invalid("Definition secrets must be an array of tables")
    seen = set()
    for secret in secrets:
        if not isinstance(secret, dict) or set(secret) - {"env", "description", "required"}:
            invalid("Invalid secret definition")
        env = secret.get("env")
        if (not isinstance(env, str) or not ENV_NAME.fullmatch(env) or env in seen
                or not isinstance(secret.get("description", ""), str)
                or type(secret.get("required", True)) is not bool):
            invalid("Invalid or duplicate secret environment variable")
        seen.add(env)
    build, sandbox, verification = (data.get(key, {}) for key in ("build", "sandbox", "verification"))
    if (not isinstance(build, dict) or set(build) - {"artifacts"}
            or not isinstance(sandbox, dict) or set(sandbox) - {"network", "read_only_paths"}
            or not isinstance(verification, dict) or set(verification) - {"command", "review"}):
        invalid("Invalid build, sandbox or verification definition")
    if type(sandbox.get("network", False)) is not bool:
        invalid("Sandbox network must be a boolean")
    for section, key in ((build, "artifacts"), (sandbox, "read_only_paths")):
        if not isinstance(section.get(key, []), list):
            invalid("Definition paths must be an array")
        section[key] = [relative(p) for p in section.get(key, [])]
    command = verification.get("command")
    if command is not None:
        if not isinstance(command, list) or not command or not all(isinstance(p, str) and p for p in command):
            invalid("Invalid verification command")
        verification["command"] = [relative(command[0]), *command[1:]]
    if "review" in verification:
        verification["review"] = relative(verification["review"])
    return {"server": server, "install": install, "secrets": secrets,
            "build": build, "sandbox": sandbox, "verification": verification}
