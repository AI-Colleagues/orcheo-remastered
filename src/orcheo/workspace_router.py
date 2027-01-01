"""Route workspace URLs to isolated API instances in one server process."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import re

import anyio
from starlette.responses import RedirectResponse

from .auth import Auth
from .workspaces import exists, service_for, valid_id

PREFIX = re.compile(rb"^/w/([A-Za-z0-9_-]{1,64})(/.*)?$")
RESOURCE = re.compile(rb"^/\.well-known/oauth-protected-resource(/w/[A-Za-z0-9_-]{1,64})(/mcp)?$")
ISSUER = re.compile(rb"^/\.well-known/oauth-authorization-server(/w/[A-Za-z0-9_-]{1,64})$")
MAX_CACHED = 128


@dataclass
class Entry:
    api: object
    app: object
    lifespan: object
    users: int = 0


class WorkspaceRouter:
    def __init__(self, app, base, hub):
        self.app = app
        self.base = base
        self.hub = hub
        self.entries = OrderedDict()
        self.pending = {}
        self.lock = asyncio.Lock()

    def build(self, workspace):
        from .storage import Storage
        from .web import API

        storage = self.base.service.storage
        if not exists(Storage(storage.dsn, workspace, storage.directory)):
            return None
        service = service_for(workspace, development=self.base.service.development)
        path = "/w/" + workspace
        auth = Auth.from_env(service, "127.0.0.1", self.base.port, base_path=path)
        service.remotes.public_url = auth.issuer
        api = API(service, auth, self.base.synthetic, self.base.limits,
                  dev_reload=self.base.dev_reload)
        from .events import SharedNotifier

        api.notifier = SharedNotifier(service.storage, self.hub)
        return api

    async def load(self, workspace, old):
        try:
            if old:
                old.api.close()
                await old.lifespan.__aexit__(None, None, None)
            api = await anyio.to_thread.run_sync(self.build, workspace)
            if api is None:
                return None
            app = api.application()
            lifespan = api.lifespan(app)
            await lifespan.__aenter__()
            entry = Entry(api, app, lifespan)
            async with self.lock:
                self.entries[workspace] = entry
            return entry
        finally:
            async with self.lock:
                self.pending.pop(workspace, None)

    async def acquire(self, workspace):
        while True:
            async with self.lock:
                entry = self.entries.get(workspace)
                if entry is not None:
                    entry.users += 1
                    self.entries.move_to_end(workspace)
                    return entry
                task = self.pending.get(workspace)
                if task is None:
                    old = None
                    if len(self.entries) + len(self.pending) >= MAX_CACHED:
                        victim = next((key for key, value in self.entries.items() if not value.users), None)
                        if victim is None:
                            return None
                        old = self.entries.pop(victim)
                    task = asyncio.create_task(self.load(workspace, old))
                    self.pending[workspace] = task
            # A disconnected requester must not cancel a load shared by others.
            if await asyncio.shield(task) is None:
                return None

    def close(self):
        for entry in self.entries.values():
            entry.api.close()

    async def shutdown(self):
        if self.pending:
            await asyncio.gather(*list(self.pending.values()), return_exceptions=True)
        self.close()
        for entry in self.entries.values():
            await entry.lifespan.__aexit__(None, None, None)
        self.entries.clear()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            async def receive_lifespan():
                message = await receive()
                if message["type"] == "lifespan.shutdown":
                    await self.shutdown()
                return message

            return await self.app(scope, receive_lifespan, send)
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        raw = scope.get("raw_path", scope["path"].encode())
        resource, issuer = RESOURCE.fullmatch(raw), ISSUER.fullmatch(raw)
        match = PREFIX.fullmatch(raw)
        if resource or issuer:
            prefix = (resource or issuer).group(1)
            tail = (b"/.well-known/oauth-protected-resource/mcp" if resource
                    else b"/.well-known/oauth-authorization-server")
            workspace = prefix.split(b"/")[-1].decode()
        elif match:
            workspace = match.group(1).decode()
            prefix = b"/w/" + match.group(1)
            tail = match.group(2)
            if tail is None:
                return await RedirectResponse(prefix.decode() + "/", status_code=307)(scope, receive, send)
        else:
            return await self.app(scope, receive, send)
        if not valid_id(workspace):
            return await self.not_found(scope, receive, send)
        try:
            entry = await self.acquire(workspace)
        except Exception:
            from .web import failure

            return await failure("WORKSPACE_UNAVAILABLE", 1, 503)(scope, receive, send)
        if entry is None:
            return await self.not_found(scope, receive, send)
        child = dict(scope, raw_path=tail, path=tail.decode("latin-1"))
        try:
            await entry.app(child, receive, send)
        finally:
            entry.users -= 1

    @staticmethod
    async def not_found(scope, receive, send):
        from .web import json_reply

        await json_reply(404, {"version": 1, "ok": False, "data": None,
                               "diagnostics": [{"code": "NOT_FOUND"}]})(scope, receive, send)
