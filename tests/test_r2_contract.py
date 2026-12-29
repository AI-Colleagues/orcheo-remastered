"""Synthetic R2 transfer contract checks. No provider or credentials are used."""

import base64
import hashlib

import pytest

from orcheo.core import MAX_BYTES, canonical
from orcheo.remote import decode
from project.checks.r2_contract import (
    MAX_OBJECT,
    MIN_MULTIPART_PART,
    Policy,
    destination,
    dispatch_once,
    prepare,
    public_url,
)

POLICY = Policy("test-bucket", "exports/", "https://assets.example.invalid")


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("size", [0, 1, 1024, MAX_OBJECT])
def test_bounded_binary_round_trip(size):
    data = (bytes(range(256)) * ((size + 255) // 256))[:size]
    message = prepare(POLICY, POLICY.bucket, "exports/object.bin", data, sha(data))
    args = message["params"]["arguments"]
    assert base64.b64decode(args["bodyBase64"], validate=True) == data
    assert args["sha256"] == sha(data)
    assert args["contentType"] == "application/octet-stream"
    assert len(canonical(message)) < MAX_BYTES


def test_transport_limit_excludes_a_minimum_nonfinal_multipart_part():
    assert 4 * ((MIN_MULTIPART_PART + 2) // 3) > MAX_BYTES
    assert decode({"content": [{"type": "image", "data": "AA=="}]}) is None
    assert decode({"structuredContent": {"key": "x"}}) == {"key": "x"}


def test_size_and_hash_fail_before_dispatch():
    calls = []
    for data, expected in [(b"x" * (MAX_OBJECT + 1), "x"), (b"x", "0" * 64),
                           (b"x", "é" * 64)]:
        with pytest.raises(ValueError):
            dispatch_once(POLICY, POLICY.bucket, "exports/x", data, expected, calls.append)
    assert calls == []


@pytest.mark.parametrize("bucket,key", [
    ("other", "exports/x"), (POLICY.bucket, "exports-other/x"),
    (POLICY.bucket, "exports/../x"), (POLICY.bucket, "exports/./x"),
    (POLICY.bucket, "exports//x"), (POLICY.bucket, "exports/%2e%2e/x"),
    (POLICY.bucket, "exports/a\\b"), (POLICY.bucket, "exports/x?y"),
    (POLICY.bucket, "exports/x#y"), (POLICY.bucket, "exports/x\n"),
    (POLICY.bucket, "https://evil.example/x"), (POLICY.bucket, "exports/" + "x" * 1024),
])
def test_rejected_destinations_never_dispatch(bucket, key):
    calls = []
    with pytest.raises(ValueError):
        dispatch_once(POLICY, bucket, key, b"x", sha(b"x"), calls.append)
    assert calls == []


def test_public_url_uses_only_configured_origin_and_encodes_key():
    assert public_url(POLICY, POLICY.bucket, "exports/café 1.txt") == (
        "https://assets.example.invalid/exports/caf%C3%A9%201.txt"
    )
    assert public_url(Policy(POLICY.bucket, "exports/"), POLICY.bucket, "exports/x") is None
    for origin in ["http://assets.example.invalid", "https://user@assets.example.invalid",
                   "https://assets.example.invalid/path", "https://assets.example.invalid?x=1",
                   "https://assets.example.invalid:444", "https://127.0.0.1",
                   "https://127.1", "https://0x7f.0x0.0x0.0x1", "https://example.0x",
                   "https://" + "a" * 64 + ".example.invalid",
                   "https://assets.example.invalid\n"]:
        with pytest.raises(ValueError):
            public_url(Policy(POLICY.bucket, "exports/", origin), POLICY.bucket, "exports/x")


@pytest.mark.parametrize("fault", ["lost", "error", "wrong-key", "wrong-size"])
def test_dispatched_write_is_unknown_and_never_retried(fault):
    calls = []

    def send(message):
        calls.append(message)
        if fault == "lost":
            raise TimeoutError("synthetic transport loss")
        return {"success": fault != "error", "result": {
            "key": "other" if fault == "wrong-key" else "exports/x",
            "size": "2" if fault == "wrong-size" else "1",
        }}

    assert dispatch_once(POLICY, POLICY.bucket, "exports/x", b"x", sha(b"x"), send) == {
        "state": "unknown"
    }
    assert len(calls) == 1


def test_success_returns_metadata_without_body():
    def send(message):
        return {"success": True, "result": {"key": "exports/x", "size": "1"}}

    assert dispatch_once(POLICY, POLICY.bucket, "exports/x", b"x", sha(b"x"), send) == {
        "state": "succeeded", "size": 1, "sha256": sha(b"x"),
        "publicUrl": "https://assets.example.invalid/exports/x",
    }
    assert destination(POLICY, POLICY.bucket, "exports/x") == "exports/x"
