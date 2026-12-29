"""Offline reference model for the proposed R2 transfer boundary.

This is a synthetic contract check, not an installed adapter or a network client.
The bucket, prefix and public origin must come from reviewed operator policy.
"""

import base64
import hashlib
import hmac
import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from orcheo.core import MAX_BYTES, canonical

MAX_OBJECT = 1024 * 1024
MIN_MULTIPART_PART = 5 * 1024 * 1024


@dataclass(frozen=True)
class Policy:
    bucket: str
    prefix: str
    public_origin: str | None = None


def destination(policy, bucket, key):
    """Validate a literal key against a trusted, slash-terminated prefix."""
    if (
        bucket != policy.bucket
        or not policy.prefix
        or not policy.prefix.endswith("/")
        or not isinstance(key, str)
        or not key.startswith(policy.prefix)
        or len(key.encode()) > 1024
        or any(c in key for c in "%?#\\")
        or any(ord(c) < 32 or ord(c) == 127 for c in key)
        or any(part in ("", ".", "..") for part in key.split("/"))
    ):
        raise ValueError("destination denied")
    return key


def public_url(policy, bucket, key):
    key = destination(policy, bucket, key)
    if policy.public_origin is None:
        return None
    origin = policy.public_origin
    parsed = urlsplit(origin)
    labels = parsed.netloc.split(".")
    # A configured custom domain must be an HTTPS origin without a path,
    # credentials, port, query or fragment. Provisioning verifies its binding.
    if (
        origin != "https://" + parsed.netloc
        or parsed.scheme != "https"
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", parsed.netloc)
        or "." not in parsed.netloc
        or len(parsed.netloc) > 253
        or any(len(p) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", p)
               for p in labels)
        # Browsers interpret a final numeric or hexadecimal label as an IPv4
        # address, including shorthand forms that ipaddress does not parse.
        or re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", labels[-1])
        or parsed.path or parsed.query or parsed.fragment
    ):
        raise ValueError("public origin denied")
    try:
        ipaddress.ip_address(parsed.netloc)
    except ValueError:
        pass
    else:
        raise ValueError("public origin denied")
    return origin + "/" + "/".join(quote(part, safe="") for part in key.split("/"))


def prepare(policy, bucket, key, data, expected_sha256):
    destination(policy, bucket, key)
    if not isinstance(data, bytes) or len(data) > MAX_OBJECT:
        raise ValueError("object size denied")
    actual = hashlib.sha256(data).hexdigest()
    if (not isinstance(expected_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
            or not hmac.compare_digest(actual, expected_sha256)):
        raise ValueError("hash mismatch")
    # Model the complete JSON-RPC request, including envelope overhead.
    message = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "put_object", "arguments": {
            "bucket": bucket, "key": key, "bodyBase64": base64.b64encode(data).decode(),
            "sha256": actual, "contentType": "application/octet-stream",
        }},
    }
    if len(canonical(message)) > MAX_BYTES:
        raise ValueError("message size denied")
    return message


def dispatch_once(policy, bucket, key, data, expected_sha256, send):
    """A failed send or ambiguous reply remains unknown; never retry here."""
    message = prepare(policy, bucket, key, data, expected_sha256)
    url = public_url(policy, bucket, key)
    try:
        reply = send(message)
        result = reply["result"]
        if (reply.get("success") is not True or result["key"] != key
                or str(result["size"]) != str(len(data))):
            return {"state": "unknown"}
    except Exception:
        return {"state": "unknown"}
    return {"state": "succeeded", "size": len(data), "sha256": expected_sha256,
            "publicUrl": url}
