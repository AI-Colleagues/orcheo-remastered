"""Load newly added host profiles without changing profiles already in use."""

import os
import shlex
import tomllib
from pathlib import Path

from .core import Diagnostic, parse_json


def toml_value(value):
    """Encode the JSON-shaped values used in a host profile as TOML."""
    import json

    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if type(value) in (int, float):
        return json.dumps(value, allow_nan=False)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(toml_value(k) + " = " + toml_value(v)
                                  for k, v in value.items()) + " }"
    raise Diagnostic("INVALID_CONFIG")


def profiles_toml(profiles):
    """Render profiles without changing their values during a format migration."""
    if not isinstance(profiles, dict):
        raise Diagnostic("INVALID_CONFIG")
    lines = ["[profiles]\n"]
    for name, profile in profiles.items():
        if not isinstance(name, str) or not isinstance(profile, dict):
            raise Diagnostic("INVALID_CONFIG")
        lines.append("\n[profiles." + toml_value(name) + "]\n")
        lines.extend(toml_value(key) + " = " + toml_value(value) + "\n"
                     for key, value in profile.items())
    result = "".join(lines)
    if tomllib.loads(result)["profiles"] != profiles:
        raise Diagnostic("INVALID_CONFIG")
    return result


def read_profiles(path):
    try:
        data = Path(path).read_bytes()
        config = tomllib.loads(data.decode()) if str(path).endswith(".toml") else parse_json(data)
        profiles = config.get("profiles", {})
        if not isinstance(profiles, dict):
            raise ValueError
        return profiles
    except (OSError, ValueError, UnicodeError, AttributeError):
        raise Diagnostic("INVALID_CONFIG") from None


class ProfileStore(dict):
    """Keep the startup snapshot; admit new names from the trusted host file.

    Changes to an existing profile still require a service restart. In
    particular, a file edit cannot change a running worker's launch command.
    """

    def __init__(self, path, profiles):
        super().__init__(profiles)
        self.path = path

    def get(self, name, default=None):
        if not isinstance(name, str):
            return default
        if name not in self:
            profile = read_profiles(self.path).get(name)
            if profile is not None:
                self.setdefault(name, profile)
        return super().get(name, default)



def development_profile_path():
    """Return the checkout's existing development registry, when available."""
    path = Path(__file__).resolve().parents[2] / ".orcheo-dev" / "profiles.toml"
    return str(path) if path.is_file() else None

def configure_registration_environment():
    """Find the development registry and load only CLI connection settings."""
    if os.environ.get("ORCHEO_PROFILES"):
        return
    candidates = [Path.cwd() / ".orcheo-dev", Path(__file__).resolve().parents[2] / ".orcheo-dev"]
    directory = next((p for p in candidates if (p / "profiles.toml").is_file()), None)
    if directory:
        env_file = directory.parent / ".env"
        if env_file.is_file():
            allowed = {"ORCHEO_TOKEN", "ORCHEO_URL", "ORCHEO_PORT", "ORCHEO_WORKSPACE",
                       "ORCHEO_SHARED_WORKSPACES", "ORCHEO_PROFILES"}
            for line in env_file.read_text().splitlines():
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].lstrip()
                key, sep, value = line.partition("=")
                key = key.strip()
                if sep and key in allowed and key not in os.environ:
                    parts = shlex.split(value, comments=True, posix=True)
                    if len(parts) > 1:
                        raise Diagnostic("INVALID_CONFIG")
                    os.environ[key] = parts[0] if parts else ""
        if not os.environ.get("ORCHEO_PROFILES"):
            os.environ["ORCHEO_PROFILES"] = str(directory / "profiles.toml")
        os.environ.setdefault("ORCHEO_SHARED_WORKSPACES", "1")
    if not os.environ.get("ORCHEO_PROFILES"):
        production = Path("/etc/orcheo/profiles.toml")
        if production.is_file():
            os.environ["ORCHEO_PROFILES"] = str(production)
