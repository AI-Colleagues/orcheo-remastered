"""Exercise the CI retry wrapper without installing packages or using sudo."""

from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "project/checks/install_browser_deps.sh"


class BrowserSetupBound(unittest.TestCase):
    def run_stub(self, first, second):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            sudo = path / "sudo"
            sudo.write_text(
                '#!/bin/sh\n'
                'printf "%s\\n" "$*" >> "$STUB_LOG"\n'
                'if [ "$(wc -l < "$STUB_LOG")" -eq 1 ]; then exit "$FIRST"; fi\n'
                'exit "$SECOND"\n'
            )
            sudo.chmod(0o755)
            sleep = path / "sleep"
            sleep.write_text("#!/bin/sh\nexit 0\n")
            sleep.chmod(0o755)
            log = path / "calls"
            env = dict(PATH=f"{path}:/usr/bin:/bin", STUB_LOG=str(log),
                       FIRST=str(first), SECOND=str(second))
            result = subprocess.run(["/bin/bash", str(SCRIPT)], cwd=path, env=env,
                                    capture_output=True, text=True, timeout=10)
            return result, log.read_text().splitlines()

    def test_retries_timeout_then_succeeds(self):
        result, calls = self.run_stub(124, 0)
        self.assertEqual(result.returncode, 0)
        self.assertIn("timed out", result.stdout)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIn("timeout --signal=TERM --kill-after=15s 240s", call)
            self.assertIn("-I -m playwright install-deps chromium", call)

    def test_failure_is_not_skipped(self):
        result, calls = self.run_stub(1, 124)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("failed after two attempts", result.stdout)

    def test_success_does_not_retry(self):
        result, calls = self.run_stub(0, 1)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 1)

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
    unittest.main()
