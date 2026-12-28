"""Synthetic, offline checks for the future mailbox authorization boundary."""

from dataclasses import replace

import pytest

from orcheo.core import Diagnostic
from orcheo.mailbox_binding import (
    MailboxAuthority,
    MailboxPin,
    ServerMailboxConnection,
    TrustedAdapterBinding,
    validate_dispatch,
    validate_enrollment,
)


@pytest.fixture
def records():
    authority = MailboxAuthority(
        "ws_demo", "mbx_ops", "https://mail.example.invalid", "adapter_v1"
    )
    connection = ServerMailboxConnection("conn_ops", authority, "connection_v1", True, False)
    pin = MailboxPin("conn_ops", authority, "connection_v1")
    adapter = TrustedAdapterBinding(authority, False)
    return authority, connection, pin, adapter


def fails(reason, fn, *args, **kwargs):
    with pytest.raises(Diagnostic) as exc:
        fn(*args, **kwargs)
    assert exc.value.data == {"code": "MAILBOX_BINDING_INVALID", "reason": reason}
    assert exc.value.exit_code == 3
    assert str(exc.value) == "MAILBOX_BINDING_INVALID"


def test_valid_enrollment_rotation_and_dispatch(records):
    _, connection, pin, adapter = records
    validate_enrollment(connection, adapter, previous=None)
    validate_enrollment(connection, adapter, previous=connection)
    validate_dispatch(pin, connection, adapter)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("workspace_id", "ws_other", "mismatch"),
        ("mailbox_id", "mbx_other", "mismatch"),
        ("adapter_origin", "https://other.example.invalid", "mismatch"),
        ("adapter_policy_version", "adapter_v2", "stale"),
    ],
)
def test_adapter_must_match_at_enrollment_and_dispatch(records, field, value, reason):
    authority, connection, pin, adapter = records
    other = replace(adapter, authority=replace(authority, **{field: value}))
    fails(reason, validate_enrollment, connection, other, previous=None)
    fails(reason, validate_dispatch, pin, connection, other)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("workspace_id", "ws_other", "mismatch"),
        ("mailbox_id", "mbx_other", "mismatch"),
        ("adapter_origin", "https://other.example.invalid", "mismatch"),
        ("adapter_policy_version", "adapter_v2", "stale"),
    ],
)
def test_pin_cannot_follow_changed_connection(records, field, value, reason):
    authority, connection, pin, _ = records
    changed = replace(authority, **{field: value})
    fails(reason, validate_dispatch, pin, replace(connection, authority=changed),
          TrustedAdapterBinding(changed, False))


@pytest.mark.parametrize("field,value", [
    ("workspace_id", "ws_other"),
    ("mailbox_id", "mbx_other"),
    ("adapter_origin", "https://other.example.invalid"),
])
def test_enrollment_cannot_retarget_even_a_disabled_record(records, field, value):
    authority, connection, _, _ = records
    changed = replace(authority, **{field: value})
    fails("retarget", validate_enrollment, replace(connection, authority=changed),
          TrustedAdapterBinding(changed, False), previous=replace(connection, enabled=False))


def test_connection_and_policy_versions_are_pinned(records):
    _, connection, pin, adapter = records
    fails("mismatch", validate_dispatch, pin, replace(connection, connection_id="conn_other"), adapter)
    fails("stale", validate_dispatch, pin,
          replace(connection, connection_policy_version="connection_v2"), adapter)
    fails("retarget", validate_enrollment, replace(connection, connection_id="conn_other"),
          adapter, previous=connection)


def test_policy_change_and_reactivation_invalidate_old_pins(records):
    authority, connection, pin, adapter = records
    updated = replace(authority, adapter_policy_version="adapter_v2")
    changed = replace(connection, authority=updated)
    verified = replace(adapter, authority=updated)
    fails("stale", validate_enrollment, changed, verified, previous=connection)
    changed = replace(changed, connection_policy_version="connection_v2")
    validate_enrollment(changed, verified, previous=connection)
    fails("stale", validate_dispatch, pin, changed, verified)
    disabled = replace(connection, enabled=False)
    fails("stale", validate_enrollment, connection, adapter, previous=disabled)
    validate_enrollment(replace(connection, connection_policy_version="connection_v2"),
                        adapter, previous=disabled)


def test_missing_disabled_revoked_and_untrusted_inputs_fail_closed(records):
    _, connection, pin, adapter = records
    fails("missing", validate_enrollment, connection, None, previous=None)
    fails("missing", validate_dispatch, None, connection, adapter)
    fails("missing", validate_dispatch, pin, None, adapter)
    fails("missing", validate_dispatch, pin, connection, {"workspace_id": "ws_demo"})
    for changed in (replace(connection, enabled=False), replace(connection, revoked=True)):
        fails("revoked", validate_dispatch, pin, changed, adapter)
        fails("revoked", validate_enrollment, changed, adapter, previous=None)
    fails("revoked", validate_dispatch, pin, connection, replace(adapter, revoked=True))
    fails("invalid", validate_dispatch, pin, replace(connection, enabled=1), adapter)
    fails("invalid", validate_dispatch, pin, connection, replace(adapter, revoked=0))


@pytest.mark.parametrize("origin", [
    "http://mail.example.invalid", "https://user:secret@mail.example.invalid",
    "https://mail.example.invalid/path", "https://mail.example.invalid?token=secret",
    "https://mail.example.invalid#secret", "https://mail.example.invalid:0",
    "https://mail.example.invalid:65536", "https://mail.example.invalid.",
    "https://127.1", "https://0x7f000001", "https://mail.example.invalid\\@evil.invalid",
    " https://mail.example.invalid", "https://[not-an-ip]", "",
])
def test_invalid_origins_and_diagnostics_do_not_expose_input(records, origin):
    authority, connection, pin, adapter = records
    bad = replace(authority, adapter_origin=origin)
    fails("invalid", validate_dispatch, replace(pin, authority=bad), connection, adapter)
    assert "secret" not in repr(bad)


@pytest.mark.parametrize("origin", [
    "HTTPS://MAIL.EXAMPLE.INVALID:443/", "https://mail.example.invalid/",
])
def test_equivalent_https_origins_match(records, origin):
    authority, connection, pin, adapter = records
    validate_dispatch(pin, connection, replace(adapter, authority=replace(authority, adapter_origin=origin)))


@pytest.mark.parametrize("value", ["", "secret token", "a" * 129, None, "ws/other"])
def test_invalid_ids_do_not_enter_diagnostics(records, value):
    authority, connection, pin, adapter = records
    bad = replace(authority, workspace_id=value)
    fails("invalid", validate_dispatch, replace(pin, authority=bad), connection, adapter)
