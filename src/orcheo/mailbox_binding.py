"""Offline checks for future mailbox enrollment and dispatch.

These records must come from trusted server storage and an authenticated adapter
control plane. Types alone do not authenticate their sources. No caller input,
remote connection, or tool listing establishes a mailbox binding.
"""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import ip_address
import re
from typing import NoReturn

from .core import Diagnostic

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", re.ASCII)
_ORIGIN = re.compile(
    r"https://(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(?::([0-9]{1,5}))?/?",
    re.ASCII | re.IGNORECASE,
)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


@dataclass(frozen=True, slots=True, repr=False)
class MailboxAuthority:
    workspace_id: str
    mailbox_id: str
    adapter_origin: str
    adapter_policy_version: str


@dataclass(frozen=True, slots=True, repr=False)
class TrustedAdapterBinding:
    """Result of authenticated adapter verification, supplied by the server."""

    authority: MailboxAuthority
    revoked: bool


@dataclass(frozen=True, slots=True, repr=False)
class ServerMailboxConnection:
    """Server-owned connection and its separately versioned policy."""

    connection_id: str
    authority: MailboxAuthority
    connection_policy_version: str
    enabled: bool
    revoked: bool


@dataclass(frozen=True, slots=True, repr=False)
class MailboxPin:
    """Identity and versions pinned by the future trusted revision resolver."""

    connection_id: str
    authority: MailboxAuthority
    connection_policy_version: str


def _fail(reason: str) -> NoReturn:
    # Never include IDs, URLs, credentials or provider error text in diagnostics.
    raise Diagnostic("MAILBOX_BINDING_INVALID", exit_code=3, reason=reason)


def _id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        _fail("invalid")
    return value


def _origin(value: str) -> str:
    if not isinstance(value, str) or len(value) > 280:
        _fail("invalid")
    match = _ORIGIN.fullmatch(value)
    if not match:
        _fail("invalid")
    host, port = match.groups()
    host = host.lower()
    if host.startswith("["):
        try:
            address = ip_address(host[1:-1])
        except ValueError:
            address = None
        if address is None:
            _fail("invalid")
        if address.version != 6:
            _fail("invalid")
        host = f"[{address.compressed}]"
    else:
        if len(host) > 253 or not all(_LABEL.fullmatch(s) for s in host.split(".")):
            _fail("invalid")
        # Reject noncanonical numeric hosts, which URL clients may interpret as IPs.
        if all(c in "0123456789." for c in host):
            try:
                address = ip_address(host)
            except ValueError:
                address = None
            if address is None or address.version != 4:
                _fail("invalid")
        if any(s.startswith("0x") for s in host.split(".")):
            _fail("invalid")
    number = int(port) if port else 443
    if not 1 <= number <= 65535:
        _fail("invalid")
    return f"https://{host}" + (f":{number}" if number != 443 else "")


def _authority(value: MailboxAuthority) -> tuple[str, str, str, str]:
    if not isinstance(value, MailboxAuthority):
        _fail("missing")
    return (
        _id(value.workspace_id),
        _id(value.mailbox_id),
        _origin(value.adapter_origin),
        _id(value.adapter_policy_version),
    )


def _connection(value: ServerMailboxConnection) -> tuple[str, tuple[str, ...], str]:
    if not isinstance(value, ServerMailboxConnection):
        _fail("missing")
    if type(value.enabled) is not bool or type(value.revoked) is not bool:
        _fail("invalid")
    if not value.enabled or value.revoked:
        _fail("revoked")
    return _id(value.connection_id), _authority(value.authority), _id(
        value.connection_policy_version
    )


def _adapter(value: TrustedAdapterBinding | None) -> tuple[str, ...]:
    if not isinstance(value, TrustedAdapterBinding):
        _fail("missing")
    if type(value.revoked) is not bool:
        _fail("invalid")
    if value.revoked:
        _fail("revoked")
    return _authority(value.authority)


def _compare(expected: tuple[str, ...], actual: tuple[str, ...]) -> None:
    if expected[:3] != actual[:3]:
        _fail("mismatch")
    if expected[3] != actual[3]:
        _fail("stale")


def validate_enrollment(
    connection: ServerMailboxConnection,
    adapter: TrustedAdapterBinding | None,
    *,
    previous: ServerMailboxConnection | None,
) -> None:
    """Check a proposed enrollment against verified binding and prior identity.

    The caller must load the prior record by connection ID, including disabled
    records. A new ID is required to change workspace, mailbox or origin.
    """
    connection_id, authority, policy = _connection(connection)
    if previous is not None:
        if not isinstance(previous, ServerMailboxConnection):
            _fail("invalid")
        prior = _authority(previous.authority)
        if _id(previous.connection_id) != connection_id or prior[:3] != authority[:3]:
            _fail("retarget")
        if type(previous.enabled) is not bool or type(previous.revoked) is not bool:
            _fail("invalid")
        prior_policy = _id(previous.connection_policy_version)
        # A changed adapter policy or a reactivation must invalidate old pins.
        if (
            prior[3] != authority[3] or not previous.enabled or previous.revoked
        ) and prior_policy == policy:
            _fail("stale")
    _compare(authority, _adapter(adapter))


def validate_dispatch(
    pin: MailboxPin | None,
    connection: ServerMailboxConnection | None,
    adapter: TrustedAdapterBinding | None,
) -> None:
    """Check current authority against a revision pin immediately before dispatch.

    This pure check does not provide a dispatch fence or authenticate the adapter.
    The caller must obtain fresh trusted records and enforce the check at the
    actual dispatch boundary.
    """
    if not isinstance(pin, MailboxPin):
        _fail("missing")
    connection_id, authority, policy = _connection(connection)
    if _id(pin.connection_id) != connection_id:
        _fail("mismatch")
    _compare(_authority(pin.authority), authority)
    if _id(pin.connection_policy_version) != policy:
        _fail("stale")
    _compare(authority, _adapter(adapter))
