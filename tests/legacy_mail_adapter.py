"""Synthetic legacy adapter for compatibility tests only."""
from __future__ import annotations

import hashlib
import json
import re
import time
from contextlib import contextmanager

import psycopg
from psycopg import sql
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from orcheo.mailbox_binding import _origin
from legacy_mail_oauth import OAuthDenied, OAuthSubject
from orcheo.mail_contracts import (Grant, Refused, MutationUncertain, catalog, execute, validate_call, MAX_REQUEST)


def verifier(token):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise Refused()
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class Grants:
    def __init__(self, dsn, *, schema="orcheo_mail"):
        self.dsn = dsn
        self.schema = schema
        with self.transaction() as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                       (self.lock_key("initialize"),))
            db.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            db.execute("CREATE TABLE IF NOT EXISTS grants (verifier TEXT PRIMARY KEY, "
                       "record TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, "
                       "ordinal BIGINT GENERATED ALWAYS AS IDENTITY)")
            db.execute("CREATE TABLE IF NOT EXISTS claims (workspace TEXT, mailbox TEXT, "
                       "operation TEXT, key TEXT, digest TEXT NOT NULL, result TEXT, "
                       "PRIMARY KEY(workspace,mailbox,operation,key))")
            db.execute("CREATE TABLE IF NOT EXISTS oauth_bindings "
                       "(key TEXT PRIMARY KEY, not_before BIGINT NOT NULL, fresh_auth INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS oauth_policies "
                       "(key TEXT, policy TEXT, PRIMARY KEY(key,policy))")
            db.execute("CREATE TABLE IF NOT EXISTS mailbox_policies "
                       "(workspace TEXT, mailbox TEXT, policy TEXT, record TEXT NOT NULL, "
                       "ordinal BIGINT GENERATED ALWAYS AS IDENTITY, "
                       "PRIMARY KEY(workspace,mailbox,policy))")

    def lock_key(self, name):
        return f"orcheo-mail:{self.schema}:{name}"

    def set_schema(self, db):
        db.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))

    @contextmanager
    def admission_lock(self, db):
        # All processes use the same gate. A policy change holds it while
        # draining dispatches, so new readers cannot bypass the waiting writer.
        key = (self.lock_key("admission"),)
        db.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", key)
        try:
            yield
        finally:
            db.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", key)

    @contextmanager
    def dispatch_lock(self, exclusive=False):
        # Acquire the dispatch lock while holding admission. Readers release
        # admission before provider I/O; writers retain it until commit.
        with psycopg.connect(self.dsn, autocommit=True) as db:
            with self.admission_lock(db):
                function = "pg_advisory_lock" if exclusive else "pg_advisory_lock_shared"
                db.execute(f"SELECT {function}(hashtextextended(%s, 0))", (self.lock_key("dispatch"),))
                if exclusive:
                    yield
                    return
            yield

    @contextmanager
    def transaction(self):
        with psycopg.connect(self.dsn) as db:
            self.set_schema(db)
            yield db

    def issue(self, token, grant):
        self.issue_key(verifier(token), grant)

    def bind(self, subject, grant):
        self.issue_key(subject.key(), grant, oauth=True)

    def issue_key(self, digest, grant, oauth=False):
        grant.validate()
        if grant.authority_generation:
            raise Refused()
        # Direct enrollments carry a generation in memory. Keep the separately
        # hosted adapter's persisted grant format unchanged.
        record = json.dumps({k: v for k, v in grant.__dict__.items()
                             if k != "authority_generation"}, sort_keys=True)
        with self.dispatch_lock(exclusive=True), self.transaction() as db:
            policies = db.execute(
                "SELECT policy,record FROM mailbox_policies WHERE workspace=%s AND mailbox=%s ORDER BY ordinal",
                (grant.workspace, grant.mailbox),
            ).fetchall()
            if policies:
                latest_policy, latest_record = policies[-1]
                old = json.loads(latest_record)
                if _origin(old["origin"]) != _origin(grant.origin):
                    raise Refused()
                if grant.policy != latest_policy and any(p == grant.policy for p, _ in policies):
                    raise Refused()
                if grant.policy == latest_policy and (
                    set(old["operations"]) != set(grant.operations)
                    or set(old["recipients"]) != set(grant.recipients)
                ):
                    raise Refused()
            previous = None
            if oauth:
                previous = db.execute("SELECT record,revoked FROM grants WHERE verifier=%s",
                                      (digest,)).fetchone()
                if previous:
                    old = json.loads(previous[0])
                    if (not previous[1] or (old["workspace"], old["mailbox"], _origin(old["origin"]))
                            != (grant.workspace, grant.mailbox, _origin(grant.origin))):
                        raise Refused()
                if db.execute("SELECT 1 FROM oauth_policies WHERE key=%s AND policy=%s",
                              (digest, grant.policy)).fetchone():
                    raise Refused()
            history = []
            for stored, revoked in db.execute("SELECT record,revoked FROM grants ORDER BY ordinal"):
                old = json.loads(stored)
                if (old["workspace"], old["mailbox"]) != (grant.workspace, grant.mailbox):
                    continue
                history.append((old["policy"], revoked))
                if _origin(old["origin"]) != _origin(grant.origin):
                    raise Refused()
                if old["policy"] == grant.policy and (
                    set(old["operations"]) != set(grant.operations)
                    or set(old["recipients"]) != set(grant.recipients)
                ):
                    raise Refused()
            if history and grant.policy != history[-1][0] and any(
                version == grant.policy for version, _ in history
            ):
                raise Refused()
            if history and grant.policy == history[-1][0] and all(
                revoked for version, revoked in history if version == grant.policy
            ):
                raise Refused()
            # A policy change invalidates every older token for this mailbox.
            for old_digest, stored in db.execute("SELECT verifier,record FROM grants WHERE revoked=0"):
                old = json.loads(stored)
                if ((old["workspace"], old["mailbox"]) == (grant.workspace, grant.mailbox)
                        and old["policy"] != grant.policy):
                    db.execute("UPDATE grants SET revoked=1 WHERE verifier=%s", (old_digest,))
            # Keep the latest policy last in history. Only a revoked OAuth
            # subject can be rebound, and its earlier policies remain recorded.
            if previous:
                db.execute("DELETE FROM grants WHERE verifier=%s", (digest,))
            db.execute("INSERT INTO grants(verifier,record) VALUES (%s,%s)", (digest, record))
            db.execute("INSERT INTO mailbox_policies(workspace,mailbox,policy,record) "
                       "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                       (grant.workspace, grant.mailbox, grant.policy, record))
            if oauth:
                # A rebind must not grant new authority to an older access token.
                db.execute("INSERT INTO oauth_bindings VALUES (%s,%s,%s) ON CONFLICT (key) "
                           "DO UPDATE SET not_before=EXCLUDED.not_before, fresh_auth=EXCLUDED.fresh_auth",
                           (digest, int(time.time()) + 1, int(previous is not None)))
                db.execute("INSERT INTO oauth_policies VALUES (%s,%s)", (digest, grant.policy))

    def revoke(self, token):
        with self.dispatch_lock(exclusive=True), self.transaction() as db:
            db.execute("UPDATE grants SET revoked=1 WHERE verifier=%s", (verifier(token),))

    def unbind(self, subject):
        with self.dispatch_lock(exclusive=True), self.transaction() as db:
            db.execute("UPDATE grants SET revoked=1 WHERE verifier=%s", (subject.key(),))

    @contextmanager
    def authorized(self, token):
        with self.dispatch_lock():
            with self.transaction() as db:
                grant = self.lookup(db, token)
            yield grant

    def lookup(self, db, token):
        key = token.key() if isinstance(token, OAuthSubject) else verifier(token)
        if isinstance(token, OAuthSubject):
            binding = db.execute("SELECT not_before,fresh_auth FROM oauth_bindings WHERE key=%s", (key,)).fetchone()
            if not binding or type(token.issued_at) is not int or token.issued_at < binding[0]:
                raise Refused()
            if binding[1] and (type(token.authenticated_at) is not int or token.authenticated_at < binding[0]):
                raise Refused()
        row = db.execute("SELECT record,revoked FROM grants WHERE verifier=%s", (key,)).fetchone()
        if not row or row[1]:
            raise Refused()
        data = json.loads(row[0])
        data["operations"] = tuple(data["operations"])
        data["recipients"] = tuple(data["recipients"])
        grant = Grant(**data)
        grant.validate()
        if isinstance(token, OAuthSubject) and token.origin and _origin(grant.origin) != token.origin:
            raise Refused()
        return grant

    def call(self, token, provider, name, args):
        # A committed claim survives a process crash. An unfinished claim is
        # never dispatched again, even if the provider accepted the message.
        key = args.get("idempotencyKey") if isinstance(args, dict) else None
        with self.authorized(token) as grant:
            if key is None:
                return execute(provider, grant, name, args)
            validate_call(grant, name, args)
            if name not in ("send_email", "save_email_draft"):
                raise Refused()
            scope = (grant.workspace, grant.mailbox, name, key)
            fingerprint = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            with self.transaction() as db:
                claimed = db.execute("INSERT INTO claims VALUES (%s,%s,%s,%s,%s,NULL) "
                                     "ON CONFLICT DO NOTHING RETURNING key", (*scope, fingerprint)).fetchone()
                if not claimed:
                    row = db.execute("SELECT digest,result FROM claims WHERE workspace=%s AND mailbox=%s "
                                     "AND operation=%s AND key=%s", scope).fetchone()
                    if row[0] != fingerprint or row[1] is None:
                        raise Refused()
                    return json.loads(row[1])
            # Keep the dispatch fence across the committed claim, provider
            # call and result, without holding a transaction over I/O.
            result = execute(provider, grant, name, args)
            with self.transaction() as db:
                db.execute("UPDATE claims SET result=%s WHERE workspace=%s AND mailbox=%s "
                           "AND operation=%s AND key=%s", (json.dumps(result), *scope))
            return result



def create_app(grants, provider, oauth=None):
    def token_from(request):
        value = request.headers.get("authorization", "")
        if not value.startswith("Bearer "):
            raise OAuthDenied()
        token = value[7:]
        return oauth.identity(token) if oauth else token

    def unauthorized():
        headers = {"Cache-Control": "no-store"}
        headers["WWW-Authenticate"] = (oauth.challenge() + ', orcheo_mailbox="1"'
                                        if oauth else 'Bearer orcheo_mailbox="1"')
        return Response(status_code=401, headers=headers)

    async def metadata(request):
        return JSONResponse(oauth.metadata()) if oauth else Response(status_code=404)

    async def binding(request: Request):
        from starlette.concurrency import run_in_threadpool
        try:
            def read_binding():
                with grants.authorized(token_from(request)) as grant:
                    return grant.binding()
            value = await run_in_threadpool(read_binding)
            return JSONResponse(value, headers={"Cache-Control": "no-store"})
        except Exception:
            return unauthorized()

    async def rpc(request: Request):
        # The provider is synchronous. Run it in the thread pool so revocation
        # and unrelated requests do not block the ASGI event loop.
        from starlette.concurrency import run_in_threadpool

        try:
            # Introspection is synchronous network I/O. Run it off the event loop.
            token = await run_in_threadpool(token_from, request)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_REQUEST:
                    return Response(status_code=413)
            message = json.loads(body)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                return Response(status_code=400)
            def dispatch():
                method = message.get("method")
                params = message.get("params") or {}
                if method == "tools/call":
                    try:
                        result = grants.call(token, provider, params.get("name"), params.get("arguments", {}))
                    except MutationUncertain as exc:
                        result = {"items": exc.items}
                        return {"content": [{"type": "text", "text": json.dumps(result)}],
                                "structuredContent": result, "isError": True}
                    return {"content": [{"type": "text", "text": json.dumps(result)}],
                            "structuredContent": result, "isError": False}
                with grants.authorized(token) as grant:
                    if method == "server/discover":
                        return {"supportedVersions": ["2026-07-28"],
                                "capabilities": {"tools": {}},
                                "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "orcheo-mail", "version": "1"}}}
                    if method == "initialize":
                        return {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                                "serverInfo": {"name": "orcheo-mail", "version": "1"}}
                    if method == "notifications/initialized":
                        return None
                    if method == "tools/list":
                        return {"tools": [t for t in catalog() if t["name"] in grant.operations]}
                    raise Refused()
            result = await run_in_threadpool(dispatch)
            if "id" not in message:
                return Response(status_code=202)
            return JSONResponse({"jsonrpc": "2.0", "id": message["id"], "result": result},
                                headers={"Cache-Control": "no-store"})
        except OAuthDenied:
            return unauthorized()
        except Refused:
            return Response(status_code=403)
        except Exception:
            # Never include provider exceptions or message content in errors.
            return Response(status_code=503)

    return Starlette(routes=[
        Route("/.well-known/oauth-protected-resource/mcp", metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", metadata, methods=["GET"]),
        Route("/.well-known/orcheo-mailbox-binding", binding, methods=["GET"]),
        Route("/mcp", rpc, methods=["POST"]),
    ])
