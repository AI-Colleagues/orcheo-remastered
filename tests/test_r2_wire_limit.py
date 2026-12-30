"""Bound the Cloudflare endpoint-mode HTTP envelope with synthetic messages."""

import base64
import io
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from orcheo.core import MAX_BYTES, Diagnostic, canonical
from orcheo.remote import Exchange, HTTPSession, R2_WIRE_BYTES, wire_limit


CLOUDFLARE = "https://mcp.cloudflare.com/mcp?codemode=false"
ORDINARY = "https://mcp.example.invalid/mcp"


class Reply(io.BytesIO):
    def __init__(self, data, kind):
        super().__init__(data)
        self.kind = kind

    def getheader(self, name):
        assert name == "Content-Type"
        return self.kind


def messages(url, data, kind="application/json"):
    exchange = Exchange(SimpleNamespace(parts=urlsplit(url)), None)
    exchange.response = Reply(data, kind)
    return list(exchange.messages())


def send(url, message):
    session = SimpleNamespace(
        parts=urlsplit(url), answered="/mcp", validate_header=lambda *args: None,
        headers=lambda *args: {},
    )
    sent = []
    conn = SimpleNamespace(request=lambda *args: sent.append(args))
    HTTPSession.send(session, conn, "POST", message, None)
    return sent[0][2]


@pytest.mark.parametrize("url", [
    "https://mcp.cloudflare.com/mcp",
    "https://mcp.cloudflare.com/mcp?codemode=true",
    "https://mcp.cloudflare.com/mcp?codemode=false&extra=true",
    "https://mcp.cloudflare.com.evil.invalid/mcp?codemode=false",
    "https://mcp.cloudflare.com:444/mcp?codemode=false",
    "https://mcp.cloudflare.com/other?codemode=false",
    ORDINARY,
])
def test_other_endpoints_keep_default_limit(url):
    assert wire_limit(urlsplit(url)) == MAX_BYTES


def test_endpoint_mode_carries_five_mib_base64_on_wire():
    body = base64.b64encode(b"x" * (5 * 1024 * 1024)).decode()
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "put_object", "arguments": {"bodyBase64": body}}}
    encoded = send(CLOUDFLARE, request)
    assert MAX_BYTES < len(encoded) < R2_WIRE_BYTES
    assert messages(CLOUDFLARE, encoded) == [request]
    with pytest.raises(Diagnostic, match="PAYLOAD_LIMIT"):
        send(ORDINARY, request)
    with pytest.raises(Diagnostic, match="PAYLOAD_LIMIT"):
        messages(ORDINARY, encoded)


def test_json_and_request_exact_wire_boundary():
    overhead = len(canonical({"x": ""}))
    value = {"x": "a" * (R2_WIRE_BYTES - overhead)}
    encoded = send(CLOUDFLARE, value)
    assert len(encoded) == R2_WIRE_BYTES
    assert messages(CLOUDFLARE, encoded) == [value]
    with pytest.raises(Diagnostic, match="PAYLOAD_LIMIT"):
        send(CLOUDFLARE, {"x": value["x"] + "a"})
    with pytest.raises(Diagnostic, match="PAYLOAD_LIMIT"):
        messages(CLOUDFLARE, encoded + b" ")


def test_sse_budget_counts_framing_and_all_events():
    event = b'data: {"id":1}\n\n'
    padding = b":" + b"x" * (R2_WIRE_BYTES - len(event) - 2) + b"\n"
    assert len(padding + event) == R2_WIRE_BYTES
    assert messages(CLOUDFLARE, padding + event, "text/event-stream") == [{"id": 1}]
    with pytest.raises(Diagnostic, match="PAYLOAD_LIMIT"):
        messages(CLOUDFLARE, padding + event + b"\n", "text/event-stream")
