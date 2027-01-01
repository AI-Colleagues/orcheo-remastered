"""Supervised sequential worker with durable dispatch and outcome records."""

from __future__ import annotations

import asyncio
import fcntl
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import bundled, github_pr, mailbox_integration, stalwart
from .background import TRIGGER_ELIGIBLE
from .compiler import flat_steps, graph_path, invocation_key, invocation_path, write_limits
from .core import Diagnostic, conflict
from .mcp import StdioSession, get_profile, launch
from .remote import CallNotSent
from .runtime import Executor, check_result, execute
from .service import now
from .triggers import clear_drain


def enforce_policy(binding, definition, args):
    if binding.get("kind") == "remote":
        # A remote connection restricts which tools run, not their arguments.
        return
    policy = binding["policy"]
    if binding["package"] == "filesystem":
        if Path(args["path"]).suffix not in policy.get("extensions", []):
            raise conflict("DESTINATION_DENIED")


def authorize_reservation(run, step, effect):
    """Reserve each invocation once and count writes before transport send."""
    path = invocation_path(step)
    if step in run["steps"]:
        raise conflict("DISPATCH_NOT_AUTHORIZED", step=step)
    if effect != "write":
        return path
    limits = write_limits(run["writeSet"])
    qualified = graph_path(path)
    count = sum(
        graph_path(item.get("path", invocation_path(key))) == qualified
        for key, item in run["steps"].items()
    )
    if qualified not in limits or count >= limits[qualified]:
        raise conflict("DISPATCH_NOT_AUTHORIZED", step=step)
    return path


def current_cgroup():
    try:
        path = next(
            line.split("::", 1)[1]
            for line in Path("/proc/self/cgroup").read_text().splitlines()
            if line.startswith("0::")
        )
        if path == "/" or ".service" not in path:
            return None
        return path
    except (OSError, StopIteration):
        return None


def cgroup_clear(path, *, allow_self=False):
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or ".." in Path(path).parts
    ):
        return False
    group = Path("/sys/fs/cgroup") / path.lstrip("/")
    try:
        if not group.exists():
            return Path("/sys/fs/cgroup/cgroup.controllers").is_file()
        files = [group / "cgroup.procs", *group.rglob("*/cgroup.procs")]
        processes = {int(pid) for file in files for pid in file.read_text().split()}
        return not processes or (allow_self and processes == {os.getpid()})
    except (OSError, ValueError):
        return False


@contextmanager
def execution_slot(storage, *, synthetic=False, development=False):
    import json
    from .core import canonical

    storage.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = storage.directory / f"{storage.workspace}.worker.lock"
    with path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise conflict("WORKER_SLOT_HELD") from None
        marker = storage.directory / f"{storage.workspace}.worker-active"
        local = synthetic or development
        group = None if local else current_cgroup()
        try:
            if not local and (
                group is None or not cgroup_clear(group, allow_self=True)
            ):
                raise conflict("WORKER_CLEANUP_UNCONFIRMED")
            if marker.exists():
                try:
                    old = json.loads(marker.read_text())
                except (OSError, ValueError):
                    raise conflict("WORKER_CLEANUP_UNCONFIRMED") from None
                if local:
                    # Local workers have no cgroup. The dev launcher kills
                    # their process group before restarting them.
                    pid = old.get("pid")
                    if type(pid) is not int or pid <= 0:
                        raise conflict("WORKER_CLEANUP_UNCONFIRMED")
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        pass
                    except OSError:
                        raise conflict("WORKER_CLEANUP_UNCONFIRMED") from None
                    else:
                        raise conflict("WORKER_CLEANUP_UNCONFIRMED")
                elif not cgroup_clear(old.get("group"), allow_self=old.get("group") == group):
                    raise conflict("WORKER_CLEANUP_UNCONFIRMED")
            # Mark ownership durably before children may start. A replacement
            # checks the old cgroup even when the advisory session is gone.
            with marker.open("wb") as file:
                file.write(canonical({"pid": os.getpid(), "group": group}))
                file.flush()
                os.fsync(file.fileno())
            directory = os.open(storage.directory, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            try:
                yield
            finally:
                if local or cgroup_clear(group, allow_self=True):
                    marker.unlink(missing_ok=True)
                    directory = os.open(storage.directory, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)



def contains_credential(value, credential):
    """Detect any resolved secret in a tool result, including multi-secret profiles."""
    if isinstance(credential, dict):
        return any(contains_credential(value, secret) for secret in credential.values())
    if credential is None or credential == "":
        return False
    if not isinstance(credential, str):
        raise Diagnostic("WORKSPACE_SECRET_UNAVAILABLE")
    if isinstance(value, str):
        return credential in value
    if isinstance(value, dict):
        return any(contains_credential(k, credential) or contains_credential(v, credential)
                   for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_credential(v, credential) for v in value)
    return False


class LiveExecutor(Executor):
    def __init__(self, worker, run, record):
        self.worker = worker
        self.service = worker.service
        self.run_id = run["id"]
        self.record = record
        self.sessions = {}
        self.session_locks = {}
        self.sessions_lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.stopped = threading.Event()
        self.deadline = time.monotonic() + self.service.run_timeout

    def stop(self):
        with self.send_lock:
            self.stopped.set()

    @staticmethod
    def session_key(definition):
        connection = definition["pin"]["connectionId"]
        path = definition.get("_invocation", [])
        # A transport has one response reader. Independent child
        # invocations use independent sessions.
        return connection if len(path) < 2 else connection + "|" + invocation_key(path)

    def prepare(self, definition, args):
        pin = definition["pin"]
        connection_id = pin["connectionId"]
        with self.service.storage.transaction(
            execution=True, session=self.worker.session
        ) as (conn, _, _):
            run = self.service.run_record(conn, self.run_id)
            self.gate(conn, run)
            binding = self.service.check_pin(conn, definition)
        if binding.get("kind") == "remote":
            return self.prepare_remote(definition, binding, args)
        expected = {
            step["tool"]: step["pin"]["contractFingerprint"]
            for step in flat_steps(self.record["lock"]["plan"]).values()
            if step["pin"]["connectionId"] == connection_id
        }
        session_key = self.session_key(definition)
        previous = None
        # Revocation and rotation use the same lock. Spawn while holding it,
        # after closing the read transaction, then handshake outside the lock.
        with self.service.storage.lock():
            with self.service.storage.transaction(
                execution=True, session=self.worker.session, locked=True
            ) as (conn, _, _):
                self.gate(conn, self.service.run_record(conn, self.run_id))
                binding = self.service.check_pin(conn, definition)
                local_secret = self.service.workspace_secrets.resolve(conn, binding)
            session = self.sessions.get(session_key)
            if session is not None and getattr(session, "local_credential", None) != local_secret:
                previous = session
                session = None
            if session is None:
                if bundled.is_builtin(binding):
                    command, env = bundled.launch_server(
                        binding, self.service.storage, synthetic=self.worker.synthetic,
                        development=self.worker.development,
                        credential=local_secret,
                    )
                    timeout = bundled.TIMEOUT if binding["package"] == "browser" else 120
                else:
                    profile = get_profile(self.service.profiles, binding.get("profile"))
                    if not profile:
                        raise conflict("SERVER_PROFILE_UNAVAILABLE")
                    command, env = launch(profile, {**binding, "_resolvedSecret": local_secret},
                                          synthetic=self.worker.synthetic,
                                          development=self.worker.development)
                    timeout = profile.get("timeout", 30)
                session = StdioSession(command, env, timeout,
                                       lifetime=max(1, self.deadline - time.monotonic()),
                                       defer_initialize=True)
                session.local_credential = local_secret
                created = True
            else:
                created = False
        if previous is not None:
            previous.close()
        if created:
            session.initialize()
            self.sessions[session_key] = session
        session.prepare(expected)
        return session

    def prepare_remote(self, definition, binding, args):
        """One transport session per connection per run. Before each call,
        compare the step's own tool with its pinned fingerprint, listing
        again unless an acknowledged subscription shows no change, and check
        the arguments against the live input schema."""
        connection_id = self.session_key(definition)
        session = self.sessions.get(connection_id)
        if session is None:
            session = self.service.remotes.session(
                binding, lifetime=max(1, self.deadline - time.monotonic())
            )
            if github_pr.oauth_connection(binding):
                session = github_pr.OAuthSession(session)
            self.sessions[connection_id] = session
        mailbox_integration.check_session(binding, session)
        if "mailbox" in binding:
            # Authenticate the adapter outside the workspace transaction. The
            # adapter independently fences revocation at provider dispatch.
            mailbox_integration.dispatch(binding, self.service.workspace, session.header())
        tool = definition["tool"]
        session.prepare({tool: definition["pin"]["contractFingerprint"]}, {tool: args})
        if "mailbox" in binding:
            # Preparation can refresh credentials. Verify the exact header
            # frozen for the call before entering the workspace send lock.
            mailbox_integration.dispatch(binding, self.service.workspace, session.prepared_header())
        return session

    def gate(self, conn, run):
        if self.stopped.is_set() or time.monotonic() >= self.deadline:
            raise conflict("RUN_DEADLINE")
        if run["state"] != "running" or run.get("cancelRequested"):
            raise conflict("RUN_CANCELLED")
        if not self.service.grant_valid(conn, run["actor"]):
            raise conflict("ACCESS_REVOKED")
        if (
            self.service.executable(conn, self.record) != run["builds"]
            or run["runtime"] != self.service.runtime
        ):
            raise conflict("RUNTIME_CHANGED")

    async def invoke(self, step, definition, contract, args):
        # The workspace lock is released as soon as the bounded stdio send
        # returns. The reply is settled outside that lock.
        return await asyncio.to_thread(self.dispatch, step, definition, contract, args)

    async def invoke_custom(self, step, definition, args):
        from .nodes import invoke

        def compute():
            storage = self.service.storage
            with storage.transaction(write=True, execution=True, session=self.worker.session) as (conn, _, _):
                run = self.service.run_record(conn, self.run_id)
                self.gate(conn, run)
                if step in run["steps"]:
                    raise conflict("DISPATCH_NOT_AUTHORIZED", step=step)
                run["steps"][step] = {"step": step, "path": definition["_invocation"],
                                      "tool": definition["tool"], "effect": "read",
                                      "state": "dispatching", "started": now()}
                self.service.update_run(conn, run)
            try:
                result = invoke(definition["custom"], args)
                check_result({"result": definition["custom"]["result"]}, result, step)
            except Diagnostic as exc:
                self.stop()
                self.outcome(step, "failed", exc.data, sent=False)
                raise
            self.outcome(step, "succeeded", sent=False)
            return result

        return await asyncio.to_thread(compute)

    def dispatch(self, step, definition, contract, args):
        # A stdio or HTTP session has one response reader. Serialize calls
        # sharing a connection while allowing other connections to progress.
        connection = self.session_key(definition)
        with self.sessions_lock:
            lock = self.session_locks.setdefault(connection, threading.Lock())
        with lock:
            try:
                return self.dispatch_locked(step, definition, contract, args)
            except BaseException:
                # Prevent queued sibling calls from being sent after a failure.
                self.stop()
                raise
            finally:
                if "|" in connection:
                    session = self.sessions.pop(connection, None)
                    if session is not None:
                        session.close()

    def dispatch_locked(self, step, definition, contract, args):
        storage = self.service.storage
        path = f"/steps/{step}"
        reserved = False
        sending = False
        answered = False
        try:
            session = self.prepare(definition, args)
            if isinstance(session, stalwart.DirectSession):
                recipients = session.workflow_recipients(definition, args)
            if definition["effect"] == "write" and hasattr(session, "admit_write"):
                session.admit_write()
            with storage.lock():
                with storage.transaction(
                    write=True, execution=True, session=self.worker.session, locked=True
                ) as (conn, _, _):
                    run = self.service.run_record(conn, self.run_id)
                    self.gate(conn, run)
                    binding = self.service.check_pin(conn, definition)
                    if binding.get("kind") != "remote":
                        credential = self.service.workspace_secrets.resolve(conn, binding)
                        if credential != getattr(session, "local_credential", None):
                            raise conflict("WORKSPACE_SECRET_UNAVAILABLE")
                    enforce_policy(binding, definition, args)
                    path_parts = authorize_reservation(run, step, definition["effect"])
                    run["steps"][step] = {
                        "step": step,
                        "path": path_parts,
                        "tool": definition["tool"],
                        "effect": definition["effect"],
                        "state": "dispatching",
                        "started": now(),
                    }
                    self.service.update_run(conn, run)
                reserved = True
                # Drain invalidations once more after durable reservation.
                with self.send_lock:
                    if self.stopped.is_set() or time.monotonic() >= self.deadline:
                        raise conflict("RUN_DEADLINE")
                    session.validate_call(definition["tool"], args)
                    sending = True
                    request_id = session.send_call(definition["tool"], args)
            def next_page(page, method):
                # Each additional read observes the same cancellation, pin and
                # repository gates as the initial dispatch.
                self.prepare(definition, args)
                with storage.lock():
                    with storage.transaction(
                        execution=True, session=self.worker.session, locked=True
                    ) as (conn, _, _):
                        run = self.service.run_record(conn, self.run_id)
                        self.gate(conn, run)
                        binding = self.service.check_pin(conn, definition)
                        enforce_policy(binding, definition, args)
                    with self.send_lock:
                        if self.stopped.is_set() or time.monotonic() >= self.deadline:
                            raise conflict("RUN_DEADLINE")
                        return session.github_page(definition["tool"], args, page, method)

            if isinstance(session, github_pr.OAuthSession) and definition["tool"] in github_pr.OAUTH_TOOLS:
                result = session.call_result(
                    request_id, definition["tool"], contract, args=args, next_page=next_page
                )
            elif isinstance(session, stalwart.DirectSession):
                result = session.call_result(request_id, definition["tool"], contract,
                                             approved_recipients=recipients)
            else:
                result = session.call_result(request_id, definition["tool"], contract)
            credential = getattr(session, "local_credential", None)
            if credential and contains_credential(result, credential):
                raise Diagnostic("LOCAL_CREDENTIAL_EXPOSED")
            if getattr(session, "remote", False):
                # A remote reply that isn't an error settles the call, so a
                # write that succeeded is never unknown because of its shape.
                answered = True
            else:
                check_result(contract, result, step)
        except Diagnostic as exc:
            self.stop()
            if isinstance(exc, CallNotSent):
                # The transport rejected its final preflight before requesting
                # anything. Other send errors may have reached the server.
                sending = False
            if reserved:
                outcome = (
                    "unknown"
                    if sending and definition["effect"] == "write"
                    else "failed"
                )
                self.outcome(
                    step,
                    outcome,
                    {
                        "code": exc.data["code"],
                        "step": step,
                        "path": exc.data.get("path", path),
                    },
                    sent=sending,
                )
                if outcome == "unknown":
                    raise Diagnostic(
                        "WRITE_OUTCOME_UNKNOWN", step=step, path=path
                    ) from None
            raise Diagnostic(
                exc.data["code"], step=step, path=exc.data.get("path", path)
            ) from None
        except Exception:
            self.stop()
            # A commit may have succeeded while external finalization failed.
            # When this process still has its dedicated session and knows
            # that send never began, record the withheld call after verifying
            # the history. Otherwise recovery keeps the reservation unresolved.
            if (
                not sending
                and not self.worker.session.closed
                and not self.worker.session.broken
            ):
                with storage.transaction(write=True, session=self.worker.session) as (
                    conn,
                    _,
                    _,
                ):
                    run = self.service.run_record(conn, self.run_id)
                    item = run["steps"].get(step)
                    if item and item["state"] == "dispatching":
                        item.update(
                            state="failed",
                            sent=False,
                            finished=now(),
                            diagnostic={"code": "DISPATCH_WITHHELD", "step": step},
                        )
                        self.service.update_run(conn, run)
                raise Diagnostic("DISPATCH_WITHHELD", step=step, path=path) from None
            raise
        finally:
            if "session" in locals() and hasattr(session, "release_execution"):
                session.release_execution()
        self.outcome(step, "succeeded", sent=True)
        if answered:
            check_result(contract, result, step)
        return result

    def outcome(self, step, state, diagnostic=None, *, sent):
        # `sent` records whether the request began sending, so inspection can
        # tell a call that never left Orcheo from one the server answered.
        with self.service.storage.transaction(
            write=True, session=self.worker.session
        ) as (conn, _, _):
            run = self.service.run_record(conn, self.run_id)
            item = run["steps"][step]
            item.update(state=state, sent=sent, finished=now())
            if diagnostic:
                item["diagnostic"] = diagnostic
            self.service.update_run(conn, run)

    def close(self):
        for session in self.sessions.values():
            session.close()


class Worker:
    def __init__(self, service, *, synthetic=False):
        self.service = service
        self.synthetic = synthetic
        self.development = getattr(service, "development", False)
        self.session = None
        self.recovered = False

    @contextmanager
    def ownership(self):
        with execution_slot(self.service.storage, synthetic=self.synthetic,
                            development=self.development):
            with self.service.storage.connect() as conn:
                acquired = conn.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS held",
                    (self.service.workspace,),
                ).fetchone()["held"]
                conn.commit()
                if not acquired:
                    raise conflict("WORKER_SESSION_HELD")
                self.session = conn
                self.recovered = False
                try:
                    self.prepare()
                    yield
                finally:
                    self.session = None

    def prepare(self):
        """Recover interrupted runs once, before the first claim.

        Recovery belongs to execution, so while the workspace is paused it
        waits for execution to resume and the worker stays up. Returns whether
        claims may begin. History that cannot be verified still raises.
        """
        if not self.recovered:
            try:
                self.recover()
            except Diagnostic as exc:
                if exc.data["code"] != "WORKSPACE_PAUSED":
                    raise
                return False
            self.recovered = True
        return True

    def recover(self):
        # A shared worker visits many workspaces. Avoid advancing the history
        # head on every visit when there is nothing to recover.
        with self.service.storage.transaction(
            execution=True, session=self.session
        ) as (conn, _, _):
            running = conn.execute(
                "SELECT 1 FROM runs WHERE workspace_id=%s AND record->>'state'='running' LIMIT 1",
                (self.service.workspace,),
            ).fetchone()
        if not running:
            return
        with self.service.storage.transaction(
            write=True, execution=True, session=self.session
        ) as (conn, _, _):
            rows = conn.execute(
                "SELECT record FROM runs WHERE workspace_id=%s AND record->>'state'='running'",
                (self.service.workspace,),
            ).fetchall()
            for row in rows:
                run = row["record"]
                for step in run["steps"].values():
                    if step["state"] == "dispatching":
                        step["state"] = (
                            "unknown" if step["effect"] == "write" else "failed"
                        )
                        step["finished"] = now()
                unknown = any(
                    step["state"] == "unknown" for step in run["steps"].values()
                )
                self.service.finish_run(
                    run,
                    "unknown" if unknown else "failed",
                    {"code": "WORKER_INTERRUPTED"},
                )
                self.service.update_run(conn, run)

    def claim(self, run_id=None):
        """Claim the next run, or one specific queued run for ID delivery.

        The caller must hold worker ownership. A duplicate or stale ID
        returns None without changing history.
        """
        if run_id is not None:
            from .background import task_ids

            task_ids(self.service.workspace, run_id)
        # Avoid advancing the history when the queue is empty.
        with self.service.storage.lock():
            with self.service.storage.transaction(
                execution=True, session=self.session, locked=True
            ) as (conn, _, _):
                # Paused triggers wait except for the one firing explicitly
                # allowed to drain after a calendar evaluation limit.
                row = conn.execute(
                    f"""
                    SELECT record FROM runs r WHERE workspace_id=%s
                      AND (%s::text IS NULL OR r.id=%s)
                      AND record->>'state'='queued'
                      AND {TRIGGER_ELIGIBLE}
                    ORDER BY created LIMIT 1
                    """,
                    (self.service.workspace, run_id, run_id),
                ).fetchone()
            if not row:
                return None
            with self.service.storage.transaction(
                write=True, execution=True, session=self.session, locked=True
            ) as (conn, _, _):
                run = row["record"]
                clear_drain(conn, self.service.workspace, run)
                record = self.service.revision(conn, run["recipe"], run["revision"])
                try:
                    if not self.service.grant_valid(conn, run["actor"]):
                        raise conflict("ACCESS_REVOKED")
                    run["builds"] = self.service.executable(conn, record)
                    run["runtime"] = self.service.runtime
                    run.update(state="running", started=now())
                except Diagnostic as exc:
                    self.service.finish_run(run, "failed", exc.data)
                self.service.update_run(conn, run)
                return run, record

    def run_once(self, run_id=None):
        claimed = self.claim(run_id)
        if not claimed:
            return False
        run, record = claimed
        if run["state"] != "running":
            return True
        executor = LiveExecutor(self, run, record)
        diagnostic = None
        output = None
        try:

            async def invoke():
                return await asyncio.wait_for(
                    execute(
                        record["lock"]["plan"],
                        record["lock"]["manifests"],
                        self.service.decrypt(run["inputs"]),
                        executor,
                        tool_concurrency=self.service.tool_concurrency,
                    ),
                    timeout=self.service.run_timeout,
                )

            output = asyncio.run(invoke())
        except TimeoutError:
            diagnostic = {"code": "RUN_DEADLINE"}
        except Diagnostic as exc:
            diagnostic = exc.data
        except Exception:
            diagnostic = {"code": "WORKER_OPERATIONAL_FAILURE"}
            if self.session.closed or self.session.broken:
                raise
        finally:
            executor.close()
        with self.service.storage.transaction(write=True, session=self.session) as (
            conn,
            _,
            _,
        ):
            run = self.service.run_record(conn, run["id"])
            if (
                diagnostic
                and diagnostic.get("step")
                and diagnostic["step"] not in run["steps"]
            ):
                step = diagnostic["step"]
                # The step failed before its call was reserved, so nothing
                # was sent.
                run["steps"][step] = {
                    "step": step,
                    "path": invocation_path(step),
                    "state": "failed",
                    "sent": False,
                    "diagnostic": diagnostic,
                    "finished": now(),
                }
            for step in run["steps"].values():
                if step["state"] == "dispatching":
                    step["state"] = (
                        "unknown" if step.get("effect") == "write" else "failed"
                    )
                    step["finished"] = now()
            unresolved = any(
                step["state"] == "unknown" and step.get("effect") == "write"
                for step in run["steps"].values()
            )
            state = (
                "unknown"
                if unresolved
                else "cancelled"
                if run.get("cancelRequested")
                else "failed"
                if diagnostic
                else "succeeded"
            )
            if state == "succeeded":
                run["outputs"] = self.service.encrypt(output)
            self.service.finish_run(run, state, diagnostic)
            self.service.update_run(conn, run)
        return True

    def probe(self):
        """Run at most one claim for the explicit operator recovery probe."""
        with self.ownership():
            if not self.prepare():
                raise conflict("WORKSPACE_PAUSED")
            return self.run_once()
