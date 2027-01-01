"""Public origin validation and setup prompts for development and production."""

import ipaddress
import sys
from urllib.parse import urlsplit


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def public_origin(url, *, provisional=False):
    """Validate the origin the API is reached at. Plain HTTP is loopback only."""
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username is not None
        or parts.password is not None
        or any(c.isspace() or ord(c) < 32 or c == "\\" for c in url)
        or (parts.port == 0 and not (provisional and is_loopback(parts.hostname)))
    ):
        raise ValueError("ORCHEO_PUBLIC_URL must be an origin such as https://host")
    if parts.scheme == "http" and not is_loopback(parts.hostname):
        raise ValueError("ORCHEO_PUBLIC_URL must use https unless it is loopback")
    return f"{parts.scheme}://{parts.netloc}".lower()


def prompt_public_url(default):
    """Ask for the browser-facing origin, retrying invalid entries."""
    while True:
        print(f"Public URL [{default}]: ", end="", file=sys.stderr, flush=True)
        value = input().strip() or default
        try:
            return public_origin(value)
        except ValueError:
            print("Enter an HTTPS origin or an HTTP loopback origin without a path.", file=sys.stderr)
