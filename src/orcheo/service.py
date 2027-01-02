"""Workspace-scoped private service operations."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import hmac
import importlib.metadata
import platform
import re
import secrets
import time
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet
import psycopg
from psycopg.types.json import Jsonb

from . import bundled, github_pr, mailbox_integration, stalwart
from .background import enqueue, retire
from .catalog import Catalog
from .compiler import (
    Compiler,
    approval,
    check_lock,
    compile_locked,
    compile_source,
    compiler_leaves,
    flat_steps,
    graph_path,
    invocation_path,
    preview,
    effective_inputs,
    write_set,
    write_limits,
)
from .core import (
    Diagnostic,
    PermissionDenied,
    canonical,
    conflict,
    digest,
    new_id,
    source_digest,
)
from .events import (
    FINAL_STATES,
    Poller,
    Waits,
    check_query,
    expired as events_expired,
    notification_marker,
    prune as prune_events,
    read_events,
    record_event,
    run_finished,
)
from .reminders import Reminders
from .mail_arrivals import MailArrivals
from .workspace_secrets import WorkspaceSecrets
from .mcp import get_profile
from .remotes import Remotes, is_remote, safe_remote
from .runtime import test_fixtures
from .schemas import caller_checks
from .storage import Storage, purge_workflow
from .mail_scope import managed_trigger, visible as mail_visible, visible_reference
from .triggers import Triggers, clear_drain, pause_for_run
from .triggers import expired as firings_expired
from .triggers import prune as prune_firings


RUN_STATES = ("queued", "running", "succeeded", "failed", "cancelled", "unknown")
PERMISSIONS = ("read", "publish", "execute", "administer")
# How many expired runs one hold of the workspace lock strips, and how long the
# lock is then left free, so that whoever waits for it gets it.
EXPIRY_BATCH = 50
EXPIRY_PAUSE = 0.05


class MCPToken(str):
    """A bearer token presented at the MCP endpoint.

    Tokens issued to OAuth clients are accepted only there, so the MCP
    endpoint marks the tokens it forwards to service operations.
    """


def now():
    return datetime.now(timezone.utc).isoformat()


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def check_grant_token(token):
    """Validate a newly supplied token before storing its hash."""
    if not isinstance(token, str) or not 32 <= len(token) <= 1024 or any(
        char.isspace() for char in token
    ):
        raise Diagnostic("INVALID_GRANT_TOKEN")


def runtime_id():
    root = Path(__file__).parent
    dependencies = sorted(
        (item.metadata["Name"], item.version)
        for item in importlib.metadata.distributions()
    )
    files = [
        (str(path.relative_to(root)), hashlib.sha256(path.read_bytes()).hexdigest())
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.suffix in (".py", ".json")
    ]
    return digest(
        {
            "python": platform.python_version(),
            "dependencies": dependencies,
            "files": files,
        }
    )


def safe_connection(record):
    if is_remote(record):
        return safe_remote(record)
    return ({"kind": "builtin"} if bundled.is_builtin(record) else {}) | {
        key: record[key]
        for key in (
            "id",
            "package",
            "policyVersion",
            "enabled",
            "allowedTools",
            "policy",
        )
    }


class Service:
    def __init__(
        self,
        storage: Storage,
        encryption_key,
        profiles=None,
        *,
        runtime=None,
        retention_seconds=604800,
        run_timeout=600,
        tool_concurrency=8,
        credential_key=None,
        public_url=None,
        oauth_clients=(),
    ):
        self.storage = storage
        # Set only by the explicit local development entry points.
        self.development = False
        self.shared_workspaces = False
        self.key_usage_seen = OrderedDict()
        self.key_usage_lock = threading.Lock()
        self.workspace = storage.workspace
        self.cipher = Fernet(encryption_key)
        key = (
            encryption_key.encode()
            if isinstance(encryption_key, str)
            else encryption_key
        )
        self.lock_key = hashlib.sha256(b"orcheo-lock-v1:" + key).digest()
        self.profiles = profiles if profiles is not None else {}
        self.runtime = runtime or runtime_id()
        self.retention_seconds = retention_seconds
        # The API replaces this with its notifier, which wakes waiters as
        # soon as an event commits.
        self.events_waiter = Poller()
        # And this with its limit on requests that wait.
        self.waits = Waits()
        self.triggers = Triggers(self)
        self.reminders = Reminders(self)
        self.mail_arrivals = MailArrivals(self)
        self.remotes = Remotes(
            self, credential_key, public_url, clients=oauth_clients
        )
        self.workspace_secrets = WorkspaceSecrets(self)
        self.run_timeout = run_timeout
        self.tool_concurrency = tool_concurrency
        if retention_seconds < 0 or not 1 <= run_timeout <= 3600 or not 1 <= tool_concurrency <= 100:
            raise ValueError("Invalid retention period or run deadline")

    def caller(self, conn, token):
        """Resolve a key or session against the actor's current permissions."""
        hashed = token_hash(token)
        row = conn.execute(
            """SELECT g.actor, g.permissions, k.permissions AS key_permissions
               FROM api_keys k JOIN grants g USING (workspace_id, actor)
               WHERE k.workspace_id=%s AND k.token_hash=%s AND k.revoked IS NULL""",
            (self.workspace, hashed),
        ).fetchone()
        if row:
            return {"actor": row["actor"], "permissions": self.key_permissions(row)}
        session = conn.execute(
            """
            SELECT g.actor, g.permissions, s.client_id,
                k.permissions AS key_permissions, COALESCE(s.access_scopes, s.scopes) AS scopes
            FROM auth_sessions s
            JOIN grants g ON g.workspace_id=s.workspace_id AND g.actor=s.actor
            JOIN workspaces w ON w.workspace_id=s.workspace_id
            LEFT JOIN api_keys k ON k.workspace_id=s.workspace_id AND k.actor=s.actor
                AND k.token_hash=s.token_hash AND k.revoked IS NULL
            WHERE s.workspace_id=%s AND s.access_hash=%s AND s.revoked IS NULL
              AND s.access_expires > clock_timestamp()
              AND s.expires > clock_timestamp()
              AND s.epoch = w.head->>'epoch'
              AND (g.email = s.email OR k.id IS NOT NULL)
            """,
            (self.workspace, hashed),
        ).fetchone()
        if not session or (session["client_id"] and not isinstance(token, MCPToken)):
            raise conflict("ACCESS_DENIED")
        permissions = self.key_permissions(session)
        if session["scopes"] is not None:
            permissions = [p for p in permissions if p in session["scopes"]]
        return {"actor": session["actor"], "permissions": permissions}

    @staticmethod
    def key_permissions(row):
        """A key can only use permissions its owner still has."""
        scopes = row["key_permissions"]
        return [p for p in row["permissions"] if scopes is None or p in scopes]

    def record_key_use(self, token):
        """Record advisory usage outside the workspace history transaction."""
        hashed = token_hash(token)
        now = time.monotonic()
        with self.key_usage_lock:
            if now - self.key_usage_seen.get(hashed, float("-inf")) < 60:
                return
            self.key_usage_seen[hashed] = now
            self.key_usage_seen.move_to_end(hashed)
            if len(self.key_usage_seen) > 4096:
                self.key_usage_seen.popitem(last=False)
        try:
            with self.storage.connect() as conn:
                conn.execute(
                    """INSERT INTO api_key_usage(workspace_id,key_id,last_used)
                       SELECT k.workspace_id,k.id,clock_timestamp() FROM api_keys k
                       WHERE k.workspace_id=%s AND k.revoked IS NULL AND
                         (k.token_hash=%s OR EXISTS (
                           SELECT 1 FROM auth_sessions s JOIN workspaces w USING (workspace_id)
                           WHERE s.workspace_id=k.workspace_id AND s.actor=k.actor
                             AND s.token_hash=k.token_hash AND s.access_hash=%s
                             AND s.revoked IS NULL AND s.access_expires > clock_timestamp()
                             AND s.expires > clock_timestamp() AND s.epoch=w.head->>'epoch'))
                       ON CONFLICT(workspace_id,key_id) DO UPDATE SET last_used=excluded.last_used
                       WHERE api_key_usage.last_used < excluded.last_used - interval '1 minute'""",
                    (self.workspace, hashed, hashed),
                )
        except psycopg.Error:
            # Usage is advisory and must not interrupt an operation.
            with self.key_usage_lock:
                self.key_usage_seen.pop(hashed, None)

    def identify(self, token):
        """Return the caller's actor and permissions, even while history is
        unverified, so that a client can learn what it may do."""
        with self.storage.transaction(snapshot=True) as (conn, _, _):
            grant = self.caller(conn, token)
            return {
                "actor": grant["actor"],
                "permissions": sorted(grant["permissions"]),
            }

    def authorize(self, conn, token, permission):
        row = self.caller(conn, token)
        if permission not in row["permissions"]:
            raise PermissionDenied
        return row["actor"]

    def authorize_ahead(self, token, permission):
        """Refuse a caller before doing the work their request asks for.

        This takes no workspace lock, so that the work isn't done under it and
        refused callers don't queue for it. The operation authorizes again
        under the lock.
        """
        with self.storage.connect() as conn:
            self.authorize(conn, token, permission)

    def grant_valid(self, conn, actor):
        row = conn.execute(
            "SELECT permissions FROM grants WHERE workspace_id=%s AND actor=%s",
            (self.workspace, actor),
        ).fetchone()
        return row and "execute" in row["permissions"]

    def encrypt(self, value):
        return self.cipher.encrypt(canonical(value)).decode()

    def decrypt(self, value):
        from .core import parse_json

        return parse_json(self.cipher.decrypt(value.encode()))

    def catalog(self, conn, remote=True):
        """The workspace catalog: bundled and registered packages, and with
        `remote`, every remote snapshot, recommending each connection's
        latest listing."""
        # Every workspace shares `packages`, so it holds only public
        # manifests. A remote package's listings are private to its
        # workspace and come from its own snapshots; any remote row an
        # earlier version stored here is ignored.
        stored = conn.execute(
            "SELECT manifest FROM packages WHERE manifest->>'kind' IS DISTINCT FROM 'remote'"
        ).fetchall()
        catalog = Catalog()
        catalog.local_manifests = set()
        catalog.local_recommended = {}
        for row in stored:
            manifest = row["manifest"]
            # Older releases stored the retired local GitHub manifests here.
            # Historical locks carry their own manifests for offline inspection.
            if manifest["package"] == "github" and manifest["version"] in ("1.0.0", "1.1.0"):
                continue
            catalog.local_manifests.add(digest(manifest))
            catalog.local_variants.setdefault(manifest["package"], {})[manifest["version"]] = digest(manifest)
            catalog.local_recommended.setdefault(manifest["package"], manifest["version"])
            # Preserve a legacy manifest even when a shipped version has the
            # same name. Built-ins retain the canonical entry in the catalog.
            if bundled.reserved(manifest["package"], manifest["version"]):
                catalog.add_variant(manifest)
            else:
                catalog.register(manifest)
                catalog.recommended.setdefault(manifest["package"], manifest["version"])
        for row in conn.execute(
            "SELECT package,version FROM recommendations WHERE workspace_id=%s",
            (self.workspace,),
        ):
            if not bundled.reserved(row["package"]):
                catalog.recommended[row["package"]] = row["version"]
            catalog.local_recommended[row["package"]] = row["version"]
        if remote:
            self.remotes.catalog(conn, catalog)
        # Snapshot the aliases as well as the manifests: an old local profile
        # can own a built-in alias, or use a different alias for the same package.
        catalog.bindings = {
            name: {"kind": "builtin", "package": name, "version": bundled.version(name)}
            for name in bundled.SERVERS
        }
        for row in conn.execute(
            "SELECT a.alias,c.record FROM aliases a JOIN connections c "
            "ON c.workspace_id=a.workspace_id AND c.id=a.connection_id WHERE a.workspace_id=%s",
            (self.workspace,),
        ):
            record = row["record"]
            package = record["package"]
            binding = {"kind": "remote" if is_remote(record) else "local", "package": package,
                       "version": catalog.local_recommended.get(package) or catalog.recommended.get(package)}
            if is_remote(record):
                binding["digest"] = catalog.remote_bindings.get(record["id"])
            catalog.bindings[row["alias"]] = binding
        return catalog

    def sign_lock(self, lock):
        unsigned = {
            key: value for key, value in lock.items() if key != "serviceSignature"
        }
        return hmac.new(self.lock_key, canonical(unsigned), hashlib.sha256).hexdigest()

    def issued(self, lock):
        """Whether this service signed `lock`, so that its manifests and plan
        are ones the workspace made."""
        signature = lock.get("serviceSignature")
        return isinstance(signature, str) and hmac.compare_digest(
            signature.encode(), self.sign_lock(lock).encode()
        )

    def register_package(self, token, manifest, recommend=False):
        from jsonschema import Draft202012Validator

        self.authorize_ahead(token, "administer")
        try:
            package, version, tools = (
                manifest["package"],
                manifest["version"],
                manifest["tools"],
            )
            if (
                # Remote manifests come only from a connection's own listing.
                manifest.get("kind") == "remote"
                or not isinstance(package, str)
                or not re.fullmatch(r"[a-z][a-z0-9_-]*", package)
                or not isinstance(version, str)
                or not tools
            ):
                raise ValueError
            for name, contract in tools.items():
                if (
                    not isinstance(name, str)
                    or not name
                    or contract["effect"] not in ("read", "write")
                ):
                    raise ValueError
                if not all(
                    isinstance(contract.get(key), str) and contract[key]
                    for key in ("summary", "example", "policy")
                ):
                    raise ValueError
                if contract["decoder"] not in (
                    "release",
                    "text",
                    "json",
                ) or not re.fullmatch(r"[0-9a-f]{64}", contract["upstreamFingerprint"]):
                    raise ValueError
                Draft202012Validator.check_schema(contract["arguments"])
                Draft202012Validator.check_schema(contract["result"])
                if contract["arguments"].get("type") != "object" or not isinstance(
                    contract["arguments"].get("properties"), dict
                ):
                    raise ValueError
        except Exception:
            raise Diagnostic("INVALID_PACKAGE_MANIFEST") from None
        if bundled.reserved(package):
            raise conflict("PACKAGE_NAME_IN_USE", package=package)
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.authorize(conn, token, "administer")
            if any(
                is_remote(row["record"])
                and not row["record"].get("removed")
                and row["record"]["package"] == package
                for row in conn.execute(
                    "SELECT record FROM connections WHERE workspace_id=%s",
                    (self.workspace,),
                )
            ):
                raise conflict("PACKAGE_NAME_IN_USE", package=package)
            catalog = self.catalog(conn)
            catalog.register(manifest)
            conn.execute(
                "INSERT INTO packages VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (package, version, Jsonb(manifest)),
            )
            stored = conn.execute(
                "SELECT manifest FROM packages WHERE package=%s AND version=%s",
                (package, version),
            ).fetchone()
            if stored["manifest"] != manifest:
                raise conflict("IMMUTABLE_PACKAGE")
            if recommend:
                conn.execute(
                    "INSERT INTO recommendations VALUES (%s,%s,%s) ON CONFLICT(workspace_id,package) DO UPDATE SET version=excluded.version",
                    (self.workspace, package, version),
                )
            self.storage.audit(
                conn, actor, "package-register", package=package, version=version
            )
            return {
                "package": package,
                "version": version,
                "manifestDigest": digest(manifest),
            }

    def connection(self, conn, connection_id):
        row = conn.execute(
            "SELECT record FROM connections WHERE workspace_id=%s AND id=%s",
            (self.workspace, connection_id),
        ).fetchone()
        if row:
            return row["record"]
        name = bundled.name_for_id(connection_id)
        if name:
            return bundled.connection_for(name)
        if not row:
            if self.connection_was_removed(conn, connection_id):
                raise conflict("CONNECTION_REMOVED", connection=connection_id)
            raise conflict("CONNECTION_UNAVAILABLE")

    def connection_was_removed(self, conn, connection_id):
        """Keep old pins and configuration files from reusing a removed ID."""
        return bool(conn.execute(
            "SELECT 1 FROM audit WHERE workspace_id=%s AND record->>'action'='connection-remove' "
            "AND record->>'connection'=%s LIMIT 1",
            (self.workspace, connection_id),
        ).fetchone())

    def aliases(self, conn):
        aliases = {
            row["alias"]: row["connection_id"]
            for row in conn.execute(
                "SELECT alias,connection_id FROM aliases WHERE workspace_id=%s",
                (self.workspace,),
            )
        }
        # Preserve existing aliases when upgrading an installation.
        for name in bundled.SERVERS:
            aliases.setdefault(name, bundled.connection_id(name))
        return aliases

    def connections(self, token):
        with self.storage.transaction() as (conn, _, _):
            grant = self.caller(conn, token)
            if "read" not in grant["permissions"]:
                raise PermissionDenied
            admin = "administer" in grant["permissions"]
            statuses = self.remotes.statuses(conn)
            active_secrets = {
                row["id"] for row in conn.execute(
                    "SELECT id FROM workspace_secrets WHERE workspace_id=%s "
                    "AND NOT revoked AND sealed IS NOT NULL", (self.workspace,)
                )
            } if admin else set()
            def bound_secret(value):
                return isinstance(value, str) and value in active_secrets

            result = []
            for alias, id in sorted(self.aliases(conn).items()):
                record = self.connection(conn, id)
                if is_remote(record):
                    result.append({**self.remotes.view(conn, record, statuses), "alias": alias})
                else:
                    view = {"alias": alias, **safe_connection(record)}
                    name = record.get("profile")
                    profile = self.profiles.get(name, {}) if isinstance(name, str) else {}
                    if admin and bundled.is_builtin(record) and record["package"] == "inference":
                        view.update(secretBindable=True, secretId=record.get("secretId"),
                                    secretBindingStatus={"required": 1, "bound": int(
                                        bound_secret(record.get("secretId")))})
                    elif admin and not bundled.is_builtin(record) and "credentialRequirements" in profile:
                        bindings = record.get("secretBindings", {})
                        required = [item["env"] for item in profile["credentialRequirements"]
                                    if item["required"]]
                        view.update(secretBindable=True, secretRequirements=[
                            {**item, "secretId": bindings.get(item["env"])}
                            for item in profile["credentialRequirements"]
                        ], secretBindingStatus={"required": len(required), "bound": sum(
                            bound_secret(bindings.get(env)) for env in required)})
                    elif admin and not bundled.is_builtin(record) and profile.get("credentialEnv"):
                        view.update(secretBindable=True, secretId=record.get("secretId"),
                                    secretMigrationRequired=bool(record.get("credentialRef")),
                                    secretBindingStatus={"required": 1, "bound": int(
                                        not record.get("credentialRef")
                                        and bound_secret(record.get("secretId")))})
                    result.append(view)
            return result

    def head(self, conn, recipe):
        row = conn.execute(
            "SELECT head FROM recipes WHERE workspace_id=%s AND id=%s",
            (self.workspace, recipe),
        ).fetchone()
        return row["head"] if row else "new"

    def workflow(self, conn, recipe):
        row = conn.execute(
            "SELECT head, deleted_at, generation FROM recipes WHERE workspace_id=%s AND id=%s",
            (self.workspace, recipe),
        ).fetchone()
        if not row:
            raise conflict("WORKFLOW_NOT_FOUND")
        return row

    def require_workflow(self, conn, recipe):
        row = self.workflow(conn, recipe)
        if row["deleted_at"] is not None:
            raise conflict("WORKFLOW_DELETED")
        return row

    def workflow_status(self, token, recipe):
        with self.storage.transaction() as (conn, _, _):
            self.authorize(conn, token, "read")
            row = self.workflow(conn, recipe)
            return {"recipe": recipe, "head": row["head"],
                    "deletedAt": row["deleted_at"].isoformat() if row["deleted_at"] else None}

    def _workflow_deletion(self, conn, actor, recipe, token):
        self.require_workflow(conn, recipe)
        rows = conn.execute(
            "SELECT record FROM triggers WHERE workspace_id=%s AND record->>'recipe'=%s ORDER BY id",
            (self.workspace, recipe),
        ).fetchall()
        triggers = [row["record"] for row in rows]
        # A foreign schedule is private. An owned schedule must first be closed
        # through signed mail cancellation, even when its run has finished.
        if any("mailConnection" in t and (not mail_visible(t, actor) or not t.get("mailClosed"))
               for t in triggers):
            raise conflict("WORKFLOW_IN_USE")
        if any("mailConnection" in t for t in triggers):
            self.authorize(conn, token, "read")
        if triggers:
            self.authorize(conn, token, "execute")
        running = conn.execute(
            "SELECT count(*) AS total, count(*) FILTER (WHERE "
            + visible_reference("runs.workspace_id", "runs.record->>'trigger'") + ") AS visible "
            "FROM runs WHERE workspace_id=%s AND recipe=%s "
            "AND record->>'state' IN ('queued','running')",
            (actor, self.workspace, recipe),
        ).fetchone()
        if running["visible"]:
            raise conflict("WORKFLOW_RUNS_ACTIVE", count=running["visible"])
        if running["total"]:
            raise conflict("WORKFLOW_IN_USE")
        private = conn.execute(
            "SELECT count(*) FILTER (WHERE NOT " + visible_reference("r.workspace_id", "r.record->>'trigger'") +
            " AND NOT EXISTS (SELECT 1 FROM triggers t WHERE t.workspace_id=r.workspace_id "
            "AND t.id=r.record->>'trigger' AND t.record->>'deleted'='true')) AS hidden, "
            "count(*) FILTER (WHERE EXISTS (SELECT 1 FROM triggers t WHERE t.workspace_id=r.workspace_id "
            "AND t.id=r.record->>'trigger' AND t.record ? 'mailConnection' "
            "AND NOT (t.record ? 'deleted'))) AS managed "
            "FROM runs r WHERE r.workspace_id=%s AND r.recipe=%s",
            (actor, self.workspace, recipe),
        ).fetchone()
        if private["hidden"]:
            raise conflict("WORKFLOW_IN_USE")
        if private["managed"]:
            self.authorize(conn, token, "read")
        revisions = [r["id"] for r in conn.execute(
            "SELECT id FROM revisions WHERE workspace_id=%s AND recipe=%s ORDER BY id",
            (self.workspace, recipe),
        )]
        runs = [r["id"] for r in conn.execute(
            "SELECT id FROM runs WHERE workspace_id=%s AND recipe=%s ORDER BY id",
            (self.workspace, recipe),
        )]
        return triggers, revisions, runs

    def _deletion_signature(self, actor, recipe, records):
        content = ["workflow-delete-v2", self.workspace, actor, recipe, records]
        return hmac.new(self.lock_key, canonical(content), hashlib.sha256).hexdigest()

    def preview_workflow_deletion(self, token, recipe):
        with self.storage.transaction() as (conn, _, _):
            actor = self.authorize(conn, token, "publish")
            records = self._workflow_deletion(conn, actor, recipe, token)
            triggers, revisions, runs = records
            return {"triggerCount": len(triggers), "revisionCount": len(revisions), "runCount": len(runs),
                    "confirmation": self._deletion_signature(actor, recipe, records)}

    def delete_workflow(self, token, recipe, confirmation=None):
        # The workspace lock serializes this with submissions and trigger changes.
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.authorize(conn, token, "publish")
            records = self._workflow_deletion(conn, actor, recipe, token)
            triggers, _, _ = records
            if confirmation is not None:
                expected = self._deletion_signature(actor, recipe, records)
                if not isinstance(confirmation, str) or not hmac.compare_digest(confirmation, expected):
                    raise conflict("WORKFLOW_DELETE_CHANGED")
            elif triggers:
                raise conflict("WORKFLOW_DELETE_CONFIRMATION", count=len(triggers))
            for trigger in triggers:
                if "mailConnection" in trigger:
                    self.triggers.delete_managed_record(conn, actor, trigger)
                else:
                    self.triggers.delete_record(conn, actor, trigger["id"])
            purge_workflow(conn, self.workspace, recipe)
            self.storage.audit(conn, actor, "workflow-delete", recipe=recipe)
            return {"recipe": recipe, "deleted": True}

    def revision(self, conn, recipe, revision):
        row = conn.execute(
            "SELECT record FROM revisions WHERE workspace_id=%s AND recipe=%s AND id=%s",
            (self.workspace, recipe, revision),
        ).fetchone()
        if not row:
            raise conflict("REVISION_NOT_FOUND")
        return row["record"]

    def revisions(self, conn):
        return [
            row["record"]
            for row in conn.execute(
                "SELECT v.record FROM revisions v JOIN recipes r "
                "ON r.workspace_id=v.workspace_id AND r.id=v.recipe "
                "WHERE v.workspace_id=%s AND r.deleted_at IS NULL", (self.workspace,)
            )
        ]

    def history(self, token, recipe):
        with self.storage.transaction() as (conn, _, _):
            self.authorize(conn, token, "read")
            rows = conn.execute(
                "SELECT record FROM revisions WHERE workspace_id=%s AND recipe=%s ORDER BY created DESC",
                (self.workspace, recipe),
            ).fetchall()
            return [
                {
                    key: row["record"][key]
                    for key in ("recipe", "revision", "parent", "created", "author")
                }
                for row in rows
            ]

    def get_revision(self, token, recipe, revision):
        with self.storage.transaction() as (conn, _, _):
            self.authorize(conn, token, "read")
            return self.revision(conn, recipe, revision)

    def recipes(self, token, include_deleted=False):
        with self.storage.transaction() as (conn, _, _):
            actor = self.authorize(conn, token, "read")
            rows = conn.execute(
                """
                SELECT r.id, r.head, r.deleted_at, h.record->>'created' AS created,
                    h.record->>'author' AS author, h.record->'lock'->'plan' AS plan,
                    (SELECT count(*) FROM revisions v
                        WHERE v.workspace_id=r.workspace_id AND v.recipe=r.id) AS revisions,
                    (SELECT jsonb_build_object('id', u.id, 'revision', u.revision,
                            'state', u.record->>'state', 'created', u.record->>'created')
                        FROM runs u WHERE u.workspace_id=r.workspace_id AND u.recipe=r.id
                          AND """ + visible_reference("u.workspace_id", "u.record->>'trigger'") + """
                        ORDER BY u.created DESC, u.id DESC LIMIT 1) AS last_run
                FROM recipes r JOIN revisions h
                    ON h.workspace_id=r.workspace_id AND h.recipe=r.id AND h.id=r.head
                WHERE r.workspace_id=%s AND r.deleted_at IS NULL ORDER BY r.id
                """,
                (actor, self.workspace),
            ).fetchall()
            return [
                {
                    "recipe": row["id"],
                    "head": row["head"],
                    "revisions": row["revisions"],
                    "updated": row["created"],
                    "author": row["author"],
                    "steps": len(row["plan"]["route"]),
                    "writeSet": write_set(row["plan"]),
                    "lastRun": row["last_run"],
                    **({"deletedAt": row["deleted_at"].isoformat()} if row["deleted_at"] else {}),
                }
                for row in rows
            ]

    def preview_revision(self, token, recipe, revision, inputs=None):
        """Preview a published revision exactly as `orcheo preview` would.

        The approval is derived from the stored source and published lock, so
        it names only this revision. Readiness reports whether the revision
        currently has the evidence and bindings that a submission requires.
        """
        with self.storage.transaction() as (conn, _, _):
            self.authorize(conn, token, "read")
            record = self.revision(conn, recipe, revision)
            try:
                self.executable(conn, record)
                readiness = {"executable": True}
            except Diagnostic as exc:
                readiness = {"executable": False, "blocked": exc.data}
            head = self.head(conn, recipe)
        compiled = compile_locked(record["source"], "workflow.py", record["lock"])
        # The caller chooses the inputs matched against the recipe's patterns.
        with caller_checks():
            previewed = preview(compiled, inputs, record["lock"])
        return {
            **previewed,
            "revision": revision,
            "head": head == revision,
            "readiness": readiness,
        }

    def verify_base(self, conn, recipe, base):
        row = conn.execute(
            "SELECT deleted_at FROM recipes WHERE workspace_id=%s AND id=%s",
            (self.workspace, recipe),
        ).fetchone()
        if row and row["deleted_at"] is not None:
            # A new publication may reuse the name. Historical revisions
            # remain readable and belong to the previous generation.
            if base == "new":
                return
            raise conflict("WORKFLOW_DELETED")
        head = self.head(conn, recipe)
        if base != head:
            raise conflict("STALE_BASE", currentRevision=head)

    def pin_for(self, conn, catalog, selector):
        package = selector["tool"].partition(".")[0]
        alias = selector.get("connection", package)
        connection_id = self.aliases(conn).get(alias)
        if not connection_id:
            raise conflict("CONNECTION_UNAVAILABLE", connection=alias)
        binding = self.connection(conn, connection_id)
        if is_remote(binding):
            return self.remote_pin(conn, catalog, selector, alias, binding)
        if binding.get("package") == "github":
            raise conflict("PIN_CONFLICT", connectionId=binding["id"])
        if binding["package"] != package:
            raise conflict("TOOL_NOT_PERMITTED")
        if not bundled.is_builtin(binding) and not isinstance(binding.get("profile"), str):
            raise conflict("SERVER_PROFILE_MISSING", connectionId=binding["id"])
        if bundled.is_builtin(binding):
            manifest, contract = catalog.resolve(selector["tool"], selector.get("version") or bundled.version(package))
        else:
            # Local connections use their workspace's historical recommendation
            # and stored manifest, including collisions with shipped versions.
            version = (selector.get("version") or catalog.local_recommended.get(package)
                       or catalog.recommended.get(package))
            row = conn.execute(
                "SELECT manifest FROM packages WHERE package=%s AND version=%s AND manifest->>'kind' IS DISTINCT FROM 'remote'",
                (package, version),
            ).fetchone()
            manifest_digest = digest(row["manifest"]) if row else None
            manifest, contract = catalog.resolve(selector["tool"], version, manifest_digest)
        if bundled.is_builtin(binding) and (
            manifest["version"] != bundled.version(binding["package"]) or contract["effect"] != "write"
        ):
            raise conflict("PIN_CONFLICT", connectionId=binding["id"])
        if selector["tool"] not in binding["allowedTools"]:
            raise conflict("TOOL_NOT_PERMITTED")
        fingerprint = binding["contracts"].get(selector["tool"])
        if not fingerprint:
            raise conflict("CONTRACT_NOT_CURATED")
        if contract.get("upstreamFingerprint", fingerprint) != fingerprint:
            raise conflict("CONTRACT_PACKAGE_MISMATCH")
        frozen = conn.execute(
            "SELECT fingerprint FROM package_contracts WHERE package=%s AND version=%s AND tool=%s",
            (package, manifest["version"], selector["tool"]),
        ).fetchone()
        # What a release froze for a package of the bundled server's name says
        # nothing about the server this one ships.
        if (
            frozen
            and not bundled.is_builtin(binding)
            and frozen["fingerprint"] != fingerprint
        ):
            raise conflict("CONTRACT_PACKAGE_MISMATCH")
        return {
            "version": manifest["version"],
            "manifestDigest": digest(manifest),
            "connection": alias,
            "connectionId": connection_id,
            "policyVersion": binding["policyVersion"],
            "contractFingerprint": fingerprint,
        }

    def remote_pin(self, conn, catalog, selector, alias, binding):
        """Pin a remote tool to the connection's latest listing. A remote
        tool has no package version: the step pins its fingerprint."""
        package = selector["tool"].partition(".")[0]
        if binding["package"] != package:
            raise conflict("TOOL_NOT_PERMITTED", tool=selector["tool"])
        if github_pr.oauth_disabled(binding, selector["tool"]):
            raise conflict("TOOL_NOT_PERMITTED", tool=selector["tool"])
        if not binding["enabled"]:
            raise conflict("CONNECTION_UNAVAILABLE", connection=alias)
        mailbox_integration.check_record(binding, self.workspace)
        if "directMailbox" in binding:
            stalwart.checked(binding, self.workspace)
        # The connection's own listing, which the catalog needn't recommend.
        latest = self.remotes.latest(conn, binding["id"])
        if not latest:
            raise Diagnostic("UNKNOWN_TOOL", tool=selector["tool"], packageVersion=None)
        manifest, contract = catalog.resolve(selector["tool"], latest["version"])
        return {
            "version": manifest["version"],
            "manifestDigest": digest(manifest),
            "connection": alias,
            "connectionId": binding["id"],
            "policyVersion": binding["policyVersion"],
            "contractFingerprint": contract["upstreamFingerprint"],
            **({"mailbox": binding["mailbox"]} if "mailbox" in binding else {}),
            **({"directMailbox": binding["directMailbox"]} if "directMailbox" in binding else {}),
        }

    def check_pin(self, conn, step, *, allow_disabled=False):
        pin = step["pin"]
        binding = self.connection(conn, pin["connectionId"])
        # A legacy browser plan called these tools reads. Never dispatch it
        # under the new policy, even if a policy refresh changed its pin.
        if bundled.is_builtin(binding) and (
            pin["version"] != bundled.version(binding["package"]) or step["effect"] != "write"
        ):
            raise conflict("PIN_CONFLICT", connectionId=binding["id"])
        if binding.get("removed"):
            raise conflict("CONNECTION_REMOVED", connectionId=binding["id"])
        if is_remote(binding):
            mailbox_integration.check_record(binding, self.workspace)
            if "directMailbox" in binding:
                stalwart.checked(binding, self.workspace)
            if (
                binding["policyVersion"] != pin["policyVersion"]
                or binding.get("mailbox") != pin.get("mailbox")
                or binding.get("directMailbox") != pin.get("directMailbox")
                or binding["package"] != step["tool"].partition(".")[0]
                or github_pr.oauth_disabled(binding, step["tool"])
                or (not allow_disabled and not binding["enabled"])
            ):
                raise conflict("PIN_CONFLICT", connectionId=binding["id"])
            return binding
        if binding.get("package") == "github":
            raise conflict("PIN_CONFLICT", connectionId=binding["id"])
        if (
            binding["policyVersion"] != pin["policyVersion"]
            or binding["package"] != step["tool"].partition(".")[0]
            or step["tool"] not in binding["allowedTools"]
            or binding["contracts"].get(step["tool"]) != pin["contractFingerprint"]
            or (not allow_disabled and not binding["enabled"])
        ):
            raise conflict("PIN_CONFLICT", connectionId=binding["id"])
        return binding

    def observe_remotes(self, token, recipe, source, base, refresh, refresh_policies):
        """List the remote servers whose steps will be resolved anew, so
        their pins come from the server's current tool list."""
        if refresh_policies:
            return
        self.authorize_ahead(token, "publish")
        try:
            compiler = Compiler(source, "workflow.py")
            compiler.parse()
        except Diagnostic:
            return
        with self.storage.transaction() as (conn, _, _):
            self.authorize(conn, token, "publish")
            self.verify_base(conn, recipe, base)
            try:
                previous = (
                    flat_steps(self.revision(conn, recipe, base)["lock"]["plan"])
                    if base != "new"
                    else {}
                )
            except Diagnostic:
                return
            aliases = self.aliases(conn)
            targets = set()
            for step, selector in compiler_leaves(compiler):
                if "custom" in selector:
                    continue
                old = previous.get(step)
                if (
                    old
                    and old["selector"] == selector
                    and "*" not in refresh
                    and step not in refresh
                ):
                    continue
                connection_id = aliases.get(
                    selector.get("connection", selector["tool"].partition(".")[0])
                )
                if connection_id:
                    record = self.connection(conn, connection_id)
                    if is_remote(record) and record["enabled"]:
                        targets.add(connection_id)
        if targets:
            self.remotes.observe(sorted(targets))

    def resolve(
        self, token, recipe, source, base, refresh=None, refresh_policies=False, defaults=None
    ):
        self.observe_remotes(
            token, recipe, source, base, refresh or [], refresh_policies
        )
        with self.storage.transaction() as (conn, _, _):
            self.authorize(conn, token, "publish")
            self.verify_base(conn, recipe, base)
            catalog = self.catalog(conn)
            previous = (
                flat_steps(self.revision(conn, recipe, base)["lock"]["plan"])
                if base != "new"
                else {}
            )
            refresh = refresh or []
            if refresh and refresh_policies:
                raise Diagnostic("INCOMPATIBLE_REFRESH")
            if set(refresh) - {"*"} - previous.keys():
                raise Diagnostic("UNKNOWN_REFRESH_STEP")

            def resolve_pin(step, selector):
                old = previous.get(step)
                if (
                    old
                    and old["selector"] == selector
                    and "*" not in refresh
                    and step not in refresh
                ):
                    pin = dict(old["pin"])
                    if refresh_policies and "custom" not in selector:
                        connection = self.connection(conn, pin["connectionId"])
                        if connection.get("removed"):
                            raise conflict("CONNECTION_REMOVED", connectionId=connection["id"])
                        pin["policyVersion"] = connection["policyVersion"]
                        if is_remote(connection):
                            latest = self.remotes.latest(conn, connection["id"])
                            listed = latest["manifest"]["tools"] if latest else {}
                            name = selector["tool"].partition(".")[2]
                            current = listed.get(name, {}).get("upstreamFingerprint")
                        else:
                            current = connection["contracts"].get(selector["tool"])
                        if current != pin["contractFingerprint"]:
                            raise conflict("CONTRACT_REFRESH_REQUIRED", step=step)
                    return pin
                if refresh_policies and (not old or old["selector"] != selector):
                    raise conflict("PIN_RESOLUTION_REQUIRED", step=step)
                return self.pin_for(conn, catalog, selector)

            result = compile_source(source, catalog=catalog, resolve_pin=resolve_pin, defaults=defaults)
            if result.recipe != recipe:
                raise conflict("LOCK_RECIPE_MISMATCH")
            lock = self.lock_for(conn, result, base)
            for step in flat_steps(result.plan).values():
                if "custom" not in step:
                    self.check_pin(conn, step)
            changes = self.pin_changes(previous, flat_steps(result.plan))
            return {"lock": lock, "planDigest": result.digest, "pinChanges": changes}

    def lock_for(self, conn, compiled, base, revision=None):
        plan = compiled.plan
        lock = {
            "version": 1,
            "kind": "published" if revision else "candidate",
            "workspace": self.workspace,
            "recipe": compiled.recipe,
            "base": base,
            **({"revision": revision} if revision else {}),
            "sourceDigest": source_digest(compiled.source),
            "planDigest": compiled.digest,
            "plan": plan,
            "manifests": compiled.manifests,
            "compilerVersion": "0.1.0",
            "backendVersion": importlib.metadata.version("langgraph"),
            "connections": {
                step["pin"]["connectionId"]: safe_connection(
                    self.connection(conn, step["pin"]["connectionId"])
                )
                for step in flat_steps(plan).values() if "custom" not in step
            },
            "diagnostics": compiled.diagnostics,
            "sourceMap": compiled.source_map,
        }
        lock["serviceSignature"] = self.sign_lock(lock)
        return lock

    @staticmethod
    def pin_changes(previous, current):
        return [
            {
                "step": name,
                "before": previous.get(name, {}).get("pin"),
                "after": current.get(name, {}).get("pin"),
            }
            for name in sorted(set(previous) | set(current))
            if previous.get(name, {}).get("pin") != current.get(name, {}).get("pin")
        ]

    def publish(
        self, token, recipe, source, base, lock, accepted, fixtures, client_digest
    ):
        # Even an unsigned lock costs work to check.
        self.authorize_ahead(token, "publish")
        check_lock(lock)
        if not self.issued(lock):
            raise conflict("LOCK_NOT_ISSUED_BY_SERVICE")
        if (
            lock["workspace"] != self.workspace
            or lock["recipe"] != recipe
            or (lock.get("revision") if lock["kind"] == "published" else lock["base"])
            != base
        ):
            raise conflict("LOCK_BASE_MISMATCH")
        result = compile_locked(source, "workflow.py", lock)
        if result.recipe != recipe or result.digest != client_digest:
            raise conflict("PLAN_DIGEST_MISMATCH")
        # Always reparse the submitted source, even if its hash matches the lock.
        plan_steps = flat_steps(result.plan)

        def resolve_pin(name, selector):
            step = plan_steps.get(name)
            if not step or step["selector"] != selector:
                raise conflict("PIN_RESOLUTION_REQUIRED", step=name)
            return step["pin"]

        with self.storage.transaction() as (conn, _, _):
            self.authorize(conn, token, "publish")
            authoritative = compile_source(
                source, catalog=self.catalog(conn), resolve_pin=resolve_pin,
                defaults=lock["plan"].get("defaults"),
            )
            if authoritative.digest != result.digest or authoritative.recipe != recipe:
                raise conflict("PLAN_DIGEST_MISMATCH")
        if not isinstance(fixtures, dict):
            raise Diagnostic("FIXTURES_REQUIRED")
        for name in fixtures:
            if not re.fullmatch(r"[a-zA-Z0-9_.-]+\.json", name) or name in (".", ".."):
                raise Diagnostic("INVALID_FIXTURE_NAME")
        results = asyncio.run(
            test_fixtures(authoritative.plan, authoritative.manifests, fixtures)
        )
        successful = [
            item
            for item in results
            if item["ok"] and item["workflowOutcome"] == "succeeded"
        ]
        covered = {step for item in successful for step in item["observedCalls"]}
        if fixtures and (
            not all(item["ok"] for item in results)
            or not successful
            or set(write_limits(write_set(authoritative.plan))) - {
                graph_path(invocation_path(step)) for step in covered
            }
        ):
            raise Diagnostic("PUBLICATION_FIXTURES_FAILED", fixtures=results)
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.authorize(conn, token, "publish")
            self.verify_base(conn, recipe, base)
            previous = (
                flat_steps(self.revision(conn, recipe, base)["lock"]["plan"])
                if base != "new"
                else {}
            )
            if (
                self.pin_changes(previous, plan_steps)
                and accepted != authoritative.digest
            ):
                raise conflict(
                    "PIN_ACCEPTANCE_REQUIRED", planDigest=authoritative.digest
                )
            for step in plan_steps.values():
                if "custom" in step:
                    continue
                if bundled.is_builtin(self.check_pin(conn, step)):
                    # The runtime ships its contract, so none is frozen.
                    continue
                pin = step["pin"]
                package = step["tool"].partition(".")[0]
                conn.execute(
                    "INSERT INTO package_contracts VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (package, pin["version"], step["tool"], pin["contractFingerprint"]),
                )
                frozen = conn.execute(
                    "SELECT fingerprint FROM package_contracts WHERE package=%s AND version=%s AND tool=%s",
                    (package, pin["version"], step["tool"]),
                ).fetchone()
                if frozen["fingerprint"] != pin["contractFingerprint"]:
                    raise conflict("CONTRACT_PACKAGE_MISMATCH")
            revision = "r_" + new_id()
            if base == "new":
                generation = revision
            else:
                generation = self.workflow(conn, recipe)["generation"]
            published_lock = self.lock_for(conn, authoritative, base, revision)
            record = {
                "recipe": recipe,
                "revision": revision,
                "generation": generation,
                "parent": base,
                "source": source,
                "lock": published_lock,
                "fixtures": fixtures,
                "created": now(),
                "author": actor,
            }
            if base == "new":
                conn.execute(
                    "INSERT INTO recipes(workspace_id,id,head,generation) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT(workspace_id,id) DO UPDATE SET head=EXCLUDED.head, "
                    "generation=EXCLUDED.generation, deleted_at=NULL",
                    (self.workspace, recipe, revision, generation),
                )
            else:
                conn.execute(
                    "UPDATE recipes SET head=%s WHERE workspace_id=%s AND id=%s",
                    (revision, self.workspace, recipe),
                )
            conn.execute(
                "INSERT INTO revisions(workspace_id,recipe,id,record) VALUES (%s,%s,%s,%s)",
                (self.workspace, recipe, revision, Jsonb(record)),
            )
            for manifest in authoritative.manifests:
                if manifest.get("kind") == "remote":
                    # Already kept in this workspace's remote snapshots.
                    continue
                if (
                    bundled.reserved(manifest["package"], manifest["version"])
                ):
                    # The runtime ships this manifest. Persisting it as a
                    # registered package makes an upgrade look like a collision.
                    continue
                conn.execute(
                    "INSERT INTO packages VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                    (manifest["package"], manifest["version"], Jsonb(manifest)),
                )
            if fixtures:
                self.record_fixture_evidence(conn, record)
            return {
                "recipe": recipe,
                "revision": revision,
                "planDigest": result.digest,
                "writeSet": write_set(result.plan),
                "lock": published_lock,
            }

    def build_identity(self, binding):
        if is_remote(binding):
            # A provider runs a remote server: there is no build to pin.
            return {"remote": binding["id"]}
        if bundled.is_builtin(binding):
            # The runtime identifier covers its code and dependencies.
            return {"builtin": binding["package"]}
        name = binding.get("profile")
        profile = get_profile(self.profiles, name)
        return {
            "build": binding["build"],
            "profile": name if isinstance(name, str) else None,
            "launchDigest": digest(profile) if profile is not None else None,
        }

    def build_map(self, conn, record, *, allow_disabled=False):
        return {
            step["pin"]["connectionId"]: self.build_identity(
                self.check_pin(conn, step, allow_disabled=allow_disabled)
            )
            for step in flat_steps(record["lock"]["plan"]).values()
            if "custom" not in step
        }

    def evidence_key(self, record, builds):
        return digest(
            {"revision": record["revision"], "runtime": self.runtime, "builds": builds}
        )

    def contract_key(self, binding, step):
        return digest(
            {
                "runtime": self.runtime,
                "build": self.build_identity(binding),
                "tool": step["tool"],
                "pinManifest": step["pin"]["manifestDigest"],
                "fingerprint": step["pin"]["contractFingerprint"],
            }
        )

    def browser_key(self):
        """Names the evidence that the bundled server's Chromium starts."""
        return digest({"runtime": self.runtime, "builtin": bundled.NAME})

    def evidence(self, conn, kind, key):
        return bool(self.recorded(conn, kind, key))

    def recorded(self, conn, kind, key):
        """Whether the last check passed, or None if none was made."""
        row = conn.execute(
            "SELECT record FROM evidence WHERE workspace_id=%s AND kind=%s AND id=%s",
            (self.workspace, kind, key),
        ).fetchone()
        return row and bool(row["record"]["passed"])

    def set_evidence(self, conn, kind, key, passed):
        conn.execute(
            "INSERT INTO evidence VALUES (%s,%s,%s,%s) ON CONFLICT(workspace_id,kind,id) DO UPDATE SET record=excluded.record",
            (self.workspace, kind, key, Jsonb({"passed": passed, "checked": now()})),
        )

    def record_fixture_evidence(self, conn, record, passed=True):
        builds = self.build_map(conn, record, allow_disabled=True)
        self.set_evidence(conn, "fixture", self.evidence_key(record, builds), passed)

    def require_current_revision(self, conn, record):
        workflow = self.require_workflow(conn, record["recipe"])
        if record.get("generation") != workflow["generation"]:
            raise conflict("WORKFLOW_DELETED")

    def executable(self, conn, record):
        self.require_current_revision(conn, record)
        builds = self.build_map(conn, record)
        if record["fixtures"] and not self.evidence(
            conn, "fixture", self.evidence_key(record, builds)
        ):
            raise conflict("FIXTURE_EVIDENCE_REQUIRED")
        for step in flat_steps(record["lock"]["plan"]).values():
            if "custom" in step:
                continue
            binding = self.check_pin(conn, step)
            if is_remote(binding):
                # A remote tool is checked live before every call.
                continue
            if bundled.is_builtin(binding):
                if binding["package"] == "inference":
                    if binding.get("secretId") is None:
                        raise conflict("WORKSPACE_SECRET_UNBOUND")
                    self.workspace_secrets.validate(conn, binding.get("secretId"))
                # Built-ins are part of the runtime. A failed check blocks them.
                if self.recorded(conn, "contract", bundled.server_key(self.runtime, binding["package"])) is False:
                    raise conflict(
                        "CONTRACT_EVIDENCE_REQUIRED", connection=binding["package"]
                    )
                continue
            profile = get_profile(self.profiles, binding.get("profile"))
            if not profile:
                raise conflict("SERVER_PROFILE_UNAVAILABLE")
            self.workspace_secrets.validate_bindings(conn, binding, profile)
            if not self.evidence(conn, "contract", self.contract_key(binding, step)):
                raise conflict("CONTRACT_EVIDENCE_REQUIRED")
        return builds

    def epoch(self, token):
        with self.storage.transaction(execution=True) as (conn, state, _):
            self.authorize(conn, token, "execute")
            return {"epoch": state["committed"]["epoch"]}

    def workspace_status(self, token):
        """Describe the caller's grant and the workspace's execution state.

        Like run inspection, a restored snapshot with unverified history is
        visible only to administrators.
        """
        with self.storage.transaction(snapshot=True) as (conn, state, verified):
            grant = self.caller(conn, token)
            if not verified and "administer" not in grant["permissions"]:
                raise conflict("HISTORY_UNVERIFIED")
            result = {
                "workspace": self.workspace,
                "actor": grant["actor"],
                "permissions": sorted(grant["permissions"]),
                "paused": state["paused"],
                "verified": verified,
            }
            if self.shared_workspaces:
                result["sharedWorkspaces"] = True
            if "administer" in grant["permissions"]:
                result["activeRuns"] = conn.execute(
                    "SELECT count(*) AS n FROM runs WHERE workspace_id=%s "
                    "AND record->>'state'='running'", (self.workspace,)
                ).fetchone()["n"]
            if not verified:
                result["recoveryStatus"] = "unverified_snapshot"
            return result

    def submit(self, token, recipe, revision, inputs, writes, reviewed, key):
        if not isinstance(key, str) or not re.fullmatch(
            r"[0-9a-f]{32}:[0-9a-f]{32}", key
        ):
            raise Diagnostic("INVALID_REQUEST_KEY")
        if reviewed is not None and (
            not isinstance(reviewed, dict)
            or set(reviewed) != {"workspace", "recipe", "revision", "planDigest"}
            or not all(isinstance(value, str) for value in reviewed.values())
        ):
            raise Diagnostic("INVALID_WRITE_APPROVAL")
        try:
            write_limits(writes)
        except Diagnostic:
            raise Diagnostic("INVALID_WRITE_SET") from None
        self.check_ahead(recipe, revision, inputs, token)
        with self.storage.transaction(write=True, execution=True) as (conn, state, _):
            actor = self.authorize(conn, token, "execute")
            return self.queue_run(
                conn, state, actor, recipe, revision, inputs, writes, reviewed, key
            )

    def check_ahead(self, recipe, revision, inputs, token=None):
        """Match inputs against a revision's input schema before the caller
        takes the workspace lock: the recipe's author wrote its patterns, and
        one can take seconds. A revision never changes, so the check made under
        the lock finds the verdict remembered, and reports it in its usual
        place. Only `SERVICE_BUSY` is reported here, so that no one waits for a
        check process while holding the lock. A `token` must be allowed to
        execute."""
        try:
            with self.storage.connect() as conn:
                if token is not None:
                    self.authorize(conn, token, "execute")
                record = self.revision(conn, recipe, revision)
            effective_inputs(record["lock"]["plan"], inputs)
        except Diagnostic as exc:
            if exc.data["code"] == "SERVICE_BUSY":
                raise
        except (psycopg.Error, TypeError, ValueError):
            pass  # The check made under the lock meets this and reports it.

    def queue_run(
        self,
        conn,
        state,
        actor,
        recipe,
        revision,
        inputs,
        writes,
        reviewed,
        key,
        origin=None,
    ):
        """Accept a run for actor in the caller's write transaction. A
        trigger's firing passes its origin, which the run records."""
        record = self.revision(conn, recipe, revision)
        plan = record["lock"]["plan"]
        inputs = effective_inputs(plan, inputs)
        payload = digest(
            {
                "recipe": recipe,
                "revision": revision,
                "inputs": inputs,
                "writes": sorted(writes, key=canonical),
                "approval": reviewed,
            }
        )
        old = conn.execute(
            "SELECT record FROM runs WHERE workspace_id=%s AND actor=%s AND request_key=%s",
            (self.workspace, actor, key),
        ).fetchone()
        if old:
            if old["record"]["payloadDigest"] != payload:
                raise conflict("REQUEST_KEY_CONFLICT")
            return self.safe_run(old["record"], include_outputs=True)
        if conn.execute(
            "SELECT 1 FROM retired_run_keys WHERE workspace_id=%s AND actor=%s AND request_key=%s",
            (self.workspace, actor, key),
        ).fetchone():
            raise conflict("REQUEST_KEY_CONFLICT")
        if key.split(":")[0] != state["committed"]["epoch"]:
            raise conflict("REQUEST_EPOCH_LOST")
        builds = self.executable(conn, record)
        limits = write_limits(writes)
        if set(limits) != set(write_limits(write_set(plan))):
            raise conflict("WRITE_SET_NOT_AUTHORIZED", expected=write_set(plan))
        if writes and reviewed != approval(
            self.workspace, recipe, revision, record["lock"]["planDigest"]
        ):
            raise conflict("WRITE_APPROVAL_REQUIRED")
        run = {
            "id": "run_" + new_id(),
            "recipe": recipe,
            "revision": revision,
            "actor": actor,
            "requestKey": key,
            "payloadDigest": payload,
            "state": "queued",
            "created": now(),
            "writeSet": writes,
            "approval": reviewed,
            "inputs": self.encrypt(inputs),
            "runtime": self.runtime,
            "builds": builds,
            "steps": {},
            "diagnostics": [],
            "order": [name for name in plan["route"] if "each" not in plan["steps"][name]],
        }
        if origin:
            run.update(origin)
        conn.execute(
            "INSERT INTO runs(workspace_id,id,recipe,revision,actor,request_key,record) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (self.workspace, run["id"], recipe, revision, actor, key, Jsonb(run)),
        )
        enqueue(conn, self.workspace, run["id"])
        return self.safe_run(run)

    def run_record(self, conn, id):
        row = conn.execute(
            "SELECT record FROM runs WHERE workspace_id=%s AND id=%s",
            (self.workspace, id),
        ).fetchone()
        if not row:
            raise conflict("RUN_NOT_FOUND")
        return row["record"]

    def update_run(self, conn, run):
        """Store a run. Reaching a final state also records its event, in
        the same transaction."""
        row = conn.execute(
            """
            UPDATE runs r SET record=%s FROM runs previous
            WHERE r.workspace_id=%s AND r.id=%s
              AND previous.workspace_id=r.workspace_id AND previous.id=r.id
            RETURNING previous.record->>'state' AS state
            """,
            (Jsonb(run), self.workspace, run["id"]),
        ).fetchone()
        if row and run["state"] != "queued":
            retire(conn, self.workspace, run["id"])
        if (
            row
            and row["state"] not in FINAL_STATES
            and run["state"] in FINAL_STATES
        ):
            record_event(conn, self.workspace, run_finished(run, run["finished"]))
            pause_for_run(conn, self.workspace, run)

    def event_notification_marker(self, token):
        """The latest event that may notify this reader, or None."""
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            grant = self.caller(conn, token)
            if "read" not in grant["permissions"]:
                raise PermissionDenied
            if not verified and "administer" not in grant["permissions"]:
                raise conflict("HISTORY_UNVERIFIED")
            epoch = self.storage.db_head(conn)["epoch"]
            return notification_marker(conn, self.workspace, epoch, grant["actor"])

    def list_events(self, token, after=None, recipe=None, limit=50, wait=0):
        """Events after a cursor, oldest first, waiting up to `wait` seconds
        for the next one. Like run inspection, a restored snapshot with
        unverified history is visible only to administrators."""
        check_query(after, recipe, limit, wait)
        deadline = time.monotonic() + wait
        waiter = self.events_waiter

        def read(after):
            generation = waiter.generation
            with self.storage.transaction(snapshot=True) as (conn, _, verified):
                grant = self.caller(conn, token)
                if "read" not in grant["permissions"]:
                    raise PermissionDenied
                if not verified and "administer" not in grant["permissions"]:
                    raise conflict("HISTORY_UNVERIFIED")
                epoch = self.storage.db_head(conn)["epoch"]
                events, cursor = read_events(
                    conn, self.workspace, epoch, after, recipe, limit, actor=grant["actor"]
                )
            result = {"events": events, "cursor": cursor}
            if not verified:
                result["recoveryStatus"] = "unverified_snapshot"
            return generation, grant["actor"], result

        generation, actor, result = read(after)
        if result["events"] or deadline <= time.monotonic():
            return result
        with self.waits.hold(actor):
            while not result["events"] and time.monotonic() < deadline:
                waiter.wait(generation, max(0, deadline - time.monotonic()))
                generation, _, result = read(result["cursor"])
        return result

    def safe_run(self, run, include_outputs=False):
        fields = (
            "id",
            "recipe",
            "revision",
            "state",
            "created",
            "started",
            "finished",
            "runtime",
            "builds",
            "diagnostics",
            "cancelRequested",
            "payloadExpired",
            "trigger",
            "firing",
        )
        result = {key: run[key] for key in fields if key in run}

        def priority(step):
            item = run["steps"][step]
            path = item.get("path", invocation_path(step))
            consequential = (
                run["state"] != "succeeded"
                and item.get("effect") == "write"
                and item["state"]
                in ("succeeded", "unknown", "dispatching")
            )
            root = path[0]
            order = run["order"].index(root) if root in run["order"] else len(run["order"])
            return (0 if consequential else 1, order, canonical(path))

        result["steps"] = [
            run["steps"][step] for step in sorted(run["steps"], key=priority)
        ]
        if include_outputs and "outputs" in run:
            result["outputs"] = self.decrypt(run["outputs"])
        return result

    def get_run(self, token, id):
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            actor = self.authorize(conn, token, "read" if verified else "administer")
            run = self.run_record(conn, id)
            trigger = managed_trigger(conn, self.workspace, run.get("trigger"))
            if trigger and not mail_visible(trigger, actor):
                raise conflict("RUN_NOT_FOUND")
            result = self.safe_run(run, include_outputs=verified)
            if not verified:
                result["recoveryStatus"] = "unverified_snapshot"
            return result

    def list_runs(self, token, recipe=None, state=None, limit=50, before=None):
        """List safe run summaries, newest first, without inputs or outputs.

        `before` is the ID of the last run of the previous page.
        """
        if (
            type(limit) is not int
            or not 1 <= limit <= 200
            or (state is not None and state not in RUN_STATES)
            or not all(
                value is None or isinstance(value, str) for value in (recipe, before)
            )
        ):
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            actor = self.authorize(conn, token, "read" if verified else "administer")
            conditions = ["workspace_id=%s", visible_reference("runs.workspace_id", "runs.record->>'trigger'")]
            params = [self.workspace, actor]
            if recipe is not None:
                conditions.append("recipe=%s")
                params.append(recipe)
            if state is not None:
                conditions.append("record->>'state'=%s")
                params.append(state)
            if before is not None:
                anchor = conn.execute(
                    "SELECT created FROM runs WHERE workspace_id=%s AND id=%s AND "
                    + visible_reference("runs.workspace_id", "runs.record->>'trigger'"),
                    (self.workspace, before, actor),
                ).fetchone()
                if not anchor:
                    raise conflict("RUN_NOT_FOUND")
                conditions.append("(created, id) < (%s, %s)")
                params.extend([anchor["created"], before])
            # Summaries have no payloads, so these stay in the database.
            rows = conn.execute(
                "SELECT record - 'inputs' - 'outputs' AS record FROM runs WHERE "
                + " AND ".join(conditions)
                + " ORDER BY created DESC, id DESC LIMIT %s",
                (*params, limit + 1),
            ).fetchall()
            result = {
                "runs": [self.safe_run(row["record"]) for row in rows[:limit]],
                "next": rows[limit - 1]["record"]["id"] if len(rows) > limit else None,
            }
            if not verified:
                result["recoveryStatus"] = "unverified_snapshot"
            return result

    def cancel(self, token, id):
        with self.storage.transaction(write=True) as (conn, _, _):
            actor = self.authorize(conn, token, "execute")
            run = self.run_record(conn, id)
            trigger = managed_trigger(conn, self.workspace, run.get("trigger"))
            if trigger:
                if not mail_visible(trigger, actor):
                    raise conflict("RUN_NOT_FOUND")
                # Managed sends require signed cancellation through
                # cancel_scheduled, even for the owner.
                raise conflict("ACCESS_DENIED")
            if run["state"] in ("queued", "running"):
                run["cancelRequested"] = True
                if run["state"] == "queued":
                    clear_drain(conn, self.workspace, run)
                    self.finish_run(run, "cancelled")
                self.update_run(conn, run)
            return self.safe_run(run)

    def finish_run(self, run, state, diagnostic=None):
        run["state"] = state
        run["finished"] = now()
        if diagnostic:
            run["diagnostics"].append(diagnostic)
        for step in run["order"]:
            if step not in run["steps"]:
                run["steps"][step] = {"step": step, "path": [step], "state": "skipped"}

    def expire_payloads(self, *, session=None):
        """Drop the inputs and outputs of runs that finished longer ago than
        the retention period, and prune old events and firings. The payloads
        stay in the database: together they can exceed the service's memory."""
        cutoff = datetime.now(timezone.utc).timestamp() - self.retention_seconds
        with self.storage.transaction(session=session) as (conn, _, _):
            expired = [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM runs WHERE workspace_id=%s "
                    "AND record ? 'finished' AND record ? 'inputs' "
                    "AND extract(epoch FROM (record->>'finished')::timestamptz) <= %s",
                    (self.workspace, cutoff),
                )
            ]
            old = events_expired(conn, self.workspace) or firings_expired(
                conn, self.workspace
            )
        count = 0
        for start in range(0, len(expired), EXPIRY_BATCH):
            if start:
                time.sleep(EXPIRY_PAUSE)
            with self.storage.transaction(write=True, session=session) as (conn, _, _):
                count += conn.execute(
                    "UPDATE runs SET record = (record - 'inputs' - 'outputs') || %s "
                    "WHERE workspace_id=%s AND id = ANY(%s) AND record ? 'inputs'",
                    (
                        Jsonb({"payloadExpired": True}),
                        self.workspace,
                        expired[start : start + EXPIRY_BATCH],
                    ),
                ).rowcount
        if old:
            with self.storage.transaction(write=True, session=session) as (conn, _, _):
                prune_events(conn, self.workspace)
                prune_firings(conn, self.workspace)
        return count

    def list_grants(self, token):
        """List every actor's grant for an administrator.

        Token digests are never returned, only whether a grant has a token.
        """
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            self.authorize(conn, token, "administer")
            rows = conn.execute(
                "SELECT actor, permissions, email, kind, token_hash IS NOT NULL AS token FROM grants WHERE workspace_id=%s ORDER BY actor",
                (self.workspace,),
            ).fetchall()
            result = {
                "grants": [
                    {
                        "actor": row["actor"],
                        "permissions": [
                            name for name in PERMISSIONS if name in row["permissions"]
                        ],
                        "email": row["email"],
                        "kind": row["kind"],
                        "token": row["token"],
                    }
                    for row in rows
                ]
            }
            if not verified:
                result["recoveryStatus"] = "unverified_snapshot"
            return result

    def list_audit(self, token, action=None, limit=50, before=None):
        """List recorded administrative actions, newest first.

        `before` is the ID of the last event of the previous page.
        """
        if (
            type(limit) is not int
            or not 1 <= limit <= 200
            or not all(
                value is None or isinstance(value, str) for value in (action, before)
            )
        ):
            raise Diagnostic("INVALID_REQUEST")
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            self.authorize(conn, token, "administer")
            conditions, params = ["workspace_id=%s"], [self.workspace]
            if action is not None:
                conditions.append("record->>'action'=%s")
                params.append(action)
            if before is not None:
                anchor = conn.execute(
                    "SELECT created FROM audit WHERE workspace_id=%s AND id=%s",
                    (self.workspace, before),
                ).fetchone()
                if not anchor:
                    raise conflict("AUDIT_EVENT_NOT_FOUND")
                conditions.append("(created, id) < (%s, %s)")
                params.extend([anchor["created"], before])
            rows = conn.execute(
                "SELECT id, created, record FROM audit WHERE "
                + " AND ".join(conditions)
                + " ORDER BY created DESC, id DESC LIMIT %s",
                (*params, limit + 1),
            ).fetchall()
            events = []
            for row in rows[:limit]:
                record = dict(row["record"])
                events.append(
                    {
                        "id": row["id"],
                        "created": row["created"].astimezone(timezone.utc).isoformat(),
                        "actor": record.pop("actor", None),
                        "action": record.pop("action", None),
                        "details": record,
                    }
                )
            result = {
                "events": events,
                "next": rows[limit - 1]["id"] if len(rows) > limit else None,
            }
            if not verified:
                result["recoveryStatus"] = "unverified_snapshot"
            return result

    def change_grant(
        self,
        token,
        actor,
        permissions,
        credential=None,
        email=None,
        token_action=None,
        kind=None,
    ):
        """Create or change an actor's grant.

        A new grant needs a token, an email address for emailed sign-in codes,
        or both. Whatever is omitted keeps its current value, permissions
        included; an empty list removes them all. Changing the email, or
        setting a token from `credential`, ends all the actor's sessions.

        `token_action` "issue" gives the actor a new random token, returned
        this once, in place of any it had, and "remove" takes its token away.
        Either ends only the sessions approved with the old token.
        """
        from .auth import normalize_email

        if (
            not isinstance(actor, str)
            or not actor
            or permissions is not None
            and (
                not isinstance(permissions, list)
                or not set(permissions) <= set(PERMISSIONS)
            )
        ):
            raise Diagnostic("INVALID_PERMISSIONS")
        if token_action not in (None, "issue", "remove") or (
            token_action and credential
        ):
            raise Diagnostic("INVALID_REQUEST")
        if kind not in (None, "user", "service"):
            raise Diagnostic("INVALID_REQUEST")
        if credential is not None:
            check_grant_token(credential)
        if email is not None:
            email = normalize_email(email)
        issued = secrets.token_urlsafe(32) if token_action == "issue" else None
        # Read committed, so that a session renewing while this ends it doesn't
        # fail the whole change. The workspace lock keeps out other changes.
        session = self.storage.connect()
        session.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        with closing(session), self.storage.transaction(
            write=True, session=session
        ) as (conn, _, _):
            admin = self.authorize(conn, token, "administer")
            row = conn.execute(
                "SELECT token_hash, email, permissions, kind FROM grants WHERE workspace_id=%s AND actor=%s",
                (self.workspace, actor),
            ).fetchone()
            current = row["permissions"] if row else []
            if permissions is None:
                permissions = current
            old = row["token_hash"] if row else None
            had_admin_key = self.has_admin_key(conn)
            if row and kind and kind != row["kind"] and not (
                row["kind"] == "service" and kind == "user" and email
            ):
                raise Diagnostic("INVALID_REQUEST")
            explicit_service = kind == "service"
            kind = ("user" if email else row["kind"]) if row else kind or ("user" if email else "service")
            if kind == "service" and email:
                raise Diagnostic("INVALID_REQUEST")
            secret = issued or credential
            hashed = token_hash(secret) if secret else old
            if token_action == "remove":
                hashed = None
            email = email or (row and row["email"])
            # An account whose token was removed may have neither.
            if not row and not hashed and not email and not explicit_service:
                raise Diagnostic("CREDENTIAL_REQUIRED")
            taken = conn.execute(
                """SELECT 1 FROM grants WHERE workspace_id=%s AND actor<>%s AND email=%s
                   UNION ALL SELECT 1 FROM api_keys WHERE workspace_id=%s AND token_hash=%s
                     AND id<>%s LIMIT 1""",
                (self.workspace, actor, email, self.workspace, hashed, 'legacy:' + actor),
            ).fetchone()
            if taken:
                raise conflict("CREDENTIAL_IN_USE")
            conn.execute(
                """
                INSERT INTO grants(workspace_id, actor, token_hash, permissions, email, kind)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT(workspace_id,actor) DO UPDATE SET
                    token_hash=excluded.token_hash,
                    permissions=excluded.permissions, email=excluded.email, kind=excluded.kind
                """,
                (self.workspace, actor, hashed, Jsonb(permissions), email, kind),
            )
            if hashed and hashed != old:
                conn.execute(
                    """INSERT INTO api_keys(workspace_id,id,actor,name,token_hash)
                       VALUES (%s,%s,%s,'Default',%s)
                       ON CONFLICT(workspace_id,id) DO UPDATE SET
                         token_hash=excluded.token_hash, permissions=NULL, revoked=NULL""",
                    (self.workspace, 'legacy:' + actor, actor, hashed),
                )
                conn.execute(
                    "DELETE FROM api_key_usage WHERE workspace_id=%s AND key_id=%s",
                    (self.workspace, 'legacy:' + actor),
                )
            elif old and not hashed:
                conn.execute(
                    "UPDATE api_keys SET revoked=clock_timestamp() WHERE workspace_id=%s AND id=%s",
                    (self.workspace, 'legacy:' + actor),
                )
            if had_admin_key and not self.has_admin_key(conn):
                raise conflict("LAST_ADMINISTRATOR")
            if row and (email != row["email"] or credential and hashed != old):
                self.end_sign_ins(conn, actor)
            elif old and hashed != old:
                self.end_sign_ins(conn, actor, old)
            details = {"permissions": permissions, "email": email}
            if token_action and hashed != old:
                details["token"] = "issued" if issued else "removed"
            self.storage.audit(conn, admin, "grant", target=actor, **details)
            result = {"actor": actor, "permissions": permissions, "email": email, "kind": kind}
            if issued:
                result["token"] = issued
            return result

    def end_sign_ins(self, conn, actor, grant_token=None):
        """End the actor's sessions and unexchanged OAuth approvals for good,
        or only those approved with the token whose digest is `grant_token`.

        `caller` already refuses a session whose email or token the grant no
        longer has, but it could be refreshed, and it would work again if the
        old value came back.
        """
        # Approvals first: this waits for a code being exchanged right now,
        # whose new session the next statement then sees.
        conn.execute(
            """
            UPDATE oauth_requests SET expires=clock_timestamp()
            WHERE workspace_id=%s AND consumed IS NULL
              AND record->'consent'->>'actor'=%s
              AND (%s::text IS NULL OR record->'consent'->>'grantToken'=%s)
            """,
            (self.workspace, actor, grant_token, grant_token),
        )
        conn.execute(
            "UPDATE auth_sessions SET revoked=clock_timestamp() "
            "WHERE workspace_id=%s AND actor=%s AND revoked IS NULL "
            "AND (%s::text IS NULL OR token_hash=%s)",
            (self.workspace, actor, grant_token, grant_token),
        )

    def has_admin_key(self, conn):
        """Keep a working administrator credential for host recovery."""
        return bool(conn.execute(
            """SELECT 1 FROM api_keys k JOIN grants g USING (workspace_id, actor)
               WHERE k.workspace_id=%s AND k.revoked IS NULL
                 AND g.permissions @> %s
                 AND (k.permissions IS NULL OR k.permissions @> %s) LIMIT 1""",
            (self.workspace, Jsonb(["administer"]), Jsonb(["administer"])),
        ).fetchone())

    def list_api_keys(self, token):
        with self.storage.transaction(snapshot=True) as (conn, _, verified):
            self.authorize(conn, token, "administer")
            rows = conn.execute(
                """SELECT k.id,k.actor,k.name,k.token_hash,k.permissions,k.created,k.revoked,u.last_used,
                          g.permissions AS owner_permissions
                   FROM api_keys k JOIN grants g USING (workspace_id, actor)
                   LEFT JOIN api_key_usage u ON u.workspace_id=k.workspace_id AND u.key_id=k.id
                   WHERE k.workspace_id=%s ORDER BY k.created DESC,k.id""",
                (self.workspace,),
            ).fetchall()
            result = {"keys": [
                {"id": r["id"], "actor": r["actor"], "name": r["name"],
                 "permissions": [p for p in r["owner_permissions"]
                                 if r["permissions"] is None or p in r["permissions"]],
                 "current": r["token_hash"] == token_hash(token) and not r["revoked"],
                 "created": r["created"].isoformat(),
                 "lastUsed": r["last_used"].isoformat() if r["last_used"] else None,
                 "revoked": r["revoked"].isoformat() if r["revoked"] else None}
                for r in rows
            ]}
            if not verified:
                result["recoveryStatus"] = "unverified_snapshot"
            return result

    def create_api_key(self, token, actor, name, permissions):
        if (not isinstance(actor, str) or not actor or not isinstance(name, str)
                or not name.strip() or len(name.strip()) > 100
                or not isinstance(permissions, list) or not permissions
                or any(not isinstance(p, str) or p not in PERMISSIONS for p in permissions)):
            raise Diagnostic("INVALID_REQUEST")
        secret, key_id = secrets.token_urlsafe(32), new_id()
        with self.storage.transaction(write=True) as (conn, _, _):
            admin = self.authorize(conn, token, "administer")
            owner = conn.execute(
                "SELECT permissions FROM grants WHERE workspace_id=%s AND actor=%s",
                (self.workspace, actor),
            ).fetchone()
            if not owner or not set(permissions) <= set(owner["permissions"]):
                raise conflict("SCOPE_NOT_GRANTABLE")
            conn.execute(
                """INSERT INTO api_keys(workspace_id,id,actor,name,token_hash,permissions)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (self.workspace, key_id, actor, name.strip(), token_hash(secret),
                 Jsonb(sorted(set(permissions)))),
            )
            self.storage.audit(conn, admin, "api_key_created", target=actor,
                               keyId=key_id, name=name.strip(), permissions=sorted(set(permissions)))
        return {"id": key_id, "actor": actor, "name": name.strip(), "token": secret}

    def change_api_key(self, token, key_id, *, revoke=False):
        if not isinstance(key_id, str) or not key_id:
            raise Diagnostic("INVALID_REQUEST")
        secret = None if revoke else secrets.token_urlsafe(32)
        session = self.storage.connect()
        session.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        with closing(session), self.storage.transaction(write=True, session=session) as (conn, _, _):
            admin = self.authorize(conn, token, "administer")
            row = conn.execute(
                """SELECT actor,token_hash FROM api_keys
                   WHERE workspace_id=%s AND id=%s AND revoked IS NULL""",
                (self.workspace, key_id),
            ).fetchone()
            if not row:
                raise conflict("API_KEY_NOT_FOUND")
            had_admin_key = self.has_admin_key(conn)
            if revoke:
                conn.execute(
                    "UPDATE api_keys SET revoked=clock_timestamp() WHERE workspace_id=%s AND id=%s",
                    (self.workspace, key_id),
                )
            else:
                conn.execute(
                    "UPDATE api_keys SET token_hash=%s WHERE workspace_id=%s AND id=%s",
                    (token_hash(secret), self.workspace, key_id),
                )
                conn.execute(
                    "DELETE FROM api_key_usage WHERE workspace_id=%s AND key_id=%s",
                    (self.workspace, key_id),
                )
            # Keep the host command's default key in sync.
            if key_id == 'legacy:' + row["actor"]:
                conn.execute(
                    "UPDATE grants SET token_hash=%s WHERE workspace_id=%s AND actor=%s",
                    (None if revoke else token_hash(secret), self.workspace, row["actor"]),
                )
            self.end_sign_ins(conn, row["actor"], row["token_hash"])
            if had_admin_key and not self.has_admin_key(conn):
                raise conflict("LAST_ADMINISTRATOR")
            self.storage.audit(conn, admin, "api_key_revoked" if revoke else "api_key_rotated",
                               target=row["actor"], keyId=key_id)
        return {"id": key_id, **({"token": secret} if secret else {})}

    def bind_connection_secret(self, token, id, secret_id, dry_run, impact=None, env=None,
                               bindings=None):
        """Change credential bindings of an already reviewed local connection."""
        if id == bundled.connection_id("inference"):
            if env is not None or bindings is not None:
                raise Diagnostic("INVALID_CONNECTION_CONFIG")
            return self.bind_builtin_secret(token, id, secret_id, dry_run, impact)
        with self.storage.transaction(snapshot=True) as (conn, _, _):
            self.authorize(conn, token, "administer")
            record = self.connection(conn, id)
            aliases = self.aliases(conn)
            alias = next((name for name, value in aliases.items() if value == id), None)
            name = record.get("profile")
            profile = self.profiles.get(name, {}) if isinstance(name, str) else {}
            requirements = profile.get("credentialRequirements")
            if (is_remote(record) or bundled.is_builtin(record) or record.get("removed")
                    or not alias or not (profile.get("credentialEnv") or requirements)):
                raise Diagnostic("INVALID_CONNECTION_CONFIG")
            if bindings is not None:
                names = {item["env"] for item in requirements or []}
                if (secret_id is not None or env is not None or not isinstance(bindings, dict)
                        or not bindings or not set(bindings) <= names):
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                for value in bindings.values():
                    self.workspace_secrets.validate(conn, value)
                updates = bindings
            elif env is not None:
                if requirements is None or env not in {item["env"] for item in requirements}:
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                self.workspace_secrets.validate(conn, secret_id)
                updates = {env: secret_id}
            else:
                if requirements is not None:
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                self.workspace_secrets.validate(conn, secret_id)
                updates = None
            item = {key: record[key] for key in (
                "id", "package", "profile", "build", "allowedTools", "contracts",
                "policy", "enabled"
            )}
            item.update(alias=alias)
            if requirements is not None:
                item["secretBindings"] = {**record.get("secretBindings", {}), **updates}
            else:
                item["secretId"] = secret_id
        # Recheck the snapshot under the write lock so a concurrent configuration
        # change cannot be overwritten by this binding-only operation.
        return self.connections_apply(token, [item], dry_run, impact,
                                      expected=(id, record, alias))

    def bind_builtin_secret(self, token, id, secret_id, dry_run, impact):
        from psycopg.types.json import Jsonb

        with self.storage.transaction(write=not dry_run) as (conn, _, _):
            actor = self.authorize(conn, token, "administer")
            record = self.connection(conn, id)
            self.workspace_secrets.validate(conn, secret_id)
            changed = record.get("secretId") != secret_id
            blocked = []
            if changed:
                for revision in self.revisions(conn):
                    if any(step["pin"]["connectionId"] == id
                           for step in flat_steps(revision["lock"]["plan"]).values()):
                        blocked.append({"recipe": revision["recipe"], "revision": revision["revision"],
                                        "head": self.head(conn, revision["recipe"]) == revision["revision"]})
            blocked.sort(key=lambda item: (item["recipe"], item["revision"]))
            impact_digest = digest({"connection": record, "secretId": secret_id, "blocked": blocked})
            result = {"changes": [{"id": id, "policyChanged": changed}], "blocked": blocked,
                      "impactDigest": impact_digest}
            if dry_run:
                return result
            if blocked and impact != impact_digest:
                raise conflict("IMPACT_ACCEPTANCE_REQUIRED", **result)
            if changed:
                updated = {**record, "secretId": secret_id, "policyVersion": new_id()}
                conn.execute("INSERT INTO connections VALUES (%s,%s,%s) ON CONFLICT(workspace_id,id) "
                             "DO UPDATE SET record=excluded.record", (self.workspace, id, Jsonb(updated)))
                self.storage.audit(conn, actor, "connection-secret-bind", connection=id, secretId=secret_id)
            return result

    def connections_apply(self, token, records, dry_run, impact=None, *, expected=None):
        if not isinstance(records, list) or not records:
            raise Diagnostic("INVALID_CONNECTION_CONFIG")
        with self.storage.transaction(write=not dry_run) as (conn, state, _):
            actor = self.authorize(conn, token, "administer")
            current = {
                row["id"]: row["record"]
                for row in conn.execute(
                    "SELECT id,record FROM connections WHERE workspace_id=%s",
                    (self.workspace,),
                )
            }
            aliases = self.aliases(conn)
            if expected is not None:
                id, record, alias = expected
                if current.get(id) != record or aliases.get(alias) != id:
                    raise conflict("CONNECTION_UNAVAILABLE")
            changes, blocked = [], []
            ids, names = set(), set()
            declared = {}
            new_id_form = r"conn_" + state["committed"]["epoch"] + r"_[0-9a-f]{32}"
            for item in records:
                remote = isinstance(item, dict) and item.get("kind") == "remote"
                required = {
                    "id",
                    "alias",
                    "package",
                    "profile",
                    "build",
                    "allowedTools",
                    "contracts",
                    "policy",
                    "enabled",
                }
                if not remote and (
                    not isinstance(item, dict)
                    or set(item) - (required | {"secretId", "secretBindings"})
                    or not required <= item.keys()
                ):
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                id, alias = item.get("id"), item.get("alias")
                if isinstance(id, str) and bundled.name_for_id(id):
                    raise conflict("BUILTIN_CONNECTION", connection=id)
                if (
                    not isinstance(id, str)
                    or not isinstance(alias, str)
                    or not id
                    or not alias
                    or id in ids
                    or alias in names
                ):
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                ids.add(id)
                names.add(alias)
                if current.get(id, {}).get("removed"):
                    # A file can't bring a removed connection back.
                    raise conflict("CONNECTION_REMOVED", connection=id)
                if id not in current and self.connection_was_removed(conn, id):
                    raise conflict("CONNECTION_REMOVED", connection=id)
                # The bundled server's alias: only a connection that already
                # had it keeps it.
                if bundled.reserved(alias) and aliases.get(alias) != id:
                    raise conflict("ALIAS_IN_USE", alias=alias)
                if remote:
                    if id not in current and not re.fullmatch(new_id_form, id):
                        raise Diagnostic("INVALID_NEW_CONNECTION_ID")
                    record = self.remotes.declared(conn, item, current, aliases)
                    if record:
                        declared[id] = record
                    changes.append(
                        {
                            "id": id,
                            "alias": alias,
                            "previousId": aliases.get(alias),
                            "policyChanged": record is not None,
                            "enabled": item["enabled"],
                        }
                    )
                    continue
                if (
                    not isinstance(item["enabled"], bool)
                    or not isinstance(item["profile"], str)
                    or not isinstance(item["policy"], dict)
                    or not isinstance(item["contracts"], dict)
                ):
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                if not isinstance(item["build"], str) or not re.fullmatch(
                    r"[0-9a-f]{64}", item["build"]
                ):
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                profile = self.profiles.get(item["profile"])
                if profile and profile.get("package", item["package"]) != item["package"]:
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                secret_id = item.get("secretId")
                if profile and "credentialRequirements" in profile:
                    self.workspace_secrets.validate_bindings(conn, item, profile, allow_pending=True)
                else:
                    if "secretBindings" in item:
                        raise Diagnostic("INVALID_CONNECTION_CONFIG")
                    if secret_id is not None:
                        self.workspace_secrets.validate(conn, secret_id)
                        if not profile or not profile.get("credentialEnv"):
                            raise Diagnostic("INVALID_CONNECTION_CONFIG")
                if item["package"] == "filesystem":
                    if (
                        item.get("secretId")
                        or set(item["policy"]) != {"extensions"}
                        or not isinstance(item["policy"]["extensions"], list)
                        or not all(
                            isinstance(value, str)
                            and re.fullmatch(r"\.[a-zA-Z0-9]+", value)
                            for value in item["policy"]["extensions"]
                        )
                    ):
                        raise Diagnostic("INVALID_CONNECTION_POLICY")
                if (
                    not isinstance(item["allowedTools"], list)
                    or not item["allowedTools"]
                    or set(item["allowedTools"]) != set(item["contracts"])
                ):
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                if any(
                    not isinstance(tool, str)
                    or tool.partition(".")[0] != item["package"]
                    or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                    for tool, fingerprint in item["contracts"].items()
                ):
                    raise Diagnostic("INVALID_CONNECTION_CONFIG")
                old = current.get(id)
                if old is None and not re.fullmatch(new_id_form, id):
                    raise Diagnostic("INVALID_NEW_CONNECTION_ID")
                reviewed_fields = (
                    "package",
                    "profile",
                    "allowedTools",
                    "contracts",
                    "policy",
                    "secretId",
                    "secretBindings",
                    "credentialRef",
                )
                policy_changed = old is None or any(
                    old.get(key) != item.get(key) for key in reviewed_fields
                )
                if old and is_remote(old):
                    raise conflict("REMOTE_CONNECTION_IN_CONSOLE", connection=id)
                # The browser package is exclusive. Existing installations also
                # use local filesystem/inference profiles under other aliases.
                if item["package"] == "github":
                    raise conflict("SERVER_PROFILE_UNAVAILABLE")
                if old is None and item["package"] == bundled.NAME:
                    raise conflict("PACKAGE_NAME_IN_USE", package=item["package"])
                # A remote connection's alias and package belong to it alone,
                # so a local connection can take neither.
                holder = current.get(aliases.get(alias))
                if holder is not None and is_remote(holder):
                    raise conflict("ALIAS_IN_USE", alias=alias)
                if any(
                    is_remote(other)
                    and not other.get("removed")
                    and other["package"] == item["package"]
                    for other in current.values()
                ):
                    raise conflict("PACKAGE_NAME_IN_USE", package=item["package"])
                if old and old["package"] != item["package"]:
                    raise conflict("CONNECTION_PACKAGE_IMMUTABLE")
                if old and old["build"] != item["build"]:
                    raise conflict("SERVER_BUILD_APPROVAL_REQUIRED")
                if old and (policy_changed or old["enabled"] and not item["enabled"]):
                    for record in self.revisions(conn):
                        if any(
                            step["pin"]["connectionId"] == id
                            for step in flat_steps(record["lock"]["plan"]).values()
                        ):
                            blocked.append(
                                {
                                    "recipe": record["recipe"],
                                    "revision": record["revision"],
                                    "head": self.head(conn, record["recipe"])
                                    == record["revision"],
                                }
                            )
                changes.append(
                    {
                        "id": id,
                        "alias": alias,
                        "previousId": aliases.get(alias),
                        "policyChanged": policy_changed,
                        "enabled": item["enabled"],
                    }
                )
            # A declared connection's package is its alone, within this
            # file too.
            for record in declared.values():
                if sum(x["package"] == record["package"] for x in records) > 1:
                    raise conflict("PACKAGE_NAME_IN_USE", package=record["package"])
            blocked = sorted({(x["recipe"], x["revision"], x["head"]) for x in blocked})
            blocked = [
                {"recipe": recipe, "revision": revision, "head": head}
                for recipe, revision, head in blocked
            ]
            impact_digest = digest(
                {
                    "config": records,
                    "current": current,
                    "aliases": aliases,
                    "blocked": blocked,
                }
            )
            result = {
                "changes": changes,
                "blocked": blocked,
                "impactDigest": impact_digest,
            }
            if dry_run:
                return result
            if blocked and impact != impact_digest:
                raise conflict("IMPACT_ACCEPTANCE_REQUIRED", **result)
            for item, change in zip(records, changes):
                id, alias = item["id"], item["alias"]
                if item.get("kind") == "remote":
                    if id not in declared:
                        continue
                    record = declared[id]
                    self.remotes.audit_added(conn, actor, record, alias)
                else:
                    record = {k: v for k, v in item.items() if k != "alias"}
                record["policyVersion"] = (
                    new_id()
                    if change["policyChanged"]
                    else current[id]["policyVersion"]
                )
                conn.execute(
                    "INSERT INTO connections VALUES (%s,%s,%s) ON CONFLICT(workspace_id,id) DO UPDATE SET record=excluded.record",
                    (self.workspace, id, Jsonb(record)),
                )
                # A local rename releases the old alias, including a legacy
                # browser alias that otherwise shadows the bundled server.
                conn.execute(
                    "DELETE FROM aliases WHERE workspace_id=%s AND connection_id=%s AND alias<>%s",
                    (self.workspace, id, alias),
                )
                conn.execute(
                    "INSERT INTO aliases VALUES (%s,%s,%s) ON CONFLICT(workspace_id,alias) DO UPDATE SET connection_id=excluded.connection_id",
                    (self.workspace, alias, id),
                )
            self.storage.audit(
                conn, actor, "connections-apply", impactDigest=impact_digest
            )
            return result
