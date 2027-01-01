"""Interactive SMTP settings shared by the install and development wizards.

This module uses only the standard library so the production bootstrap can
run before Orcheo's dependencies are installed.
"""

import getpass
from email.utils import parseaddr
import re
import sys


def ask(label, default=""):
    suffix = f" [{default}]" if default else ""
    print(f"{label}{suffix}: ", end="", file=sys.stderr, flush=True)
    return input().strip() or default


def prompt_smtp(current=None):
    """Return environment settings, or an empty mapping when skipped."""
    current = current or {}
    answer = ask("Configure SMTP for email sign-in? [y/N]").lower()
    if answer not in ("y", "yes"):
        return {}
    while True:
        host = ask("SMTP host", current.get("ORCHEO_SMTP_HOST", ""))
        if host and not any(c.isspace() or c in "/\0" for c in host):
            break
        print("Enter an SMTP hostname.", file=sys.stderr)
    while True:
        tls = ask("SMTP TLS mode (starttls, ssl, none)",
                  current.get("ORCHEO_SMTP_TLS") or "starttls").lower()
        if tls in ("starttls", "ssl", "none"):
            break
        print("Choose starttls, ssl or none.", file=sys.stderr)
    if tls == "none":
        print("Warning: SMTP traffic and credentials will be unencrypted.", file=sys.stderr)
    default_port = current.get("ORCHEO_SMTP_PORT") or {"starttls": "587", "ssl": "465", "none": "25"}[tls]
    while True:
        port = ask("SMTP port", default_port)
        if re.fullmatch(r"[0-9]{1,5}", port) and 0 < int(port) < 65536:
            break
        print("Enter a port from 1 to 65535.", file=sys.stderr)
    while True:
        sender = ask("SMTP sender address", current.get("ORCHEO_SMTP_FROM", ""))
        address = parseaddr(sender)[1]
        if (not any(c in sender for c in "\r\n\0")
                and re.fullmatch(r"[^@\s]+@[^@\s]+", address)):
            break
        print("Enter a sender email address, optionally with a display name.", file=sys.stderr)
    previous_user = current.get("ORCHEO_SMTP_USERNAME", "")
    username = ask("SMTP username (leave empty for no authentication; - clears it)", previous_user)
    if username == "-":
        username = ""
    while True:
        existing = current.get("ORCHEO_SMTP_PASSWORD", "") if username and username == previous_user else ""
        if existing:
            prompt = "SMTP password (leave empty to keep existing): "
        elif username:
            prompt = "SMTP password: "
        else:
            prompt = "SMTP password (leave empty for no authentication): "
        password = getpass.getpass(prompt) or existing
        if any(c in password for c in "\r\n\0"):
            print("Enter a password without line breaks.", file=sys.stderr)
            continue
        if password and not username:
            username = ask("SMTP username for this password")
            if not username:
                print("A username is required to use an SMTP password.", file=sys.stderr)
                continue
        if username and not password:
            print("Enter a password or clear the username to use an anonymous relay.", file=sys.stderr)
            username = ask("SMTP username (enter - for no authentication)", username)
            if username == "-":
                username = ""
            continue
        break
    if any(c in username for c in "\r\n\0"):
        raise ValueError("SMTP username cannot contain line breaks.")
    return {
        "ORCHEO_SMTP_HOST": host, "ORCHEO_SMTP_PORT": port, "ORCHEO_SMTP_TLS": tls,
        "ORCHEO_SMTP_FROM": sender, "ORCHEO_SMTP_USERNAME": username,
        "ORCHEO_SMTP_PASSWORD": password,
    }


def prompt_admin_email():
    """The bootstrap administrator needs an email to use console sign-in."""
    while True:
        address = ask("Administrator email for console sign-in").lower()
        if len(address) <= 254 and re.fullmatch(
            r"[^@\s]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", address
        ):
            return address
        print("Enter a valid administrator email address.", file=sys.stderr)
