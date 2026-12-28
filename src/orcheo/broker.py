"""Broker configuration validation, independent of Celery initialization."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass(frozen=True)
class BrokerSettings:
    url: str = field(repr=False)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        url = env.get("ORCHEO_BROKER_URL", "redis://127.0.0.1:6379/0")
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme in ("redis", "rediss")
                and parsed.hostname is not None
                and parsed.port != 0
                and not parsed.query and not parsed.fragment
                and (not parsed.path or parsed.path[1:].isdigit())
            )
        except (ValueError, TypeError):
            valid = False
        if not valid:
            # Do not echo a URL that may contain a password.
            raise ValueError("ORCHEO_BROKER_URL must be a Redis or TLS Redis URL")
        return cls(url)
