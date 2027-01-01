"""Route workspace URLs to isolated API instances in one server process."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import re

import anyio
from starlette.responses import RedirectResponse

from .auth import Auth
from .workspaces import existing, service_for, valid_id

PREFIX = re.compile(rb"^/w/([A-Za-z0-9_-]{1,64})(/.*)?$")
RESOURCE = re.compile(rb"^/\.well-known/oauth-protected-resource(/w/[A-Za-z0-9_-]{1,64})(/mcp)?$")
ISSUER = re.compile(rb"^/\.well-known/oauth-authorization-server(/w/[A-Za-z0-9_-]{1,64})$")
MAX_CACHED = 128


class NoRoom(Exception):
    """Every cached workspace is serving a request."""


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
        self.unchecked = {}
        self.checker = None
        self.lock = asyncio.Lock()

    def existing(self, workspaces):
        return existing(self.base.service.storage, workspaces)

    def build(self, workspace):
        from .web import API

        service = service_for(workspace, development=self.base.service.development)
        path = "/w/" + workspace
        auth = Auth.from_env(service, "127.0.0.1", self.base.port, base_path=path)
        service.remotes.public_url = auth.issuer
        api = API(service, auth, self.base.synthetic, self.base.limits,
                  dev_reload=self.base.dev_reload)
        from .events import SharedNotifier

        api.notifier = SharedNotifier(service.storage, self.hub)
        return api

    async def known(self, workspace):
        """Whether the workspace exists. IDs that arrive together share one
        query, so made-up IDs never hold more than one database connection."""
        future = self.unchecked.get(workspace)
        if future is None:
            future = self.unchecked[workspace] = asyncio.get_running_loop().create_future()
            if self.checker is None:
                self.checker = asyncio.create_task(self.check())
        return await asyncio.shield(future)

    async def check(self):
        try:
            while self.unchecked:
                batch, self.unchecked = self.unchecked, {}
                try:
                    found = await anyio.to_thread.run_sync(self.existing, list(batch))
                except Exception as exc:
                    for future in batch.values():
                        future.set_exception(exc)
                        future.exception()  # Every waiter may have gone.
                else:
                    for workspace, future in batch.items():
                        future.set_result(workspace in found)
        finally:
            self.checker = None

    def full_and_busy(self):
        return (len(self.entries) >= MAX_CACHED
                and all(entry.users for entry in self.entries.values()))

    @staticmethod
    async def stop(entry):
        entry.api.close()
        await entry.lifespan.__aexit__(None, None, None)

    async def load(self, workspace):
        try:
            api = await anyio.to_thread.run_sync(self.build, workspace)
            app = api.application()
            entry = Entry(api, app, api.lifespan(app))
            await entry.lifespan.__aenter__()
            old = None
            async with self.lock:
                full = self.full_and_busy()
                if not full:
                    if len(self.entries) >= MAX_CACHED:
                        idle = next(key for key, value in self.entries.items() if not value.users)
                        old = self.entries.pop(idle)
                    self.entries[workspace] = entry
            if old:
                await self.stop(old)
            if full:
                await self.stop(entry)
                raise NoRoom
        finally:
            async with self.lock:
                self.pending.pop(workspace, None)

    async def acquire(self, workspace):
        """The workspace's API, counted as in use, or None if there is no such
        workspace."""
        found = False
        while True:
            async with self.lock:
                entry = self.entries.get(workspace)
                if entry is not None:
                    entry.users += 1
                    self.entries.move_to_end(workspace)
                    return entry
                task = self.pending.get(workspace)
                if task is None and found:
                    if self.full_and_busy():
                        raise NoRoom
                    task = self.pending[workspace] = asyncio.create_task(self.load(workspace))
            if task is not None:
                # A disconnected requester must not cancel a load shared by others.
                await asyncio.shield(task)
            elif await self.known(workspace):
                # Only a workspace that exists may take room in the cache.
                found = True
            else:
                return None

    def close(self):
        for entry in self.entries.values():
            entry.api.close()

    async def shutdown(self):
        running = [task for task in (self.checker, *self.pending.values()) if task]
        if running:
            await asyncio.gather(*running, return_exceptions=True)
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
        except NoRoom:
            from .web import failure

            busy = failure("SERVICE_BUSY", 1, 503, [("Retry-After", "5")])
            return await busy(scope, receive, send)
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
