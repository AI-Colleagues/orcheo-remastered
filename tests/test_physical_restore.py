"""Opt-in physical PostgreSQL 17 base-backup and WAL recovery acceptance drills."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
import pytest
from cryptography.fernet import Fernet

from orcheo.api import create_server
from orcheo.core import Diagnostic, new_id
from orcheo.doctor import diagnose
from orcheo.storage import Storage
from orcheo.worker import Worker
from test_service import (
    INPUTS,
    RECIPE,
    TOKEN,
    compatibility,
    environment,
    publish,
    submit,
    work,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("ORCHEO_PHYSICAL_RESTORE") != "1",
    reason="requires opt-in disposable physical PostgreSQL clusters",
)


class PhysicalCluster:
    def __init__(self, path):
        self.path = path
        self.path.mkdir()
        self.data = path / "data"
        self.port = 55437
        self.socket = path / "socket"
        # A Unix socket path is limited to about 100 bytes (103 on macOS), which
        # a deep temporary directory can exceed.
        self.short_socket = len(str(self.socket / f".s.PGSQL.{self.port}")) > 100
        if self.short_socket:
            self.socket = Path(tempfile.mkdtemp(prefix="orcheo-pg-", dir="/tmp"))
        else:
            self.socket.mkdir()
        self.archive = path / "archive"
        self.archive.mkdir()
        self.log = path / "postgres.log"
        # ORCHEO_PG_BINDIR selects a server version when several are installed.
        self.bin = Path(
            os.environ.get("ORCHEO_PG_BINDIR")
            or subprocess.check_output(["pg_config", "--bindir"], text=True).strip()
        )
        self.user = subprocess.check_output(["id", "-un"], text=True).strip()
        self.dsn = (
            f"host={self.socket} port={self.port} user={self.user} dbname=postgres"
        )
        self.run("initdb", "-D", self.data, "-A", "trust", "--no-locale", "-E", "UTF8")
        with (self.data / "postgresql.conf").open("a") as config:
            config.write(f"""
listen_addresses = ''
port = {self.port}
unix_socket_directories = '{self.socket}'
wal_level = replica
archive_mode = on
archive_command = 'test ! -f "{self.archive}/%f" && cp "%p" "{self.archive}/%f"'
max_wal_senders = 4
shared_buffers = '16MB'
max_connections = 30
synchronous_commit = on
fsync = on
full_page_writes = on
""")
        self.running = False
        self.start()

    def run(self, command, *args):
        process = subprocess.run(
            [str(self.bin / command), *map(str, args)],
            capture_output=True,
            text=True,
            timeout=90,
            # PostgreSQL refuses to start on macOS without a valid locale.
            env={**os.environ, "LC_ALL": os.environ.get("LC_ALL") or "C"},
        )
        if process.returncode:
            raise RuntimeError(
                f"{command} failed ({process.returncode}): {process.stderr[-1200:]}"
            )
        return process.stdout

    def start(self):
        try:
            self.run(
                "pg_ctl", "-D", self.data, "-l", self.log, "-w", "-t", "60", "start"
            )
        except RuntimeError as exc:
            raise RuntimeError(self.log.read_text()[-5000:]) from exc
        self.running = True
        deadline = time.monotonic() + 60
        while self.query("SELECT pg_is_in_recovery()")[0]:
            assert time.monotonic() < deadline, self.log.read_text()[-5000:]
            time.sleep(0.1)

    def stop(self, mode="fast"):
        if self.running:
            self.run("pg_ctl", "-D", self.data, "-m", mode, "-w", "stop")
            self.running = False

    def query(self, query, params=()):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            return conn.execute(query, params).fetchone()

    def backup(self, name):
        destination = self.path / name
        self.run(
            "pg_basebackup",
            "-h",
            self.socket,
            "-p",
            self.port,
            "-U",
            self.user,
            "-D",
            destination,
            "-X",
            "stream",
            "-c",
            "fast",
        )
        return destination

    def restore_point(self):
        name = "orcheo_" + new_id()
        segment = self.query(
            "SELECT pg_walfile_name(pg_create_restore_point(%s))", (name,)
        )[0]
        self.query("SELECT pg_switch_wal()")
        deadline = time.monotonic() + 45
        while not (self.archive / segment).exists():
            assert time.monotonic() < deadline, self.log.read_text()[-5000:]
            time.sleep(0.1)
        return name

    def restore(self, backup, point=None):
        self.stop("immediate")
        shutil.rmtree(self.data)
        shutil.copytree(backup, self.data, symlinks=True)
        if point:
            (self.data / "recovery.signal").touch()
            with (self.data / "postgresql.conf").open("a") as config:
                config.write(f"""
restore_command = 'cp "{self.archive}/%f" "%p"'
recovery_target_name = '{point}'
recovery_target_timeline = 'current'
recovery_target_action = 'promote'
""")
        self.start()


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    cluster = PhysicalCluster(tmp_path / "postgres")
    monkeypatch.setenv("ORCHEO_TEST_DSN", cluster.dsn)
    try:
        yield cluster
    finally:
        cluster.stop()
        if cluster.short_socket:
            shutil.rmtree(cluster.socket, ignore_errors=True)


def workspace(tmp_path, mode="normal"):
    root = os.environ.get("ORCHEO_TEST_EXTERNAL_ROOT")
    external = Path(root) / new_id() if root else tmp_path / "independent-state"
    external.mkdir(parents=True)
    service, _, exports = environment(
        tmp_path / "service", mode=mode, external_dir=external
    )
    return service, exports


def pause(service, value):
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), value
    )


def retry(service, publication, key, reviewed):
    return service.submit(
        TOKEN, RECIPE, publication["revision"], INPUTS, ["save"], reviewed, key
    )


def assert_paused(service, code):
    with pytest.raises(Diagnostic, match=code):
        service.epoch(TOKEN)


def test_complete_wal_replay_preserves_unknown_success_and_queued_work(
    cluster, tmp_path
):
    service, exports = workspace(tmp_path, "lost-once")
    published = publish(service)
    compatibility(service)
    first, key1, approval1 = submit(service, published)
    base = cluster.backup("queued-base")
    work(service)
    assert service.get_run(TOKEN, first["id"])["state"] == "unknown"
    second, key2, approval2 = submit(service, published)
    work(service)
    assert service.get_run(TOKEN, second["id"])["state"] == "succeeded"
    third, _, _ = submit(service, published)
    pause(service, True)
    target = cluster.restore_point()
    assert (exports / "attempts").read_text().splitlines() == ["write", "write"]
    cluster.restore(base, target)
    assert_paused(service, "WORKSPACE_PAUSED")
    pause(service, False)
    assert retry(service, published, key1, approval1)["id"] == first["id"]
    assert retry(service, published, key2, approval2)["id"] == second["id"]
    assert service.get_run(TOKEN, first["id"])["state"] == "unknown"
    assert service.get_run(TOKEN, second["id"])["state"] == "succeeded"
    work(service)
    assert service.get_run(TOKEN, third["id"])["state"] == "succeeded"
    assert (exports / "attempts").read_text().splitlines() == [
        "write",
        "write",
        "write",
    ]


def test_unannounced_restore_while_api_is_alive_and_replacement_without_state(
    cluster, tmp_path
):
    service, exports = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    base = cluster.backup("before-cancel")
    service.cancel(TOKEN, run["id"])
    api = create_server(service, port=0, synthetic=True)
    thread = Thread(target=api.serve_forever, daemon=True)
    thread.start()

    def api_epoch():
        request = Request(
            f"http://127.0.0.1:{api.server_port}/workspace/epoch",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        assert api_epoch()[0] == 200
        cluster.restore(base)
        status, response = api_epoch()
        assert (
            status == 409 and response["diagnostics"][0]["code"] == "HISTORY_UNVERIFIED"
        )
        assert service.storage.state()["paused"]
        assert (
            service.get_run(TOKEN, run["id"])["recoveryStatus"] == "unverified_snapshot"
        )
        with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
            pause(service, False)
        with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
            with Worker(service, synthetic=True).ownership():
                pass
        replacement = Storage(
            cluster.dsn, service.workspace, tmp_path / "replacement-external-state"
        )
        with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
            with replacement.transaction(execution=True):
                pass
        assert replacement.state()["paused"]
        assert not (exports / "attempts").exists()
    finally:
        api.shutdown()
        api.server_close()
        thread.join(timeout=3)


def test_base_only_lost_history_marks_runs_unknown_and_rejects_lost_epoch_keys(
    cluster, tmp_path
):
    service, exports = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    first, key1, approval1 = submit(service, published)
    base = cluster.backup("queued-base")
    work(service)
    second, key2, approval2 = submit(service, published)
    work(service)
    later = cluster.backup("complete-history")
    later_head = service.storage.state()["committed"]
    cluster.restore(base)
    # The preflight sees the restored database disagree with the state
    # volume, and leaves the volume exactly as it found it.
    state = service.storage.state_path.read_bytes()
    checks = {
        item["check"]: item
        for item in diagnose(
            {
                "ORCHEO_DSN": cluster.dsn,
                "ORCHEO_WORKSPACE": service.workspace,
                "ORCHEO_STATE_DIR": str(service.storage.directory),
                "ORCHEO_PAYLOAD_KEY": Fernet.generate_key().decode(),
            }
        )[0]["checks"]
    }
    assert checks["database"]["status"] == "pass"
    assert checks["history"]["code"] == "HISTORY_UNVERIFIED"
    assert service.storage.state_path.read_bytes() == state
    assert_paused(service, "HISTORY_UNVERIFIED")
    service.storage.acknowledge_loss(
        lambda conn: service.authorize(conn, TOKEN, "administer"),
        "physical restore omitted WAL",
    )
    pause(service, False)
    assert service.epoch(TOKEN)["epoch"] != key1.split(":")[0]
    assert retry(service, published, key1, approval1)["id"] == first["id"]
    assert service.get_run(TOKEN, first["id"])["state"] == "unknown"
    with pytest.raises(Diagnostic, match="REQUEST_EPOCH_LOST"):
        retry(service, published, key2, approval2)
    with pytest.raises(Diagnostic, match="INVALID_REQUEST_KEY"):
        retry(service, published, key2.split(":")[1], approval2)
    new, _, _ = submit(service, published)
    work(service)
    assert service.get_run(TOKEN, new["id"])["state"] == "succeeded"
    assert (exports / "attempts").read_text().splitlines() == [
        "write",
        "write",
        "write",
    ]
    # A fresh installed CLI gets the new epoch, then must preserve the
    # caller's complete old key on an attempted retry.
    api = create_server(service, port=0, synthetic=True)
    thread = Thread(target=api.serve_forever, daemon=True)
    thread.start()
    try:
        import sys

        env = {
            **os.environ,
            "ORCHEO_URL": f"http://127.0.0.1:{api.server_port}",
            "ORCHEO_TOKEN": TOKEN,
        }
        prefix = [sys.executable, "-m", "orcheo.cli"]
        epoch = subprocess.run(
            [*prefix, "runs", "new-key", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert (
            json.loads(epoch.stdout)["data"]["key"].split(":")[0]
            == service.epoch(TOKEN)["epoch"]
        )
        input_file = tmp_path / "input.json"
        input_file.write_text(json.dumps(INPUTS))
        old = subprocess.run(
            [
                *prefix,
                "run",
                f"{RECIPE}@{published['revision']}",
                "--input",
                str(input_file),
                "--allow-write",
                "save",
                "--approval",
                json.dumps(approval2),
                "--key",
                key2,
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert (
            old.returncode == 3
            and json.loads(old.stdout)["diagnostics"][0]["code"] == "REQUEST_EPOCH_LOST"
        )
    finally:
        api.shutdown()
        api.server_close()
        thread.join(timeout=3)
    while service.storage.state()["committed"]["number"] < later_head["number"]:
        with service.storage.transaction(write=True):
            pass
    assert service.storage.state()["committed"]["number"] == later_head["number"]
    assert service.storage.state()["committed"]["epoch"] != later_head["epoch"]
    cluster.restore(later)
    assert_paused(service, "HISTORY_UNVERIFIED")


def test_physical_restore_with_pending_reservation_and_exact_wal_recovery(
    cluster, tmp_path, monkeypatch
):
    service, exports = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    base = cluster.backup("before-cancel")
    original_save = service.storage.save_state

    def interrupted(state):
        if state["pending"] is None and service.storage.state()["pending"] is not None:
            raise OSError("simulated loss after durable database commit")
        original_save(state)

    with monkeypatch.context() as patch:
        patch.setattr(service.storage, "save_state", interrupted)
        with pytest.raises(OSError):
            service.cancel(TOKEN, run["id"])
    pending = service.storage.state()["pending"]
    assert pending is not None
    target = cluster.restore_point()
    cluster.restore(base)
    assert_paused(service, "HISTORY_UNVERIFIED")
    assert service.storage.state()["pending"] == pending
    with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
        pause(service, False)
    # A separate physical restore recreates the exact committed reservation.
    cluster.restore(base, target)
    assert_paused(service, "WORKSPACE_PAUSED")
    assert service.storage.state()["pending"] is None
    pause(service, False)
    assert service.get_run(TOKEN, run["id"])["state"] == "cancelled"
    assert not (exports / "attempts").exists()


def test_interrupted_loss_acknowledgment_reservation_remains_paused(
    cluster, tmp_path, monkeypatch
):
    service, _ = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    submit(service, published)
    backup = cluster.backup("before-head")
    service.storage.pause(
        lambda conn: service.authorize(conn, TOKEN, "administer"), True
    )
    cluster.restore(backup)
    assert_paused(service, "HISTORY_UNVERIFIED")
    original_save = service.storage.save_state

    def interrupted(state):
        if state["pending"] is None and service.storage.state()["pending"] is not None:
            raise OSError("interrupted loss finalization")
        original_save(state)

    with monkeypatch.context() as patch:
        patch.setattr(service.storage, "save_state", interrupted)
        with pytest.raises(OSError):
            service.storage.acknowledge_loss(
                lambda conn: service.authorize(conn, TOKEN, "administer"), "lost WAL"
            )
    assert service.storage.state()["pending"] is not None
    # Fresh verification can finalize the exact loss-acknowledgment head,
    # but does not reopen execution.
    assert_paused(service, "WORKSPACE_PAUSED")
    assert service.storage.state()["pending"] is None
    pause(service, False)
    assert (
        service.epoch(TOKEN)["epoch"] == service.storage.state()["committed"]["epoch"]
    )


def test_divergent_physical_snapshot_at_same_transaction_number(cluster, tmp_path):
    from psycopg.types.json import Jsonb

    service, exports = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    base = cluster.backup("before-cancel")
    service.cancel(TOKEN, run["id"])
    exact = service.storage.state()["committed"]
    cluster.restore(base)
    # Construct a forked physical database history at the same counter.
    # A different transaction ID must never verify as the cancelled history.
    divergent = {**exact, "transaction": new_id()}
    with psycopg.connect(cluster.dsn) as conn:
        conn.execute(
            "UPDATE workspaces SET head=%s WHERE workspace_id=%s",
            (Jsonb(divergent), service.workspace),
        )
    forked = cluster.backup("divergent")
    cluster.restore(forked)
    assert_paused(service, "HISTORY_UNVERIFIED")
    assert service.storage.state()["committed"] == exact
    assert service.get_run(TOKEN, run["id"])["state"] == "queued"
    with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
        with Worker(service, synthetic=True).ownership():
            pass
    assert not (exports / "attempts").exists()


@pytest.mark.parametrize("operation", ["cancel", "loss-ack"])
def test_interruption_during_external_replace_before_commit(
    cluster, tmp_path, monkeypatch, operation
):
    service, exports = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    base = cluster.backup("before-reservation")
    if operation == "loss-ack":
        service.cancel(TOKEN, run["id"])
        cluster.restore(base)
        assert_paused(service, "HISTORY_UNVERIFIED")

    prior_head = service.storage.state()["committed"]
    original = os.replace

    def replace_then_interrupt(source, destination):
        original(source, destination)
        if Path(destination) == service.storage.state_path:
            current = service.storage.state()
            if current["pending"] is not None:
                raise OSError("interruption during external reservation replacement")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", replace_then_interrupt)
        with pytest.raises(OSError):
            if operation == "cancel":
                service.cancel(TOKEN, run["id"])
            else:
                service.storage.acknowledge_loss(
                    lambda conn: service.authorize(conn, TOKEN, "administer"),
                    "loss before commit",
                )
    pending = service.storage.state()["pending"]
    assert pending is not None and pending != prior_head
    cluster.restore(base)
    assert_paused(service, "HISTORY_UNVERIFIED")
    with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
        pause(service, False)
    assert not (exports / "attempts").exists()


def test_restore_dispatch_reservation_reconciles_exact_wal_without_replay(
    cluster, tmp_path
):
    service, exports = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    run, key, reviewed = submit(service, published)
    base = cluster.backup("before-dispatch")
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        claimed, _ = worker.claim()
        with service.storage.transaction(write=True, session=worker.session) as (
            conn,
            _,
            _,
        ):
            claimed["steps"]["save"] = {
                "step": "save",
                "effect": "write",
                "state": "dispatching",
            }
            service.update_run(conn, claimed)
    # Simulate the external effect of a dispatched call and a lost reply.
    (exports / "latest.md").write_text("already written")
    pause(service, True)
    target = cluster.restore_point()
    cluster.restore(base, target)
    assert_paused(service, "WORKSPACE_PAUSED")
    pause(service, False)
    with Worker(service, synthetic=True).ownership() as _:
        pass
    assert retry(service, published, key, reviewed)["id"] == run["id"]
    assert service.get_run(TOKEN, run["id"])["state"] == "unknown"
    assert (exports / "latest.md").read_text() == "already written"
    assert not (exports / "attempts").exists()


@pytest.mark.parametrize("finalize", [False, True])
def test_restore_while_live_api_cancellation_finalization_is_blocked(
    cluster, tmp_path, monkeypatch, finalize
):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
    from threading import Event

    service, exports = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    base = cluster.backup("queued-before-race")
    api = create_server(service, port=0, synthetic=True)
    thread = Thread(target=api.serve_forever, daemon=True)
    thread.start()
    original = service.storage.save_state
    reached, release = Event(), Event()

    def blocked_finalization(state):
        if (
            not reached.is_set()
            and state["pending"] is None
            and service.storage.state()["pending"] is not None
        ):
            reached.set()
            assert release.wait(50)
            if not finalize:
                raise OSError("API interrupted after cancellation commit")
        original(state)

    def cancel():
        request = Request(
            f"http://127.0.0.1:{api.server_port}/runs/{run['id']}/cancel",
            method="POST",
            data=b"{}",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=60) as response:
                return response.status
        except HTTPError as exc:
            return exc.code

    def claim():
        with pytest.raises(Diagnostic, match="HISTORY_UNVERIFIED"):
            with Worker(service, synthetic=True).ownership():
                pass

    try:
        with monkeypatch.context() as patch:
            patch.setattr(service.storage, "save_state", blocked_finalization)
            with ThreadPoolExecutor(2) as pool:
                cancelling = pool.submit(cancel)
                assert reached.wait(10)
                target = cluster.restore_point()
                cluster.restore(base)
                claiming = pool.submit(claim)
                try:
                    with pytest.raises(FutureTimeout):
                        claiming.result(timeout=0.1)
                finally:
                    release.set()
                assert cancelling.result(timeout=20) == (200 if finalize else 500)
                claiming.result(timeout=20)
        assert_paused(service, "HISTORY_UNVERIFIED")
        assert not (exports / "attempts").exists()
        # Restart the API and recover the cancellation's precise WAL history.
        api.shutdown()
        thread.join(timeout=3)
        cluster.restore(base, target)
        assert_paused(service, "WORKSPACE_PAUSED")
        pause(service, False)
        assert service.get_run(TOKEN, run["id"])["state"] == "cancelled"
    finally:
        release.set()
        if thread.is_alive():
            api.shutdown()
        api.server_close()
        thread.join(timeout=3)


def test_dispatch_finalization_error_withholds_real_mcp_call(
    cluster, tmp_path, monkeypatch
):
    service, exports = workspace(tmp_path)
    published = publish(service)
    compatibility(service)
    run, _, _ = submit(service, published)
    original = service.storage.save_state
    interrupted = False

    def fail_write_finalization(state):
        nonlocal interrupted
        if (
            not interrupted
            and state["pending"] is None
            and service.storage.state()["pending"] is not None
        ):
            with service.storage.connect() as conn:
                item = service.run_record(conn, run["id"])["steps"].get("save")
                if item and item["state"] == "dispatching":
                    interrupted = True
                    raise OSError("external finalization interrupted before send")
        original(state)

    with monkeypatch.context() as patch:
        patch.setattr(service.storage, "save_state", fail_write_finalization)
        work(service)
    assert interrupted
    final = service.get_run(TOKEN, run["id"])
    assert final["state"] == "failed"
    write = next(step for step in final["steps"] if step["step"] == "save")
    assert (
        write["state"] == "failed"
        and write["diagnostic"]["code"] == "DISPATCH_WITHHELD"
    )
    assert not (exports / "attempts").exists()
    assert service.storage.state()["pending"] is None
