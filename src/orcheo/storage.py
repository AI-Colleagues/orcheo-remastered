"""PostgreSQL transactions fenced by an independently durable history head."""

from __future__ import annotations

import fcntl
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .background import SCHEMA as BACKGROUND_SCHEMA
from .background import CHANNEL as SCHEDULE_CHANNEL
from .core import Diagnostic, canonical, conflict, new_id, parse_json
from .database import supabase_connection_url
from .events import SCHEMA as EVENTS_SCHEMA
from .events import record_event, run_finished
from .reminders import SCHEMA as REMINDERS_SCHEMA
from .mail_arrivals import SCHEMA as MAIL_ARRIVALS_SCHEMA
from .remotes import SCHEMA as REMOTES_SCHEMA
from .workspace_secrets import SCHEMA as WORKSPACE_SECRETS_SCHEMA
from .triggers import SCHEMA as TRIGGERS_SCHEMA
from .triggers import pause_all as pause_triggers

SCHEMA_VERSION = 14

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version integer PRIMARY KEY, applied timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id text PRIMARY KEY, head jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS grants (
    workspace_id text REFERENCES workspaces, actor text, token_hash text NOT NULL,
    permissions jsonb NOT NULL, PRIMARY KEY(workspace_id, actor),
    UNIQUE(workspace_id, token_hash)
);
CREATE TABLE IF NOT EXISTS connections (
    workspace_id text REFERENCES workspaces, id text, record jsonb NOT NULL,
    PRIMARY KEY(workspace_id, id)
);
CREATE TABLE IF NOT EXISTS aliases (
    workspace_id text, alias text, connection_id text NOT NULL,
    PRIMARY KEY(workspace_id, alias),
    FOREIGN KEY(workspace_id, connection_id) REFERENCES connections
);
CREATE TABLE IF NOT EXISTS recipes (
    workspace_id text REFERENCES workspaces, id text, head text,
    PRIMARY KEY(workspace_id, id)
);
ALTER TABLE recipes ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE recipes ADD COLUMN IF NOT EXISTS generation text;
CREATE TABLE IF NOT EXISTS revisions (
    workspace_id text, recipe text, id text, record jsonb NOT NULL,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, recipe, id),
    FOREIGN KEY(workspace_id, recipe) REFERENCES recipes
);
CREATE TABLE IF NOT EXISTS runs (
    workspace_id text, id text, recipe text NOT NULL, revision text NOT NULL,
    actor text NOT NULL, request_key text NOT NULL, record jsonb NOT NULL,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, id), UNIQUE(workspace_id, actor, request_key),
    FOREIGN KEY(workspace_id, recipe, revision) REFERENCES revisions
);
CREATE TABLE IF NOT EXISTS retired_run_keys (
    workspace_id text REFERENCES workspaces, actor text, request_key text,
    PRIMARY KEY(workspace_id, actor, request_key)
);
CREATE TABLE IF NOT EXISTS evidence (
    workspace_id text REFERENCES workspaces, kind text, id text,
    record jsonb NOT NULL, PRIMARY KEY(workspace_id,kind,id)
);
CREATE TABLE IF NOT EXISTS audit (
    workspace_id text REFERENCES workspaces, id text, record jsonb NOT NULL,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id,id)
);
CREATE TABLE IF NOT EXISTS recommendations (
    workspace_id text REFERENCES workspaces, package text, version text NOT NULL,
    PRIMARY KEY(workspace_id, package)
);
CREATE TABLE IF NOT EXISTS package_contracts (
    package text, version text, tool text, fingerprint text NOT NULL,
    PRIMARY KEY(package, version, tool)
);
CREATE TABLE IF NOT EXISTS packages (
    package text, version text, manifest jsonb NOT NULL, PRIMARY KEY(package,version)
);
"""

# Sign-in state. These tables sit outside the fenced history: a session or
# code is not workspace history, and writing one never advances the head.
# Sessions are bound to the restore epoch, so recovery from a backup ends
# every session that existed before it.
AUTH_SCHEMA = """
ALTER TABLE grants ALTER COLUMN token_hash DROP NOT NULL;
ALTER TABLE grants ADD COLUMN IF NOT EXISTS email text;
CREATE UNIQUE INDEX IF NOT EXISTS grants_email ON grants(workspace_id, email);
-- Grants are stable actors. The token column remains the legacy default key
-- handle for host commands; authentication uses api_keys.
ALTER TABLE grants ADD COLUMN IF NOT EXISTS kind text;
UPDATE grants SET kind=CASE WHEN email IS NULL THEN 'service' ELSE 'user' END
    WHERE kind IS NULL;
ALTER TABLE grants ALTER COLUMN kind SET DEFAULT 'user';
ALTER TABLE grants ALTER COLUMN kind SET NOT NULL;
CREATE TABLE IF NOT EXISTS api_keys (
    workspace_id text NOT NULL, id text NOT NULL, actor text NOT NULL,
    name text NOT NULL, token_hash text NOT NULL, permissions jsonb,
    created timestamptz NOT NULL DEFAULT clock_timestamp(), revoked timestamptz,
    PRIMARY KEY(workspace_id, id), UNIQUE(workspace_id, token_hash),
    FOREIGN KEY(workspace_id, actor) REFERENCES grants(workspace_id, actor)
);
-- Usage is advisory metadata, outside the fenced history like sessions.
CREATE TABLE IF NOT EXISTS api_key_usage (
    workspace_id text NOT NULL, key_id text NOT NULL, last_used timestamptz NOT NULL,
    PRIMARY KEY(workspace_id, key_id)
);
-- Import the old token once, preserving its inherited permissions and sessions.
INSERT INTO api_keys(workspace_id,id,actor,name,token_hash)
    SELECT workspace_id, 'legacy:' || actor, actor, 'Default', token_hash
    FROM grants WHERE token_hash IS NOT NULL
    ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS auth_challenges (
    workspace_id text REFERENCES workspaces, id text, email text NOT NULL,
    code_hash text NOT NULL, attempts integer NOT NULL DEFAULT 0,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires timestamptz NOT NULL, consumed timestamptz,
    PRIMARY KEY(workspace_id, id)
);
CREATE INDEX IF NOT EXISTS auth_challenges_email
    ON auth_challenges(workspace_id, email, created);
CREATE TABLE IF NOT EXISTS auth_sessions (
    workspace_id text REFERENCES workspaces, id text, actor text NOT NULL,
    epoch text NOT NULL, email text, token_hash text, client_id text,
    scopes jsonb, access_hash text NOT NULL UNIQUE,
    access_expires timestamptz NOT NULL, refresh_hash text NOT NULL UNIQUE,
    expires timestamptz NOT NULL,
    created timestamptz NOT NULL DEFAULT clock_timestamp(), revoked timestamptz,
    PRIMARY KEY(workspace_id, id),
    CHECK (email IS NOT NULL OR token_hash IS NOT NULL)
);
-- The current access token's scopes, when a refresh asked for fewer than the
-- session's.
ALTER TABLE auth_sessions ADD COLUMN IF NOT EXISTS access_scopes jsonb;
-- Refresh tokens already exchanged: presenting one again ends its session.
CREATE TABLE IF NOT EXISTS auth_used_refresh_tokens (
    workspace_id text, refresh_hash text, session_id text NOT NULL,
    PRIMARY KEY(workspace_id, refresh_hash),
    FOREIGN KEY(workspace_id, session_id) REFERENCES auth_sessions ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS auth_used_refresh_tokens_session
    ON auth_used_refresh_tokens(workspace_id, session_id);
-- Version 5 kept one used token in the session's row; keep catching its replay.
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='auth_sessions'
          AND column_name='previous_refresh_hash'
    ) THEN
        INSERT INTO auth_used_refresh_tokens(workspace_id, refresh_hash, session_id)
        SELECT workspace_id, previous_refresh_hash, id FROM auth_sessions
        WHERE previous_refresh_hash IS NOT NULL
        ON CONFLICT DO NOTHING;
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS oauth_clients (
    workspace_id text REFERENCES workspaces, id text, record jsonb NOT NULL,
    secret_hash text, created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, id)
);
CREATE TABLE IF NOT EXISTS oauth_requests (
    workspace_id text REFERENCES workspaces, id text, client_id text NOT NULL,
    record jsonb NOT NULL, code_hash text UNIQUE, session_id text,
    expires timestamptz NOT NULL, decided timestamptz, consumed timestamptz,
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(workspace_id, id)
);
"""


# What every session needs. A statement sets it, because a connection pooler may
# silently drop the same settings sent as startup options.
SESSION_SETTINGS = (
    "SELECT set_config('synchronous_commit', 'on', false), "
    "set_config('statement_timeout', '15000', false), "
    "set_config('lock_timeout', '15000', false), "
    "set_config('client_encoding', 'UTF8', false)"
)

# Tables created by the schemas above and by the component schemas. Restrict
# privilege changes to Orcheo's tables in the active schema.
TABLES = (
    "schema_migrations", "workspaces", "grants", "api_keys", "api_key_usage", "connections", "aliases",
    "recipes", "revisions", "runs", "retired_run_keys", "evidence", "audit", "recommendations",
    "package_contracts", "packages", "auth_challenges", "auth_sessions",
    "auth_used_refresh_tokens", "oauth_clients", "oauth_requests", "events",
    "triggers", "firings", "remote_snapshots", "remote_credentials",
    "remote_sign_ins", "stalwart_claims", "reminders", "reminder_deliveries", "run_publications",
    "mail_arrival_cursors", "mail_arrivals", "workspace_secrets",
)
# Roles used by hosted PostgreSQL web APIs such as Supabase.
WEB_API_ROLES = ("anon", "authenticated", "service_role")


def purge_workflow(conn, workspace, recipe):
    """Remove a workflow's records while retaining unlinked request-key fences."""
    conn.execute(
        "INSERT INTO retired_run_keys(workspace_id,actor,request_key) "
        "SELECT workspace_id,actor,request_key FROM runs WHERE workspace_id=%s AND recipe=%s "
        "ON CONFLICT DO NOTHING", (workspace, recipe),
    )
    conn.execute("DELETE FROM events WHERE workspace_id=%s AND recipe=%s", (workspace, recipe))
    conn.execute("DELETE FROM runs WHERE workspace_id=%s AND recipe=%s", (workspace, recipe))
    conn.execute("DELETE FROM revisions WHERE workspace_id=%s AND recipe=%s", (workspace, recipe))
    conn.execute("DELETE FROM recipes WHERE workspace_id=%s AND id=%s", (workspace, recipe))


def protect_tables(conn):
    """Remove web API access from Orcheo tables after every migration."""
    schema = conn.execute("SELECT current_schema() AS name").fetchone()["name"]
    roles = [
        row["name"] for row in conn.execute(
            "SELECT rolname AS name FROM pg_roles WHERE rolname = ANY(%s)",
            (list(WEB_API_ROLES),),
        )
    ]
    grantees = sql.SQL(", ").join([sql.SQL("PUBLIC"), *(sql.Identifier(r) for r in roles)])
    tables = sql.SQL(", ").join(sql.Identifier(schema, table) for table in TABLES)
    conn.execute(
        sql.SQL("REVOKE ALL PRIVILEGES ON TABLE {} FROM {}").format(tables, grantees)
    )


def exposed_tables(conn):
    """Report effective access by known web roles and explicit PUBLIC grants."""
    return conn.execute(
        """
        SELECT c.relname AS table_name, 'PUBLIC' AS role_name
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=current_schema() AND c.relname=ANY(%s)
          AND EXISTS (
            SELECT 1 FROM aclexplode(c.relacl) a WHERE a.grantee=0
          )
        UNION ALL
        SELECT c.relname, r.rolname
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN pg_roles r
        WHERE n.nspname=current_schema() AND c.relname=ANY(%s)
          AND r.rolname=ANY(%s)
          AND has_table_privilege(r.oid, c.oid,
              'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        ORDER BY 1, 2
        """,
        (list(TABLES), list(TABLES), list(WEB_API_ROLES)),
    ).fetchall()


def missing_invocation_paths(conn, workspace):
    return conn.execute(
        """SELECT id FROM runs WHERE workspace_id=%s AND EXISTS (
           SELECT 1 FROM jsonb_each(COALESCE(record->'steps', '{}'::jsonb))
           WHERE NOT (value ? 'path'))""", (workspace,)
    ).fetchall()


class Storage:
    def __init__(self, dsn, workspace, state_dir):
        self.dsn = dsn
        self.workspace = workspace
        if not workspace or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
            for c in workspace
        ):
            raise ValueError("Invalid workspace ID")
        self.directory = Path(state_dir)
        self.state_path = self.directory / f"{workspace}.json"
        self.lock_path = self.directory / f"{workspace}.lock"

    def connect(self):
        conn = psycopg.connect(supabase_connection_url(self.dsn), row_factory=dict_row, connect_timeout=5)
        # Text from a database that isn't UTF-8, such as SQL_ASCII, arrives
        # undecoded and would fail far from its cause. The server reports its
        # encoding when the session starts, so this check costs no round trip.
        encoding = conn.info.parameter_status("server_encoding")
        if encoding != "UTF8":
            conn.close()
            raise Diagnostic(
                "DATABASE_ENCODING_UNSUPPORTED",
                exit_code=1,
                expected="UTF8",
                found=encoding,
                hint="Create the Orcheo database with UTF8 encoding, for example createdb -E UTF8 -T template0.",
            )
        # Outside a transaction, so that no later rollback undoes them.
        conn.autocommit = True
        conn.execute(SESSION_SETTINGS)
        conn.autocommit = False
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        return conn

    @contextmanager
    def lock(self, timeout=15):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Host administration may run as root. New files must remain usable
        # by the service account that owns the state directory.
        try:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(fd, "r+b") as lock:
            if os.geteuid() == 0:
                info = os.fstat(lock.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise Diagnostic("HISTORY_STATE_UNREADABLE", exit_code=1)
                owner = self.directory.stat()
                if info.st_uid == 0 and owner.st_uid != 0:
                    os.fchown(lock.fileno(), owner.st_uid, owner.st_gid)
                    os.fchmod(lock.fileno(), 0o600)
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise Diagnostic("HISTORY_LOCK_TIMEOUT", exit_code=1)
                    time.sleep(0.025)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def state(self):
        try:
            value = parse_json(self.state_path.read_bytes())
            if not isinstance(value, dict) or set(value) != {
                "committed",
                "pending",
                "paused",
            }:
                raise ValueError
            return value
        except (FileNotFoundError, ValueError):
            # There is no history here to keep.
            return {"committed": None, "pending": None, "paused": True}
        except OSError:
            # The file may be intact, so nothing may be written over it.
            raise Diagnostic("HISTORY_STATE_UNREADABLE", exit_code=1) from None

    def save_state(self, state):
        fd, tmp = tempfile.mkstemp(dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as file:
                if os.geteuid() == 0:
                    owner = self.directory.stat()
                    os.fchown(file.fileno(), owner.st_uid, owner.st_gid)
                file.write(canonical(state))
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, self.state_path)
            directory = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def db_head(self, conn):
        row = conn.execute(
            "SELECT head FROM workspaces WHERE workspace_id=%s", (self.workspace,)
        ).fetchone()
        if not row:
            raise conflict("WORKSPACE_NOT_INITIALIZED")
        return row["head"]

    def verify(self, conn):
        state = self.state()
        head = self.db_head(conn)
        if state["pending"] is not None and head == state["pending"]:
            state = {**state, "committed": head, "pending": None}
            self.save_state(state)
        verified = state["pending"] is None and state["committed"] == head
        if not verified:
            state["paused"] = True
            self.save_state(state)
        return state, verified

    def migrate(self):
        with self.connect() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('orcheo-schema',0))"
            )
            conn.execute(SCHEMA)
            conn.execute(AUTH_SCHEMA)
            conn.execute(EVENTS_SCHEMA)
            conn.execute(TRIGGERS_SCHEMA)
            conn.execute(REMOTES_SCHEMA)
            conn.execute(WORKSPACE_SECRETS_SCHEMA)
            conn.execute(REMINDERS_SCHEMA)
            conn.execute(MAIL_ARRIVALS_SCHEMA)
            conn.execute(BACKGROUND_SCHEMA)
            protect_tables(conn)
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES (1), (2), (3), (4), (5), (6), (8) ON CONFLICT DO NOTHING"
            )
        # Backfill through the workspace history fence. Each workspace runs
        # its own migration with its own independently stored history head.
        with self.connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM workspaces WHERE workspace_id=%s", (self.workspace,)
            ).fetchone()
        if exists:
            with self.transaction() as (conn, _, _):
                rows = missing_invocation_paths(conn, self.workspace)
                legacy_secrets = conn.execute(
                    "SELECT 1 FROM workspace_secrets WHERE workspace_id=%s AND revoked LIMIT 1",
                    (self.workspace,),
                ).fetchone()
                deleted = conn.execute(
                    "SELECT id FROM recipes WHERE workspace_id=%s AND deleted_at IS NOT NULL",
                    (self.workspace,),
                ).fetchall()
                removed_connections = conn.execute(
                    "SELECT c.id FROM connections c WHERE c.workspace_id=%s "
                    "AND c.record->>'removed'='true' "
                    "AND NOT EXISTS (SELECT 1 FROM remote_credentials r "
                    "WHERE r.workspace_id=c.workspace_id AND r.connection_id=c.id) "
                    "AND NOT EXISTS (SELECT 1 FROM remote_sign_ins s "
                    "WHERE s.workspace_id=c.workspace_id AND s.connection_id=c.id)",
                    (self.workspace,),
                ).fetchall()
            if legacy_secrets or deleted or removed_connections:
                # Legacy deletions were already authorized. Fence the cleanup
                # through the same workspace history as ordinary deletions.
                with self.transaction(write=True) as (conn, _, _):
                    conn.execute(
                        "DELETE FROM workspace_secrets WHERE workspace_id=%s AND revoked",
                        (self.workspace,),
                    )
                    for row in removed_connections:
                        id = row["id"]
                        # Recheck under the workspace lock. Never discard an
                        # unrevoked sign-in during migration.
                        current = conn.execute(
                            "SELECT 1 FROM connections c WHERE c.workspace_id=%s AND c.id=%s "
                            "AND c.record->>'removed'='true' "
                            "AND NOT EXISTS (SELECT 1 FROM remote_credentials r "
                            "WHERE r.workspace_id=c.workspace_id AND r.connection_id=c.id) "
                            "AND NOT EXISTS (SELECT 1 FROM remote_sign_ins s "
                            "WHERE s.workspace_id=c.workspace_id AND s.connection_id=c.id)",
                            (self.workspace, id),
                        ).fetchone()
                        if current:
                            conn.execute("DELETE FROM aliases WHERE workspace_id=%s AND connection_id=%s",
                                         (self.workspace, id))
                            conn.execute("DELETE FROM remote_snapshots WHERE workspace_id=%s AND connection_id=%s",
                                         (self.workspace, id))
                            conn.execute("DELETE FROM connections WHERE workspace_id=%s AND id=%s",
                                         (self.workspace, id))
                    for row in deleted:
                        recipe = row["id"]
                        current = conn.execute(
                            "SELECT 1 FROM recipes WHERE workspace_id=%s AND id=%s AND deleted_at IS NOT NULL",
                            (self.workspace, recipe),
                        ).fetchone()
                        if not current:
                            continue
                        busy = conn.execute(
                            "SELECT 1 FROM runs WHERE workspace_id=%s AND recipe=%s "
                            "AND record->>'state' IN ('queued','running') UNION ALL "
                            "SELECT 1 FROM triggers WHERE workspace_id=%s AND record->>'recipe'=%s LIMIT 1",
                            (self.workspace, recipe, self.workspace, recipe),
                        ).fetchone()
                        if busy:
                            raise conflict("WORKFLOW_IN_USE")
                        purge_workflow(conn, self.workspace, recipe)
            if rows:
                from .compiler import invocation_path

                with self.transaction(write=True) as (conn, _, _):
                    for row in rows:
                        # Re-read under the write lock in case a worker
                        # completed a run since the inspection.
                        current = conn.execute(
                            "SELECT record FROM runs WHERE workspace_id=%s AND id=%s",
                            (self.workspace, row["id"]),
                        ).fetchone()
                        if current is None:
                            continue
                        current = current["record"]
                        for key, step in current.get("steps", {}).items():
                            step.setdefault("path", invocation_path(key))
                        conn.execute(
                            "UPDATE runs SET record=%s WHERE workspace_id=%s AND id=%s",
                            (Jsonb(current), self.workspace, row["id"]),
                        )
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES (7), (9), (10), (11), (12), (13), (%s) ON CONFLICT DO NOTHING",
                (SCHEMA_VERSION,),
            )

    def initialize(self, actor, token_hash, permissions, *, email=None, migrate=True,
                   key_permissions=None):
        if migrate:
            self.migrate()
        with self.lock(), self.connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM workspaces WHERE workspace_id=%s", (self.workspace,)
            ).fetchone()
            if existing or self.state_path.exists():
                raise conflict("WORKSPACE_ALREADY_INITIALIZED")
            head = {
                "workspace": self.workspace,
                "epoch": new_id(),
                "number": 0,
                "transaction": new_id(),
            }
            state = {"committed": None, "pending": head, "paused": False}
            conn.execute(
                "INSERT INTO workspaces VALUES (%s,%s)", (self.workspace, Jsonb(head))
            )
            conn.execute(
                "INSERT INTO grants(workspace_id,actor,token_hash,permissions,email,kind) VALUES (%s,%s,%s,%s,%s,%s)",
                (self.workspace, actor, token_hash, Jsonb(permissions), email, 'user' if email else 'service'),
            )
            if token_hash:
                conn.execute(
                    """INSERT INTO api_keys(workspace_id,id,actor,name,token_hash,permissions)
                       VALUES (%s,%s,%s,'Default',%s,%s)""",
                    (self.workspace, 'legacy:' + actor, actor, token_hash,
                     Jsonb(key_permissions) if key_permissions is not None else None),
                )
            self.save_state(state)
            conn.commit()
            self.save_state({**state, "committed": head, "pending": None})

    @contextmanager
    def transaction(
        self,
        *,
        write=False,
        execution=False,
        snapshot=False,
        session=None,
        locked=False,
    ):
        if not locked:
            with self.lock():
                with self.transaction(
                    write=write,
                    execution=execution,
                    snapshot=snapshot,
                    session=session,
                    locked=True,
                ) as value:
                    yield value
            return
        conn = session if session is not None else self.connect()
        try:
            state, verified = self.verify(conn)
            if not verified and (write or not snapshot):
                raise conflict("HISTORY_UNVERIFIED")
            if execution and state["paused"]:
                raise conflict("WORKSPACE_PAUSED")
            yield conn, state, verified
            if write:
                head = state["committed"]
                next_head = {
                    **head,
                    "number": head["number"] + 1,
                    "transaction": new_id(),
                }
                updated = conn.execute(
                    "UPDATE workspaces SET head=%s WHERE workspace_id=%s AND head=%s",
                    (Jsonb(next_head), self.workspace, Jsonb(head)),
                )
                if updated.rowcount != 1:
                    raise conflict("HISTORY_UNVERIFIED")
                self.save_state({**state, "pending": next_head})
                conn.commit()
                self.save_state({**state, "committed": next_head, "pending": None})
            else:
                conn.rollback()
        except BaseException:
            # A reserved head is intentionally retained after an uncertain
            # commit. The next session must observe its exact identity.
            try:
                conn.rollback()
            except psycopg.Error:
                pass
            raise
        finally:
            if session is None:
                conn.close()

    @contextmanager
    def execution_fence(self, *, exclusive=False):
        """Fence direct mailbox dispatch against workspace pause.

        This session lock spans provider I/O without holding the history lock
        or a database transaction. Pause takes it before the history lock.
        """
        conn = self.connect()
        try:
            conn.autocommit = True
            conn.execute("SET lock_timeout = '90000'")
            function = "pg_advisory_lock" if exclusive else "pg_advisory_lock_shared"
            conn.execute(
                f"SELECT {function}(hashtextextended(%s, 0))",
                (f"orcheo-mail-execution:{self.workspace}",),
            )
            yield
        finally:
            conn.close()

    def pause(self, authorize, paused):
        # Reject unauthorized callers before they can wait on active sends.
        with self.transaction(snapshot=True) as (conn, _, _):
            authorize(conn)
        with self.execution_fence(exclusive=True), self.lock(), self.connect() as conn:
            state, verified = self.verify(conn)
            authorize(conn)
            if not paused and not verified:
                raise conflict("HISTORY_UNVERIFIED")
            # Pause is persisted on the independent volume before audit.
            if paused:
                self.save_state({**state, "paused": True})
            if verified:
                conn.rollback()
                with self.transaction(write=True, session=conn, locked=True) as (
                    tx,
                    current,
                    _,
                ):
                    self.audit(tx, authorize(tx), "pause" if paused else "resume")
                    current["paused"] = paused
                    tx.execute("SELECT pg_notify(%s, '')", (SCHEDULE_CHANNEL,))
            return {"paused": paused, "verified": verified}

    def acknowledge_loss(self, authorize, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise Diagnostic("LOSS_REASON_REQUIRED")
        # Caller must hold the host execution slot and quiesce other sessions.
        with self.lock(), self.connect() as conn:
            state, verified = self.verify(conn)
            actor = authorize(conn)
            if verified or not state["paused"]:
                raise conflict("HISTORY_NOT_LOST")
            head = {
                "workspace": self.workspace,
                "epoch": new_id(),
                "number": 0,
                "transaction": new_id(),
            }
            # Only the runs to change, without their payloads, which together
            # can exceed the service's memory.
            rows = conn.execute(
                "SELECT id, record - 'inputs' - 'outputs' AS record FROM runs "
                "WHERE workspace_id=%s AND record->>'state' IN ('queued','running','unknown')",
                (self.workspace,),
            ).fetchall()
            from datetime import datetime, timezone

            finished = []
            for row in rows:
                run = row["record"]
                if run["state"] in ("queued", "running"):
                    finished.append(run)
                    run["state"] = "unknown"
                    run["finished"] = datetime.now(timezone.utc).isoformat()
                # A run that already ended unknown keeps its end time, and
                # gains the history-loss diagnostic only once.
                if not any(d.get("code") == "HISTORY_LOSS" for d in run["diagnostics"]):
                    run["diagnostics"].append({"code": "HISTORY_LOSS"})
                for step in run["steps"].values():
                    if step["state"] == "dispatching":
                        step["state"] = "unknown"
                # Merged over the stored record, which keeps its payloads.
                conn.execute(
                    "UPDATE runs SET record=record || %s WHERE workspace_id=%s AND id=%s",
                    (Jsonb(run), self.workspace, row["id"]),
                )
            conn.execute(
                "DELETE FROM run_publications WHERE workspace_id=%s", (self.workspace,)
            )
            self.audit(conn, actor, "acknowledge-loss", reason=reason)
            conn.execute(
                "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
                (Jsonb(head), self.workspace),
            )
            # Events follow the new head, so they belong to the new epoch.
            for run in finished:
                record_event(conn, self.workspace, run_finished(run, run["finished"]))
            # A sender may redeliver a webhook whose run the restore lost, and
            # the new epoch would give it a new request key.
            pause_triggers(conn, self.workspace, "HISTORY_LOSS")
            self.save_state(
                {"committed": state["committed"], "pending": head, "paused": True}
            )
            conn.commit()
            self.save_state({"committed": head, "pending": None, "paused": True})
            return {"epoch": head["epoch"], "paused": True}

    def audit(self, conn, actor, action, **details):
        conn.execute(
            "INSERT INTO audit(workspace_id,id,record) VALUES (%s,%s,%s)",
            (
                self.workspace,
                new_id(),
                Jsonb({"actor": actor, "action": action, **details}),
            ),
        )
