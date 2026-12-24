"""What an operator meets on a host: the environment file, the CLI's defaults
and the commands that administer a workspace."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENVIRONMENT = ROOT / "deploy/workspace.env.example"


def test_the_environment_example_loads_in_a_shell():
    """The guide's commands source the file with `sh`, and systemd reads the
    same file, dropping the quotes around a quoted value."""
    shell = shutil.which("dash") or shutil.which("sh")
    if not shell:
        pytest.skip("requires a POSIX shell")
    expected = {}
    for line in ENVIRONMENT.read_text().splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            expected[name] = value
    dump = "import json, os; print(json.dumps(dict(os.environ)))"
    result = subprocess.run(
        [shell, "-c", 'set -a; . "$1"; exec "$2" -I -c "$3"', "sh",
         str(ENVIRONMENT), sys.executable, dump],
        capture_output=True,
        env={},
        check=False,
    )
    assert result.returncode == 0, result.stderr
    loaded = json.loads(result.stdout)
    assert {name: loaded.get(name) for name in expected} == expected
