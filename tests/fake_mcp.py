"""Controlled stdio MCP peer for integration acceptance tests."""

import json
import sys
import time
from pathlib import Path

PACKAGE, EXPORTS, MODE = sys.argv[1:4]
name = sys.argv[4] if len(sys.argv) > 4 else (
    "get_latest_release" if PACKAGE == "sample" else "write_file"
)
keys = ["owner", "repo"] if PACKAGE == "sample" else ["path", "content"]
schema = {
    "type": "object",
    "properties": {key: {"type": "string"} for key in keys},
    "required": keys,
    "additionalProperties": False,
}
tool = {"name": name, "inputSchema": schema}


def send(message):
    print(json.dumps(message), flush=True)


for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    if "id" not in message:
        continue
    if method == "initialize":
        result = {
            "protocolVersion": "2025-11-25",
            "capabilities": {
                "tools": {"listChanged": True} if MODE == "notify" else {}
            },
            "serverInfo": {"name": PACKAGE, "version": "test"},
        }
    elif method == "tools/list":
        result = {"tools": [] if MODE == "drift" else [tool]}
    elif method == "tools/call":
        args = message["params"]["arguments"]
        if PACKAGE == "sample" and args["repo"] == "missing":
            result = {
                "isError": True,
                "content": [{"type": "text", "text": "PRIVATE_CREDENTIAL"}],
            }
        elif PACKAGE == "filesystem" and args["path"] == "/exports/deny.md":
            result = {
                "isError": True,
                "content": [{"type": "text", "text": "PRIVATE_CREDENTIAL"}],
            }
        elif PACKAGE == "sample":
            value = {"tag_name": "v2.1.0", "body": "Improved search."}
            if MODE == "missing" or args["repo"] == "empty":
                value.pop("body")
            result = {"content": [{"type": "text", "text": json.dumps(value)}]}
        else:
            destination = Path(EXPORTS) / Path(args["path"]).name
            destination.write_text(args["content"], encoding="utf-8")
            with (Path(EXPORTS) / "attempts").open("a") as log:
                log.write("write\n")
            if MODE == "lost" or (
                MODE == "lost-once"
                and (Path(EXPORTS) / "attempts").read_text().count("write") == 1
            ):
                sys.exit(0)
            if MODE == "slow":
                time.sleep(0.5)
            if MODE == "error":
                result = {
                    "isError": True,
                    "content": [{"type": "text", "text": "PRIVATE_CREDENTIAL"}],
                }
            else:
                result = {"content": [{"type": "text", "text": "File written"}]}
    else:
        raise RuntimeError(method)
    reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
    if method == "tools/list" and MODE == "notify":
        notification = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        sys.stdout.write(json.dumps(reply) + "\n" + json.dumps(notification) + "\n")
        sys.stdout.flush()
    else:
        send(reply)
