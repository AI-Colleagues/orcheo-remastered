"""Check the M6 drill's fixture conversion without starting a service."""

import asyncio
from pathlib import Path

from orcheo.catalog import Catalog
from orcheo.compiler import compile_source
from orcheo.core import read_json
from orcheo.runtime import test_fixtures as run_fixtures
from project.checks.m6_candidate_upgrade import candidate_fixtures


ROOT = Path(__file__).resolve().parents[1]


def test_candidate_fixtures_match_local_contracts():
    catalog = Catalog()
    catalog.register(read_json(ROOT / "tests/data/sample.json"))
    source = (ROOT / "project/examples/release.py").read_text().replace(
        'tool("github_oauth.get_latest_release", connection=',
        'tool("sample.get_latest_release", version="1.0.0", connection=',
    )
    bindings = [{"alias": "source", "id": "source-id"}, {"alias": "docs", "id": "docs-id"}]
    for path in ("/exports/latest.md", "/exports/release.md"):
        compiled = compile_source(
            source.replace("/exports/latest.md", path), catalog=catalog
        )
        for step in compiled.plan["steps"].values():
            pin = step["pin"]
            pin["connectionId"] = next(
                b["id"] for b in bindings if b["alias"] == pin["connection"]
            )
        fixtures = candidate_fixtures(
            ROOT / "project/examples/fixtures", bindings, path
        )
        results = asyncio.run(run_fixtures(compiled.plan, compiled.manifests, fixtures))
        assert all(result["ok"] for result in results), results
        null = next(result for result in results if result["file"] == "null-body.json")
        assert null["workflowDiagnostics"][0]["code"] == "INVALID_NODE_RESULT"
        assert null["observedCalls"] == ["fetch"]
