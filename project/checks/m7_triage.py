"""Offline M7 triage harness. Notification and Linear responses are synthetic."""
from pathlib import Path

from orcheo.catalog import Catalog
from orcheo.compiler import compile_source
from orcheo.core import digest, read_json

ROOT = Path(__file__).resolve().parents[2]


def contract(summary, arguments, result, effect="write"):
    return {"summary": summary, "arguments": {
        "type": "object", "properties": arguments, "required": list(arguments),
        "additionalProperties": False,
    }, "result": result, "effect": effect, "decoder": "remote"}


def compile_triage(source=None):
    if source is None:
        source = (ROOT / "project/examples/pr_triage.py").read_text()
    # Slack is outside M7's current scope. This binding only tests the
    # graph's notification boundary and cannot send a message.
    source = source.replace("slack.post_message", "notifications.post_message")
    string = {"type": "string"}
    snapshot = read_json(ROOT / "project/examples/github-catalog.json")
    manifests = snapshot["manifests"] + [
        {"package": "linear", "version": "fixture", "kind": "remote", "tools": {
            "CreateIssue": contract("Synthetic Linear issue", {
                "title": string, "description": string, "team": {"type": "object"},
            }, {"type": "object"}),
        }},
        {"package": "notifications", "version": "fixture", "kind": "remote", "tools": {
            "post_message": contract("Synthetic notification", {
                "channel": string, "text": string,
            }, {"type": "object"}),
        }},
    ]
    catalog = Catalog(manifests, {**snapshot["recommended"], "linear": "fixture",
                                 "notifications": "fixture"})

    def pin(step, selector):
        manifest, definition = catalog.resolve(selector["tool"], selector.get("version"))
        return {"version": manifest["version"], "manifestDigest": digest(manifest),
                "connection": selector.get("connection", manifest["package"]),
                "connectionId": "fixture_" + manifest["package"],
                "policyVersion": "1", "contractFingerprint":
                definition.get("upstreamFingerprint", digest(definition))}

    return compile_source(source, catalog=catalog, resolve_pin=pin)
