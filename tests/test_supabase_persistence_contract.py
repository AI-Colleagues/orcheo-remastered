"""Offline reference model, not a Supabase adapter or a database migration."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
import sqlite3

import pytest

from orcheo.core import Diagnostic
from orcheo.remote import canonical_connection_url


class Rejected(Exception):
    """A bounded contract result without request data."""


def digest(generation, value):
    data = json.dumps(
        ["put_record", generation, value], ensure_ascii=True, separators=(",", ":")
    )
    return hashlib.sha256(data.encode()).hexdigest()


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "synthetic.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE resources (
                scope TEXT, resource TEXT, generation INTEGER, active INTEGER,
                PRIMARY KEY (scope, resource)
            );
            CREATE TABLE receipts (
                id INTEGER PRIMARY KEY, scope TEXT, resource TEXT, op TEXT,
                digest TEXT, value TEXT, UNIQUE (scope, resource, op)
            );
            INSERT INTO resources VALUES ('scope_a', 'r1', 1, 1);
            INSERT INTO resources VALUES ('scope_b', 'r1', 1, 1);
        """)
    return path


def put(path, principal, resource, generation, op, value):
    # principal represents the authenticated adapter context, not a tool argument.
    if (type(generation) is not int or not 1 <= generation <= 2**53 - 1
            or not isinstance(resource, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", resource)
            or not isinstance(op, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", op)
            or not isinstance(value, str) or not 1 <= len(value) <= 1024 or "\0" in value):
        raise Rejected("invalid")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise Rejected("invalid") from None
    fingerprint = digest(generation, value)
    with sqlite3.connect(path, timeout=10) as db:
        # SQLite's writer lock models the shared resource lock in PostgreSQL.
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT generation, active FROM resources WHERE scope=? AND resource=?",
            (principal, resource),
        ).fetchone()
        if row != (generation, 1):
            raise Rejected("inactive_or_stale")
        previous = db.execute(
            "SELECT id, digest FROM receipts WHERE scope=? AND resource=? AND op=?",
            (principal, resource, op),
        ).fetchone()
        if previous:
            if previous[1] != fingerprint:
                raise Rejected("conflict")
            return previous[0]
        result = db.execute(
            "INSERT INTO receipts (scope, resource, op, digest, value) VALUES (?,?,?,?,?)",
            (principal, resource, op, fingerprint, value),
        )
        return result.lastrowid


def readback(path, principal, resource, op):
    with sqlite3.connect(path) as db:
        return db.execute(
            "SELECT id, digest FROM receipts WHERE scope=? AND resource=? AND op=?",
            (principal, resource, op),
        ).fetchone()


def close_resource(path, principal, resource):
    # Administrative operation; never exposed through put.
    with sqlite3.connect(path, timeout=10) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE resources SET active=0, generation=generation+1 "
            "WHERE scope=? AND resource=?", (principal, resource)
        )


def test_duplicate_and_conflicting_operations(database):
    first = put(database, "scope_a", "r1", 1, "op1", "sample")
    assert put(database, "scope_a", "r1", 1, "op1", "sample") == first
    with pytest.raises(Rejected, match="conflict"):
        put(database, "scope_a", "r1", 1, "op1", "different")
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (1,)


def test_concurrent_duplicates_and_scopes(database):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(
            lambda _: put(database, "scope_a", "r1", 1, "op1", "sample"), range(8)
        ))
    assert len(set(ids)) == 1
    assert readback(database, "scope_b", "r1", "op1") is None
    assert put(database, "scope_b", "r1", 1, "op1", "sample") != ids[0]


def test_lost_reply_is_reconciled_without_another_write(database):
    def send_and_lose_reply():
        put(database, "scope_a", "r1", 1, "op1", "sample")
        raise TimeoutError

    with pytest.raises(TimeoutError):
        send_and_lose_reply()
    receipt = readback(database, "scope_a", "r1", "op1")
    assert receipt is not None
    assert receipt[1] == digest(1, "sample")
    assert readback(database, "scope_a", "r1", "missing") is None
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (1,)


def test_lifecycle_rejects_stale_writes_but_preserves_readback(database):
    first = put(database, "scope_a", "r1", 1, "op1", "sample")
    close_resource(database, "scope_a", "r1")
    for generation in (1, 2):
        with pytest.raises(Rejected, match="inactive_or_stale"):
            put(database, "scope_a", "r1", generation, "op2", "sample")
    assert readback(database, "scope_a", "r1", "op1") == (first, digest(1, "sample"))
    assert readback(database, "scope_a", "r1", "op2") is None
    put(database, "scope_b", "r1", 1, "op2", "sample")


def test_missing_resource_and_invalid_input_do_not_write(database):
    with pytest.raises(Rejected, match="inactive_or_stale"):
        put(database, "scope_a", "missing", 1, "op1", "sample")
    for generation, op, value in ((True, "op1", "sample"), (1, "", "sample"),
                                  (1, "op1", "x" * 1025)):
        with pytest.raises(Rejected, match="invalid"):
            put(database, "scope_a", "r1", generation, op, value)
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (0,)


def test_scoped_inspection_url_preserves_required_options():
    url = ("https://mcp.supabase.com/mcp?project_ref=abcdefghijklmnopqrst"
           "&read_only=true&features=database")
    assert canonical_connection_url(url) == (
        "https://mcp.supabase.com/mcp?features=database"
        "&project_ref=abcdefghijklmnopqrst&read_only=true"
    )
    with pytest.raises(Diagnostic, match="INVALID_REMOTE_URL"):
        canonical_connection_url(url + "&access_token=SYNTHETIC_SECRET")
