"""Filesystem policy for the independent workspace history volume."""

import re
import sys
from pathlib import Path


def persistent_state_filesystem(path, mountinfo=None):
    """Require a known persistent Linux filesystem for the history head."""
    if sys.platform != "linux" and mountinfo is None:
        return False
    try:
        lines = (Path("/proc/self/mountinfo").read_text().splitlines()
                 if mountinfo is None else mountinfo.splitlines())
        resolved = Path(path).resolve(strict=True)
        matches = []
        for line in lines:
            left, right = line.split(" - ", 1)
            mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left.split()[4])
            point = Path(mount)
            if resolved == point or point in resolved.parents:
                matches.append((len(point.parts), right.split()[0]))
        if not matches:
            return False
        # A later entry can cover an earlier mount at the same path.
        fs = max(enumerate(matches), key=lambda x: (x[1][0], x[0]))[1][1]
        return fs in {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs"}
    except (OSError, ValueError, IndexError):
        return False
