import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
import pytest
from starlette.testclient import TestClient

from orcheo import event_store


def listing(**changes):
    return {"source_platform": "luma", "source_event_id": "event-1",
            "source_url": "https://example.org/event", "title": "Synthetic event",
            "categories_json": ["Technology"], **changes}


def test_mcp_endpoint(monkeypatch):
    calls = []

    def fake(dsn, record):
        calls.append(record)
        return {"record": {"id": "test"}, "inserted": True}

    monkeypatch.setattr(event_store, "upsert", fake)
    token = "x" * 32
    with TestClient(event_store.create_app("synthetic", token)) as client:
        def rpc(method, params=None, headers=None):
            return client.post("/mcp", headers=headers or {"Authorization": "Bearer " + token},
                               json={"jsonrpc": "2.0", "id": 1, "method": method,
                                     "params": params or {}})

        assert rpc("tools/list", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert rpc("tools/list", headers={"Authorization": "Bearer " + token,
                                          "Origin": "https://example.org"}).status_code == 403
        assert rpc("initialize", {"protocolVersion": "2025-11-25"}).json()["result"]["protocolVersion"] == "2025-11-25"
        tool = rpc("tools/list").json()["result"]["tools"][0]
        assert tool["annotations"]["readOnlyHint"] is False
        call = {"name": "upsert_listing", "arguments": {"record": listing()}}
        assert rpc("tools/call", call).json()["result"]["structuredContent"]["inserted"]
        for bad in (listing(source_url="http://example.org"), listing(extra="no"),
                    listing(categories_json=[]), listing(price_cents=-1),
                    listing(source_url="https://user@example.org"),
                    listing(description="bad\x00text")):
            assert "error" in rpc("tools/call", {**call, "arguments": {"record": bad}}).json()
        assert not event_store.valid({"record": listing(location_json={"x": float("inf")})})
        nested = {}
        for _ in range(25):
            nested = {"nested": nested}
        assert not event_store.valid({"record": listing(location_json=nested)})
        assert calls == [listing()]
        assert client.post("/mcp", headers={"Authorization": "Bearer " + token},
                           content=b"x" * (event_store.MAX_REQUEST + 1)).status_code == 413


@pytest.fixture(scope="module")
def store_db():
    if os.environ.get("ORCHEO_EVENT_STORE_TEST_PG") != "1":
        pytest.skip("Set ORCHEO_EVENT_STORE_TEST_PG=1 for a disposable PostgreSQL 17 cluster")
    for binary in ("initdb", "pg_ctl"):
        if not shutil.which(binary):
            pytest.fail(f"{binary} is required")
    with tempfile.TemporaryDirectory(prefix="oe-", dir="/tmp") as directory:
        root = Path(directory)
        data = root / "data"

        def run(*args):
            subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        run("initdb", "-D", str(data), "--auth=trust", "--no-locale", "--encoding=UTF8")
        with (data / "postgresql.conf").open("a") as conf:
            conf.write(f"\nlisten_addresses = ''\nunix_socket_directories = '{root}'\n")
        run("pg_ctl", "-D", str(data), "-l", str(root / "server.log"), "-w", "start")
        try:
            admin = make_conninfo(host=str(root), dbname="postgres")
            with psycopg.connect(admin, autocommit=True) as conn:
                assert conn.info.server_version // 10000 == 17
                conn.execute("""
                    CREATE TABLE public.external_events (
                      id text PRIMARY KEY, event_code text DEFAULT 'synthetic-code',
                      source_platform text NOT NULL, source_event_id text NOT NULL,
                      source_url text NOT NULL, title text NOT NULL, description text,
                      organizer text, category text, categories_json jsonb, topics_json jsonb,
                      formats_json jsonb, ticket_tiers_json jsonb, price_cents integer,
                      currency text, attendee_count integer, capacity integer,
                      starts_at timestamptz, ends_at timestamptz, timezone text,
                      location_type text, location_json jsonb, cover_image text,
                      lifecycle text NOT NULL, submitted_crawl_eligible boolean,
                      observed_at timestamptz, created_at timestamptz, updated_at timestamptz,
                      private_column text DEFAULT 'private',
                      UNIQUE (source_platform, source_event_id)
                    )
                """)
                sql = Path(__file__).resolve().parents[1] / "deploy/sql/event_store.sql"
                conn.execute(sql.read_text())
                conn.execute("CREATE ROLE event_writer LOGIN")
                conn.execute("GRANT USAGE ON SCHEMA orcheo_event_store TO event_writer")
                conn.execute("GRANT EXECUTE ON FUNCTION orcheo_event_store.upsert_listing(jsonb) TO event_writer")
                conn.execute("INSERT INTO orcheo_event_store.writer_scope VALUES ('event_writer','luma',true)")
                conn.execute("INSERT INTO orcheo_event_store.allowed_category VALUES ('event_writer','luma','Technology')")
                conn.execute("CREATE ROLE limited_writer LOGIN")
                conn.execute("GRANT USAGE ON SCHEMA orcheo_event_store TO limited_writer")
                conn.execute("GRANT EXECUTE ON FUNCTION orcheo_event_store.upsert_listing(jsonb) TO limited_writer")
                conn.execute("INSERT INTO orcheo_event_store.writer_scope VALUES ('limited_writer','luma',false)")
                conn.execute("INSERT INTO orcheo_event_store.allowed_category VALUES ('limited_writer','luma','Technology')")
            yield admin, make_conninfo(admin, user="event_writer")
        finally:
            run("pg_ctl", "-D", str(data), "-m", "fast", "-w", "stop")


def test_scoped_transaction_and_reconciliation(store_db):
    admin, writer = store_db

    def put(record):
        return event_store.upsert(writer, record)

    first = put(listing())
    assert first["inserted"] and "private_column" not in first["record"]
    adopted = put(listing(source_event_id="new-id", price_cents=None,
                          replaces_source_event_ids=["event-1"]))
    assert not adopted["inserted"]
    assert adopted["record"]["id"] == first["record"]["id"]
    assert adopted["record"]["price_cents"] is None
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        put(listing(source_platform="other"))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        put(listing(categories_json=["Unapproved"]))
    with psycopg.connect(writer) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM public.external_events")
    published = put(listing(source_event_id="new-id", lifecycle="published"))
    assert published["record"]["lifecycle"] == "published"
    with psycopg.connect(admin) as conn:
        conn.execute("UPDATE public.external_events SET lifecycle='pending_review' WHERE id=%s",
                     (published["record"]["id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        put(listing(source_event_id="new-id", title="Changed"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        put(listing(source_event_id="another-id", replaces_source_event_ids=["new-id"]))
    with psycopg.connect(admin) as conn:
        assert conn.execute("SELECT count(*) FROM public.external_events").fetchone()[0] == 1


def test_sql_rejects_extra_fields(store_db):
    _, writer = store_db
    with psycopg.connect(writer) as conn:
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute("SELECT orcheo_event_store.upsert_listing(%s)",
                         (Jsonb(listing(sql="not accepted")),))


def test_concurrent_upserts(store_db):
    _, writer = store_db
    record = listing(source_event_id="parallel", source_url="https://example.org/parallel")
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: event_store.upsert(writer, record), range(12)))
    assert sum(r["inserted"] for r in results) == 1
    assert len({r["record"]["id"] for r in results}) == 1


def test_recurring_events_with_same_url_are_distinct(store_db):
    _, writer = store_db
    first = event_store.upsert(writer, listing(source_event_id="occurrence-1",
                                               source_url="https://example.org/series"))
    second = event_store.upsert(writer, listing(source_event_id="occurrence-2",
                                                source_url="https://example.org/series"))
    assert first["inserted"] and second["inserted"]
    assert first["record"]["id"] != second["record"]["id"]
    with pytest.raises(psycopg.errors.UniqueViolation):
        event_store.upsert(writer, listing(source_event_id="other",
            source_url="https://example.org/different", replaces_source_event_ids=["occurrence-1"]))


def test_reconciliation_and_publication_permission(store_db):
    admin, writer = store_db
    url = "https://example.org/reconcile"
    old = event_store.upsert(writer, listing(source_event_id="stale", source_url=url))
    current = event_store.upsert(writer, listing(source_event_id="current", source_url=url,
                                                lifecycle="published"))
    with psycopg.connect(admin) as conn:
        conn.execute("UPDATE public.external_events SET lifecycle='cancelled' WHERE id=%s",
                     (old["record"]["id"],))
    result = event_store.upsert(writer, listing(source_event_id="current", source_url=url,
                                               replaces_source_event_ids=["stale"]))
    assert result["record"]["id"] == current["record"]["id"]
    assert result["record"]["lifecycle"] == "published"
    with psycopg.connect(admin) as conn:
        assert conn.execute("SELECT lifecycle FROM public.external_events WHERE id=%s",
                            (old["record"]["id"],)).fetchone()[0] == "hidden"
    limited = make_conninfo(admin, user="limited_writer")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        event_store.upsert(limited, listing(source_event_id="current", source_url=url,
                                           lifecycle="published"))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        event_store.upsert(limited, listing(source_event_id="current", source_url=url,
                                            title="Unauthorized change"))


def test_existing_categories_are_authorized_before_changes(store_db):
    admin, writer = store_db
    url = "https://example.org/cross-scope"
    other = event_store.upsert(writer, listing(source_event_id="other-scope", source_url=url))
    with psycopg.connect(admin) as conn:
        conn.execute("UPDATE public.external_events SET categories_json=%s WHERE id=%s",
                     (Jsonb(["Technology", "Private category"]), other["record"]["id"]))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        event_store.upsert(writer, listing(source_event_id="other-scope", source_url=url,
                                           title="Attempted overwrite"))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        event_store.upsert(writer, listing(source_event_id="replacement", source_url=url,
                                           replaces_source_event_ids=["other-scope"]))
    with psycopg.connect(admin) as conn:
        row = conn.execute("SELECT title, source_event_id FROM public.external_events WHERE id=%s",
                           (other["record"]["id"],)).fetchone()
        assert row == ("Synthetic event", "other-scope")
        assert conn.execute("SELECT count(*) FROM public.external_events WHERE source_url=%s",
                            (url,)).fetchone()[0] == 1


def test_protected_target_cannot_retire_other_rows(store_db):
    admin, writer = store_db
    url = "https://example.org/protected"
    target = event_store.upsert(writer, listing(source_event_id="protected", source_url=url))
    stale = event_store.upsert(writer, listing(source_event_id="stale-protected", source_url=url))
    with psycopg.connect(admin) as conn:
        conn.execute("UPDATE public.external_events SET lifecycle='pending_review' WHERE id=%s",
                     (target["record"]["id"],))
        conn.execute("UPDATE public.external_events SET lifecycle='cancelled' WHERE id=%s",
                     (stale["record"]["id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        event_store.upsert(writer, listing(source_event_id="protected", source_url=url,
                                            replaces_source_event_ids=["stale-protected"]))
    with psycopg.connect(admin) as conn:
        assert conn.execute("SELECT lifecycle FROM public.external_events WHERE id=%s",
                            (stale["record"]["id"],)).fetchone()[0] == "cancelled"


def test_luma_adoption_replays_with_missing_and_present_ids(store_db):
    admin, writer = store_db
    url = "https://example.org/replay"
    first = event_store.upsert(writer, listing(source_event_id="replay-old-1", source_url=url))
    second = event_store.upsert(writer, listing(source_event_id="replay-old-2", source_url=url))
    record = listing(source_event_id="replay-new", source_url=url,
                     replaces_source_event_ids=["replay-old-1", "replay-old-2"])
    adopted = event_store.upsert(writer, record)
    assert adopted["record"]["id"] == first["record"]["id"]
    record["replaces_source_event_ids"].append("missing")
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: event_store.upsert(writer, record), range(12)))
    assert all(not r["inserted"] and r["record"]["id"] == first["record"]["id"]
               for r in results)
    with psycopg.connect(admin) as conn:
        assert conn.execute("SELECT lifecycle FROM public.external_events WHERE id=%s",
                            (second["record"]["id"],)).fetchone()[0] == "hidden"
        assert conn.execute("SELECT count(*) FROM public.external_events WHERE source_url=%s",
                            (url,)).fetchone()[0] == 2


def test_luma_first_adoption_rejects_missing_replacements(store_db):
    admin, writer = store_db
    url = "https://example.org/missing-replacement"
    old = event_store.upsert(writer, listing(source_event_id="missing-old", source_url=url))
    for replacements in (["absent"], ["missing-old", "absent"]):
        with pytest.raises(psycopg.errors.UniqueViolation):
            event_store.upsert(writer, listing(source_event_id="missing-new", source_url=url,
                replaces_source_event_ids=replacements))
    with psycopg.connect(admin) as conn:
        assert conn.execute("SELECT source_event_id FROM public.external_events WHERE id=%s",
                            (old["record"]["id"],)).fetchone()[0] == "missing-old"
        assert conn.execute("SELECT count(*) FROM public.external_events WHERE source_url=%s",
                            (url,)).fetchone()[0] == 1


@pytest.mark.parametrize("protected", ["published", "pending_review", "category"])
def test_luma_replay_rejects_protected_or_conflicting_rows(store_db, protected):
    admin, writer = store_db
    url = "https://example.org/replay-" + protected
    old_id = "old-" + protected
    target_id = "target-" + protected
    old = event_store.upsert(writer, listing(source_event_id=old_id, source_url=url))
    target = event_store.upsert(writer, listing(source_event_id=target_id, source_url=url))
    with psycopg.connect(admin) as conn:
        if protected == "category":
            conn.execute("UPDATE public.external_events SET categories_json=%s WHERE id=%s",
                         (Jsonb(["Private"]), old["record"]["id"]))
        else:
            conn.execute("UPDATE public.external_events SET lifecycle=%s WHERE id=%s",
                         (protected, old["record"]["id"]))
    with pytest.raises((psycopg.errors.UniqueViolation, psycopg.errors.InsufficientPrivilege)):
        event_store.upsert(writer, listing(source_event_id=target_id, source_url=url,
            title="Must not change", replaces_source_event_ids=["absent", old_id]))
    with psycopg.connect(admin) as conn:
        assert conn.execute("SELECT title FROM public.external_events WHERE id=%s",
                            (target["record"]["id"],)).fetchone()[0] == "Synthetic event"


def test_luma_replay_rejects_conflicting_urls_atomically(store_db):
    admin, writer = store_db
    url = "https://example.org/replay-conflict"
    old = event_store.upsert(writer, listing(source_event_id="conflict-old", source_url=url))
    event_store.upsert(writer, listing(source_event_id="conflict-other",
                                     source_url="https://example.org/other"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        event_store.upsert(writer, listing(source_event_id="conflict-new", source_url=url,
            replaces_source_event_ids=["missing", "conflict-old", "conflict-other"]))
    with pytest.raises(psycopg.errors.UniqueViolation):
        event_store.upsert(writer, listing(source_event_id="conflict-other", source_url=url,
            replaces_source_event_ids=["missing", "conflict-old"]))
    with psycopg.connect(admin) as conn:
        assert conn.execute("SELECT source_event_id FROM public.external_events WHERE id=%s",
                            (old["record"]["id"],)).fetchone()[0] == "conflict-old"


def test_orcheo_remote_client(store_db):
    import time
    import uvicorn
    from orcheo.remote import HTTPSession, fingerprint

    _, writer = store_db
    token = "z" * 32

    class Auth:
        def header(self):
            return "Bearer " + token

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(event_store.create_app(writer, token),
                                           log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    session = None
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        session = HTTPSession(f"http://127.0.0.1:{port}/mcp", Auth())
        tool = session.list_tools()["upsert_listing"]
        qualified = "store.upsert_listing"
        args = {"record": listing(source_event_id="wire", source_url="https://example.org/wire")}
        session.prepare({qualified: fingerprint(tool)}, {qualified: args})
        session.validate_call(qualified, args)
        result = session.call_result(session.send_call(qualified, args), qualified)
        assert result["inserted"] and result["record"]["source_event_id"] == "wire"
    finally:
        if session:
            session.close()
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
