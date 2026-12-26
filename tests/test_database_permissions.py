"""Check hosted database permissions using a disposable PostgreSQL schema."""

import os

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from orcheo import doctor
from orcheo import storage as storage_module
from orcheo.core import Diagnostic, new_id
from orcheo.service import check_grant_token
from orcheo.storage import Storage, exposed_tables


@pytest.mark.parametrize("token", ["", "short", "a" * 31, "a" * 32 + " ", None])
def test_new_grant_tokens_reject_weak_values(token):
    with pytest.raises(Diagnostic) as exc:
        check_grant_token(token)
    assert exc.value.data["code"] == "INVALID_GRANT_TOKEN"


def test_new_grant_tokens_accept_random_length():
    check_grant_token("a" * 32)
    check_grant_token("a" * 1024)
    with pytest.raises(Diagnostic):
        check_grant_token("a" * 1025)


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires PostgreSQL")
def test_migration_removes_only_orcheo_table_grants(tmp_path):
    dsn = os.environ["ORCHEO_TEST_DSN"]
    schema = "permissions_" + new_id()
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            storage = Storage(
                make_conninfo(dsn, options=f"-c search_path={schema}"),
                "test",
                tmp_path,
            )
            storage.initialize("operator", "0" * 64, ["administer"])
            with storage.connect() as conn:
                conn.execute("CREATE TABLE unrelated (id integer)")
                conn.execute("GRANT SELECT ON grants, unrelated TO PUBLIC")
                assert exposed_tables(conn) == [
                    {"table_name": "grants", "role_name": "PUBLIC"}
                ]
            report = doctor.Report()
            opened = doctor.check_database(report, {}, storage)
            assert any(c.get("code") == "DATABASE_TABLES_EXPOSED" for c in report.checks)
            if opened:
                opened[0].close()
            storage.migrate()
            with storage.connect() as conn:
                assert exposed_tables(conn) == []
                assert conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.table_privileges "
                    "WHERE table_schema=current_schema() AND table_name='unrelated' "
                    "AND grantee='PUBLIC' AND privilege_type='SELECT') AS present"
                ).fetchone()["present"]
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


@pytest.mark.skipif(not os.environ.get("ORCHEO_TEST_DSN"), reason="requires PostgreSQL")
def test_migration_removes_web_role_privileges(tmp_path, monkeypatch):
    dsn = os.environ["ORCHEO_TEST_DSN"]
    role = "web_" + new_id()
    schema = "permissions_" + new_id()
    with psycopg.connect(dsn, autocommit=True) as admin:
        can_create = admin.execute(
            "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname=current_user"
        ).fetchone()[0]
        if not can_create:
            pytest.skip("requires permission to create a disposable role")
        admin.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        try:
            admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            admin.execute(
                sql.SQL(
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT ALL ON TABLES TO {}"
                ).format(sql.Identifier(schema), sql.Identifier(role))
            )
            monkeypatch.setattr(storage_module, "WEB_API_ROLES", (role,))
            storage = Storage(
                make_conninfo(dsn, options=f"-c search_path={schema}"),
                "test",
                tmp_path,
            )
            storage.migrate()
            with storage.connect() as conn:
                assert exposed_tables(conn) == []
                conn.execute(
                    sql.SQL("GRANT SELECT ON grants TO {}").format(sql.Identifier(role))
                )
                assert exposed_tables(conn) == [
                    {"table_name": "grants", "role_name": role}
                ]
            storage.migrate()
            with storage.connect() as conn:
                assert exposed_tables(conn) == []
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
            )
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
