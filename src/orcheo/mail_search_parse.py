"""Deadline-isolated decoding for bounded IMAP search sections.

Only summaries cross the process boundary. Input and output use pipes so mail
content never appears in command arguments or diagnostic output.
"""
from __future__ import annotations

import json
import struct
import sys
from email import policy
from email.parser import BytesParser


def parse_section(raw, full):
    # Reject common forms of header and MIME amplification before invoking the
    # email package. Count across the entire section, including nested parts.
    # The parent also enforces a deadline for other pathological inputs.
    if raw.count(b"=?") > 256 or raw.lower().count(b"content-type:") > 128:
        raise ValueError("Complex mail section")
    message = BytesParser(policy=policy.default).parsebytes(raw)
    summary = {"subject": str(message.get("Subject", ""))[:1000],
               "from": str(message.get("From", ""))[:1000],
               "to": str(message.get("To", ""))[:2000],
               "date": str(message.get("Date", ""))[:200],
               "internetMessageId": str(message.get("Message-ID", ""))[:1000]}
    attachment = full and any(
        not part.is_multipart() and
        (part.get_content_disposition() == "attachment" or part.get_filename())
        for part in message.walk()
    )
    return {"summary": summary, "hasAttachment": bool(attachment)}


def main():
    stream = sys.stdin.buffer
    results = []
    while prefix := stream.read(4):
        if len(prefix) != 4 or len(results) >= 8:
            raise ValueError("Invalid section frame")
        size = struct.unpack("!I", prefix)[0]
        if size > 4_000_000:
            raise ValueError("Invalid section size")
        raw = stream.read(size)
        if len(raw) != size:
            raise ValueError("Incomplete section")
        try:
            results.append(parse_section(raw, sys.argv[1] == "full"))
        except Exception:
            results.append(None)  # Keep the failed UID eligible for a later page.
    sys.stdout.write(json.dumps(results))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Never include message content in errors returned to the parent.
        sys.exit(1)
