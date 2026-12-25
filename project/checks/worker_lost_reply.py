"""Test-only probe suppressing a real writer's reply before outcome commit."""

import argparse
import threading
from pathlib import Path

from orcheo.cli import local_service
from orcheo.mcp import StdioSession
from orcheo.worker import Worker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--marker", type=Path, required=True)
    args = parser.parse_args()
    original = StdioSession.call_result

    def suppress(session, request_id, qualified, contract):
        if qualified == "filesystem.write_file":
            args.marker.write_text("write request sent; reply intentionally unread\n")
            threading.Event().wait(120)
            raise RuntimeError("reply-loss test worker was not terminated")
        return original(session, request_id, qualified, contract)

    StdioSession.call_result = suppress
    Worker(local_service()).serve(once=True)


if __name__ == "__main__":
    main()
