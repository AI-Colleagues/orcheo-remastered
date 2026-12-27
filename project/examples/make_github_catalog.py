"""Generate the synthetic offline example catalog. Never contacts a provider.

A real workspace supplies its own listing through packages snapshot. These
schemas are illustrative and cannot establish a live connection or approval.
"""
import json
from pathlib import Path

from orcheo.catalog import Catalog
from orcheo.remote import manifest


def example_tools():
    string = {"type": "string"}
    number = {"type": "number"}

    def tool(name, properties, required):
        return {
            "name": name,
            "inputSchema": {"type": "object", "properties": properties, "required": required},
            "annotations": {"readOnlyHint": True},
        }

    return {
        "get_latest_release": tool("get_latest_release", {"owner": string, "repo": string}, ["owner", "repo"]),
        "list_pull_requests": tool("list_pull_requests", {
            "owner": string, "repo": string, "state": string, "page": number,
            "perPage": number, "fields": {"type": "array", "items": string},
        }, ["owner", "repo"]),
        "pull_request_read": tool("pull_request_read", {
            "owner": string, "repo": string, "pullNumber": number, "page": number,
            "perPage": number, "method": {"type": "string", "enum": [
                "get", "get_check_runs", "get_status", "get_reviews",
            ]},
        }, ["owner", "repo", "pullNumber", "method"]),
    }


def snapshot():
    github = manifest("github_oauth", "source", example_tools(), github_triage=True)
    catalog = Catalog()
    catalog.register(github)
    catalog.recommended["github_oauth"] = github["version"]
    return {"manifests": list(catalog.manifests.values()), "recommended": catalog.recommended}


if __name__ == "__main__":
    Path(__file__).with_name("github-catalog.json").write_text(
        json.dumps(snapshot(), indent=2, ensure_ascii=False) + "\n"
    )
