"""Load newly added host profiles without changing profiles already in use."""

import os
import shlex
import stat
import tempfile
import tomllib
from pathlib import Path

from .core import Diagnostic, parse_json

SYSTEM_PROFILE_DIRECTORY = Path("/etc/orcheo")
SYSTEM_PROFILE_PATH = SYSTEM_PROFILE_DIRECTORY / "profiles.toml"


def existing_profile_path(directory):
    """Prefer the canonical TOML registry, then the legacy JSON registry."""
    for name in ("profiles.toml", "profiles.json"):
        path = Path(directory) / name
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            continue
        except PermissionError:
            raise Diagnostic("INVALID_CONFIG", hint="Check access to the profile registry directory.") from None
        if not stat.S_ISREG(mode):
            raise Diagnostic("INVALID_CONFIG", hint="The profile registry must be a regular file.")
        return str(path)
    return None


def configured_profile_path(env=None, *, development=False):
    """Resolve an explicit path, then the selected development or system registry."""
    env = os.environ if env is None else env
    if "ORCHEO_PROFILES" in env:
        return env["ORCHEO_PROFILES"]
    if development:
        path = development_profile_path()
        if path:
            return path
    return existing_profile_path(SYSTEM_PROFILE_DIRECTORY)


def require_profile_path(*, development=False):
    path = configured_profile_path(development=development)
    if not path:
        raise Diagnostic("INVALID_CONFIG", hint="Set ORCHEO_PROFILES to the service's profile registry.")
    return path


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


def registry_toml(config):
    """Convert a JSON registry without discarding other top-level settings."""
    if not isinstance(config, dict) or not isinstance(config.get("profiles"), dict):
        raise Diagnostic("INVALID_CONFIG")
    extra = "".join(toml_value(k) + " = " + toml_value(v) + "\n"
                    for k, v in config.items() if k != "profiles")
    result = extra + profiles_toml(config["profiles"])
    if tomllib.loads(result) != config:
        raise Diagnostic("INVALID_CONFIG")
    return result


def registry_profiles(config, *, toml=False):
    """Validate the common registry structure before reading or copying it."""
    if toml and config == {}:
        return {}
    if not isinstance(config, dict) or not isinstance(config.get("profiles"), dict):
        raise Diagnostic("INVALID_CONFIG")
    profiles = config["profiles"]
    if not all(isinstance(profile, dict) for profile in profiles.values()):
        raise Diagnostic("INVALID_CONFIG")
    return profiles


def read_profiles(path):
    try:
        data = Path(path).read_bytes()
        is_toml = str(path).endswith(".toml")
        config = tomllib.loads(data.decode()) if is_toml else parse_json(data)
        return registry_profiles(config, toml=is_toml)
    except PermissionError:
        raise Diagnostic("INVALID_CONFIG", hint="Check read access to ORCHEO_PROFILES and its directory.") from None
    except (OSError, ValueError, UnicodeError, AttributeError, KeyError, TypeError):
        raise Diagnostic("INVALID_CONFIG") from None


def migrate_profiles(source, destination):
    """Create a TOML copy without modifying the source or replacing a destination."""
    source, destination = Path(source), Path(destination)
    if source.suffix not in (".json", ".toml") or destination.suffix != ".toml":
        raise Diagnostic("INVALID_CONFIG", hint="Use a JSON or TOML source and a new TOML destination.")
    temporary = None
    try:
        if source.is_symlink() or not source.is_file():
            raise Diagnostic("INVALID_CONFIG", hint="Choose a regular profile registry as the source.")
        raw = source.read_bytes()
        config = tomllib.loads(raw.decode()) if source.suffix == ".toml" else parse_json(raw)
        registry_profiles(config, toml=source.suffix == ".toml")
        if source.suffix == ".toml":
            data = raw
        else:
            # Retain any additional top-level settings as well as profile values.
            data = registry_toml(config).encode()
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as out:
            temporary = out.name
            os.fchmod(out.fileno(), 0o600)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.link(temporary, destination)
    except FileExistsError:
        raise Diagnostic("INVALID_CONFIG", hint="The destination already exists; choose a new path.") from None
    except PermissionError:
        raise Diagnostic("INVALID_CONFIG", hint="Check read access to the source and write access to the destination directory.") from None
    except (OSError, ValueError, UnicodeError, TypeError):
        raise Diagnostic("INVALID_CONFIG", hint="Check the registry format and destination directory.") from None
    finally:
        if temporary:
            os.unlink(temporary)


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
    """Prefer the current checkout, then the checkout containing the module."""
    for root in (Path.cwd(), Path(__file__).resolve().parents[2]):
        path = existing_profile_path(root / ".orcheo-dev")
        if path:
            return path
    return None

def configure_registration_environment(development_root=None):
    """Select the service registry; inspect a checkout only when explicitly selected."""
    if os.environ.get("ORCHEO_PROFILES"):
        return
    registry = (existing_profile_path(development_root / ".orcheo-dev")
                if development_root else None)
    if registry:
        directory = Path(registry).parent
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
        from urllib.parse import urlsplit

        url = os.environ.get("ORCHEO_URL")
        local = not url or urlsplit(url).hostname in ("localhost", "127.0.0.1", "::1")
        if local and not os.environ.get("ORCHEO_PROFILES"):
            os.environ["ORCHEO_PROFILES"] = registry
        if local:
            os.environ.setdefault("ORCHEO_SHARED_WORKSPACES", "1")
    if not os.environ.get("ORCHEO_PROFILES"):
        production = configured_profile_path()
        if production:
            os.environ["ORCHEO_PROFILES"] = production
