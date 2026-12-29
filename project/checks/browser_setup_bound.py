"""Synthetic checks for the Linux CI dependency supervisor. No package installs."""
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SUPERVISOR = ROOT / "project/checks/browser_deps_supervisor.py"
MODULE = runpy.run_path(str(SUPERVISOR))


class BrowserSetupBound(unittest.TestCase):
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
                         "bash project/checks/install_browser_deps.sh",
                         "uv run --locked orcheo browser install", "--ci-shard=",
                         "needs: acceptance-shards", 'test "$SHARD_RESULT" = success',
                         "restore-drills:", "pytest tests/test_physical_restore.py"):
            self.assertIn(required, workflow)
        self.assertNotIn("continue-on-error", workflow)


if __name__ == "__main__":
    if sys.platform == "linux":
        MODULE["enable_subreaper"]()
    unittest.main()
