"""Load newly added host profiles without changing profiles already in use."""

import tomllib
from pathlib import Path

from .core import Diagnostic, parse_json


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
