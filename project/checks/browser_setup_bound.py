"""Synthetic checks for the Linux CI dependency supervisor. No package installs."""
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SUPERVISOR = ROOT / "project/checks/browser_deps_supervisor.py"
MODULE = runpy.run_path(str(SUPERVISOR))


class BrowserSetupBound(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux child subreaper")
    def test_runner_entry_cancellation_stops_detached_descendants(self):
        # Run the workflow command through the same kind of outer shell as
        # Actions. Fake sudo forwards TERM to the real supervisor.
        workflow = (ROOT / ".github/workflows/acceptance.yml").read_text()
        command = "exec bash project/checks/install_browser_deps.sh"
        self.assertIn(f"run: {command}\n", workflow)
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                sudo = root / "sudo"
                sudo.write_text("#!/bin/sh\n"
                                "if [ \"$2\" = true ]; then exit 0; fi\n"
                                "if [ \"$2\" = kill ]; then shift 2; kill \"$@\"; exit $?; fi\n"
                                "\"$FAKE_PYTHON\" -I -c \"$FAKE_HARNESS\" &\n"
                                "child=$!\n"
                                "trap 'kill -TERM \"$child\" 2>/dev/null || :; "
                                "wait \"$child\"; exit $?' TERM\n"
                                "wait \"$child\"\n")
                sudo.chmod(0o755)
                pidfile = root / "child"
                launcher_file = root / "launcher"
                supervisor_file = root / "supervisor"
                child = ("import os,signal,time; os.setsid(); "
                         "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                         f"open({str(pidfile)!r},'w').write(str(os.getpid())); time.sleep(60)")
                launcher = ("import os,subprocess,sys,time; "
                            f"open({str(launcher_file)!r},'w').write(str(os.getpid())); "
                            f"subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(60)")
                harness = ("import os,runpy,sys; from pathlib import Path; "
                           "m=runpy.run_path(os.environ['FAKE_SUPERVISOR']); "
                           "m['install_signal_handlers'](); m['enable_subreaper'](); "
                           "Path(os.environ['FAKE_SUPERVISOR_PID']).write_text(str(os.getpid())); "
                           "status,_,clean=m['attempt']([sys.executable,'-c',"
                           "os.environ['FAKE_LAUNCHER']]); sys.exit(status if clean else 1)")
                runner = subprocess.Popen(
                    ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
                    cwd=ROOT, env={**os.environ, "PATH": directory + os.pathsep + os.defpath,
                                   "FAKE_PYTHON": sys.executable, "FAKE_HARNESS": harness,
                                   "FAKE_SUPERVISOR": str(SUPERVISOR),
                                   "FAKE_SUPERVISOR_PID": str(supervisor_file),
                                   "FAKE_LAUNCHER": launcher},
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                stopped = False
                try:
                    deadline = time.monotonic() + 5
                    while (not pidfile.exists() or not pidfile.read_text()) and runner.poll() is None:
                        if time.monotonic() >= deadline:
                            self.fail("synthetic runner did not start")
                        time.sleep(0.02)
                    self.assertTrue(pidfile.exists())
                    pid = int(pidfile.read_text())
                    started = time.monotonic()
                    runner.send_signal(sig)
                    out, err = runner.communicate(timeout=7)
                    self.assertLess(time.monotonic() - started, 7)
                    self.assertEqual(runner.returncode, 128 + sig, (out, err))
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                    stopped = True
                finally:
                    if runner.poll() is None:
                        runner.terminate()
                        try:
                            runner.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            runner.kill()
                            runner.communicate()
                    if not stopped:
                        for path in (supervisor_file, launcher_file, pidfile):
                            if path.exists() and path.read_text():
                                try:
                                    os.kill(int(path.read_text()), signal.SIGKILL)
                                except ProcessLookupError:
                                    pass

    @unittest.skipUnless(sys.platform == "linux", "Linux child subreaper")
    def test_cancellation_shortens_timeout_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pidfile, termfile = root / "child", root / "term"
            child = ("import os,signal,time; "
                     f"signal.signal(signal.SIGTERM,lambda *_: open({str(termfile)!r},'w').close()); "
                     f"open({str(pidfile)!r},'w').write(str(os.getpid())); time.sleep(60)")
            harness = ("import runpy,sys; m=runpy.run_path(sys.argv[1]); "
                       "m['install_signal_handlers'](); m['enable_subreaper'](); "
                       "status,_,clean=m['attempt']([sys.executable,'-c',sys.argv[2]],"
                       "timeout=1,grace=15); sys.exit(status if clean else 1)")
            supervisor = subprocess.Popen(
                [sys.executable, "-I", "-c", harness, str(SUPERVISOR), child],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            stopped = False
            try:
                deadline = time.monotonic() + 5
                while not termfile.exists() and supervisor.poll() is None:
                    if time.monotonic() >= deadline:
                        self.fail("synthetic timeout cleanup did not start")
                    time.sleep(0.02)
                self.assertTrue(termfile.exists())
                pid = int(pidfile.read_text())
                started = time.monotonic()
                supervisor.send_signal(signal.SIGTERM)
                out, err = supervisor.communicate(timeout=7)
                self.assertLess(time.monotonic() - started, 7)
                self.assertEqual(supervisor.returncode, 143, (out, err))
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                stopped = True
            finally:
                if supervisor.poll() is None:
                    supervisor.terminate()
                    try:
                        supervisor.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        supervisor.kill()
                        supervisor.communicate()
                if not stopped and pidfile.exists() and pidfile.read_text():
                    try:
                        os.kill(int(pidfile.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_wrapper_forwards_cancellation_and_waits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sudo = root / "sudo"
            sudo.write_text("#!/bin/sh\n"
                            "case \"$2\" in\n"
                            "  true) exit 0 ;;\n"
                            "  kill) shift 2; kill \"$@\" ;;\n"
                            "  *) exec \"$FAKE_SUPERVISOR\" ;;\n"
                            "esac\n")
            sudo.chmod(0o755)
            fake = root / "supervisor"
            fake.write_text(f"#!{sys.executable}\n"
                            "import os, signal, time\n"
                            "from pathlib import Path\n"
                            "def stop(*args):\n"
                            "    time.sleep(0.2)\n"
                            "    Path(os.environ['FAKE_DONE']).touch()\n"
                            "    raise SystemExit(143)\n"
                            "signal.signal(signal.SIGTERM, stop)\n"
                            "Path(os.environ['FAKE_READY']).touch()\n"
                            "while True: time.sleep(1)\n")
            fake.chmod(0o755)
            ready, done = root / "ready", root / "done"
            wrapper = subprocess.Popen(
                ["bash", str(ROOT / "project/checks/install_browser_deps.sh")],
                cwd=ROOT, env={**os.environ, "PATH": directory + os.pathsep + os.defpath,
                               "FAKE_SUPERVISOR": str(fake), "FAKE_READY": str(ready),
                               "FAKE_DONE": str(done)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and wrapper.poll() is None:
                    if time.monotonic() >= deadline:
                        self.fail("synthetic supervisor did not start")
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                wrapper.terminate()
                out, err = wrapper.communicate(timeout=5)
                self.assertEqual(wrapper.returncode, 143, (out, err))
                self.assertTrue(done.exists())
            finally:
                if wrapper.poll() is None:
                    wrapper.kill()
                    wrapper.communicate()

    def test_wrapper_reports_startup_failure_without_raw_output(self):
        with tempfile.TemporaryDirectory() as directory:
            sudo = Path(directory) / "sudo"
            sudo.write_text("#!/bin/sh\n"
                            "if [ \"$2\" = true ]; then exit 0; fi\n"
                            "echo secret-token >&2\nexit 42\n")
            sudo.chmod(0o755)
            result = subprocess.run(
                ["bash", str(ROOT / "project/checks/install_browser_deps.sh")],
                cwd=ROOT, env={**os.environ, "PATH": directory + os.pathsep + os.defpath},
                capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 42)
            self.assertIn("Check the locked Python environment", result.stdout)
            self.assertNotIn("secret-token", result.stdout + result.stderr)

    @unittest.skipUnless(sys.platform == "linux", "Linux child subreaper")
    def test_signals_stop_detached_descendants(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig), tempfile.TemporaryDirectory() as directory:
                pidfile = Path(directory) / "pid"
                child = ("import os,signal,time; os.setsid(); "
                         "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                         f"open({str(pidfile)!r},'w').write(str(os.getpid())); time.sleep(60)")
                launcher = ("import subprocess,sys,time; "
                            f"subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(60)")
                harness = ("import runpy,sys; m=runpy.run_path(sys.argv[1]); "
                           "m['install_signal_handlers'](); m['enable_subreaper'](); "
                           "status,_,clean=m['attempt']([sys.executable,'-c',sys.argv[2]],"
                           "timeout=30,grace=0.4); sys.exit(status if clean else 1)")
                supervisor = subprocess.Popen(
                    [sys.executable, "-I", "-c", harness, str(SUPERVISOR), launcher],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                child_stopped = False
                try:
                    deadline = time.monotonic() + 5
                    while (not pidfile.exists() or not pidfile.read_text()) and supervisor.poll() is None:
                        if time.monotonic() >= deadline:
                            self.fail("synthetic child did not start")
                        time.sleep(0.02)
                    self.assertTrue(pidfile.exists())
                    pid = int(pidfile.read_text())
                    supervisor.send_signal(sig)
                    out, err = supervisor.communicate(timeout=5)
                    self.assertEqual(supervisor.returncode, 128 + sig, (out, err))
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                    child_stopped = True
                finally:
                    if supervisor.poll() is None:
                        supervisor.terminate()
                        try:
                            supervisor.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            supervisor.kill()
                            supervisor.communicate()
                    if not child_stopped and pidfile.exists() and pidfile.read_text():
                        try:
                            os.kill(int(pidfile.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_categories_do_not_expose_output(self):
        script = "import sys; print('Failed to fetch secret-token'); sys.exit(1)"
        if sys.platform != "linux":
            import io
            categories = set()
            MODULE["drain"](io.BufferedReader(io.BytesIO(b"Failed to fetch secret-token")), categories)
            self.assertEqual(categories, {"repository or network"})
            return
        status, categories, clean = MODULE["attempt"]([sys.executable, "-c", script], timeout=3)
        self.assertEqual((status, categories, clean), (1, {"repository or network"}, True))

    @unittest.skipUnless(sys.platform == "linux", "Linux child subreaper")
    def test_term_ignoring_detached_descendant_is_killed(self):
        # The launcher exits on TERM. Its detached child ignores TERM.
        with tempfile.TemporaryDirectory() as directory:
            pidfile = str(Path(directory) / "pid")
            child = ("import os,signal,time; os.setsid(); "
                     "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                     f"open({pidfile!r},'w').write(str(os.getpid())); time.sleep(60)")
            launcher = ("import subprocess,sys,time; "
                        f"subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(60)")
            MODULE["enable_subreaper"]()
            status, categories, clean = MODULE["attempt"](
                [sys.executable, "-c", launcher], timeout=0.8, grace=0.5)
            self.assertEqual(status, 124)
            self.assertIn("timeout", categories)
            self.assertTrue(clean)
            pid = int(Path(pidfile).read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    @unittest.skipUnless(sys.platform == "linux", "POSIX advisory locks")
    def test_held_lock_prevents_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "lock")
            Path(path).touch()
            holder = subprocess.Popen([sys.executable, "-c",
                "import fcntl,sys,time; f=open(sys.argv[1],'r+'); "
                "fcntl.lockf(f,fcntl.LOCK_EX); print('ready',flush=True); time.sleep(60)", path],
                stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "ready")
                self.assertFalse(MODULE["wait_for_locks"]([path], timeout=0.1))
            finally:
                holder.kill()
                holder.wait()
                holder.stdout.close()
            self.assertTrue(MODULE["wait_for_locks"]([path], timeout=0.1))

    def test_workflow_keeps_required_checks(self):
        workflow = (ROOT / ".github/workflows/acceptance.yml").read_text()
        for required in ("shard: [0, 1, 2, 3]", "timeout-minutes: 10",
                         "exec bash project/checks/install_browser_deps.sh",
                         "uv run --locked orcheo browser install", "--ci-shard=",
                         "needs: [acceptance-shards, event-store-tests]",
                         'test "$SHARD_RESULT" = success',
                         'test "$EVENT_STORE_RESULT" = success',
                         "event-store-tests:", 'ORCHEO_EVENT_STORE_TEST_PG: "1"',
                         "pytest -q tests/test_event_store.py",
                         "restore-drills:", "pytest tests/test_physical_restore.py"):
            self.assertIn(required, workflow)
        self.assertNotIn("continue-on-error", workflow)


if __name__ == "__main__":
    if sys.platform == "linux":
        MODULE["enable_subreaper"]()
    unittest.main()
