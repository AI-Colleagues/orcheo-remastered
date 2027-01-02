"""The design lists every diagnostic code that the source can produce."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Every upper-case string counts as a code, however it is produced, unless it
# is one of these or names an Orcheo environment variable.
CODE = re.compile(r"[A-Z][A-Z0-9_]{2,}[A-Z0-9]")
NOT_CODES = {
    # HTTP methods
    "DELETE", "HEAD", "OPTIONS", "PATCH", "POST",
    # Environment variables given to local servers
    "HOME", "LANG", "PATH", "PLAYWRIGHT_BROWSERS_PATH", "OPENAI_API_KEY",
    "LC_ALL", "PGPASSFILE", "PYTHONDONTWRITEBYTECODE", "SSL_CERT_DIR", "SSL_CERT_FILE",
    "UV_CACHE_DIR",
    # Inference MCP tool error text is reduced to MCP_TOOL_ERROR by Orcheo.
    "INFERENCE_INTERNAL_ERROR", "INVALID_SCHEMA", "PROVIDER_REFUSAL", "PROVIDER_REQUEST_FAILED",
    "PROVIDER_RESPONSE_INCOMPLETE", "PROVIDER_RESPONSE_INVALID",
    # Deployment environment and operating system fields
    "PGPASSWORD", "SSH_AUTH_SOCK", "SUDO_USER", "VERSION_ID",
    # The file Playwright writes beside a browser it has installed
    "INSTALLATION_COMPLETE",
    # Command-line placeholders
    "CRON", "DIGEST", "INPUT_JSON_FILE", "JSON_FILE", "JSON_FILE_OR_DIR", "VARIABLE",
    # Header, SQL, protocol and recipe words
    "DENY", "DESC", "PUBLIC", "S256", "SAMEORIGIN", "START", "UTF8", "XOAUTH2",
    # RFC 5545 recurrence fields and frequencies
    "BYDAY", "BYMONTH", "BYMONTHDAY", "BYSETPOS", "COUNT", "DAILY",
    "FREQ", "INTERVAL", "MONTHLY", "RRULE", "UNTIL", "WEEKLY", "WKST", "YEARLY",
    # GitHub pull request review states
    "APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING",
    # IMAP commands, flags and iCalendar participation values
    "ACCEPTED", "ANSWERED", "AUTH", "AUTHENTICATE", "BEFORE", "COPY", "DECLINED", "EXPUNGE", "FETCH",
    "FLAGGED", "FROM", "HEADER", "INBOX", "MOVE", "REPLY", "SEARCH", "SEEN", "SINCE",
    "STORE", "SUBJECT", "TENTATIVE", "TEXT", "UIDNEXT", "UIDVALIDITY", "UNANSWERED",
    "UNFLAGGED", "UNSEEN", "UIDPLUS", "DTEND", "DTSTART", "LOCATION", "METHOD",
    "ORGANIZER", "STARTTLS", "STATUS", "SUMMARY",
    # What the console shows for a reply without a code
    "UNKNOWN",
}


def source_strings():
    source = ROOT / "src" / "orcheo"
    for path in source.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                yield node.value
    for path in (source / "console").rglob("*.js"):
        # The pinned Mermaid distribution contains its own parser tokens.
        # Its integrity is checked in test_console.py.
        if path.name == "mermaid-11-15-0.js":
            continue
        text = path.read_text(encoding="utf-8")
        yield from re.findall(r"""["'`]([A-Z0-9_]+)["'`]""", text)
    # The console's messages name their codes as object keys.
    messages = (source / "console" / "messages.js").read_text(encoding="utf-8")
    yield from re.findall(r"^\s+([A-Z0-9_]+):", messages, re.M)


def test_the_design_lists_every_diagnostic_code():
    design = (ROOT / "project" / "design.md").read_text(encoding="utf-8")
    section = design.partition("\n## Diagnostic codes\n")[2].partition("\n## ")[0]
    listed = set(re.findall(r"^\| `([A-Z0-9_]+)` \|", section, re.M))
    found = {
        value
        for value in source_strings()
        if CODE.fullmatch(value) and not value.startswith("ORCHEO_")
    }
    missing = sorted(found - NOT_CODES - listed)
    assert not missing, (
        f"Add {missing} to 'Diagnostic codes' in project/design.md, "
        "or to NOT_CODES in this test if they aren't codes."
    )
