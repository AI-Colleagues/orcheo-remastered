"""Run the operator guide's synthetic workflow and fixture without a provider."""

import asyncio
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from orcheo import inference_mcp
from orcheo.catalog import Catalog
from orcheo.compiler import compile_source
from orcheo import runtime


ROOT = Path(__file__).parents[1]


def test_documented_inference_binding():
    guide = (ROOT / "deploy/inference.md").read_text()
    section = guide.split("## Bind a private workflow", 1)[1]
    source = section.split("```python\n", 1)[1].split("```", 1)[0]
    fixture = json.loads(section.split("```json\n", 1)[1].split("```", 1)[0])
    snapshot = json.loads((ROOT / "project/examples/github-catalog.json").read_text())
    catalog = Catalog([*snapshot["manifests"], inference_mcp.manifest()],
                      snapshot["recommended"])
    compiled = compile_source(source, catalog=catalog)

    schema = fixture["steps"]["impact"]["expectArgs"]["schema"]
    inference_mcp.strict_schema(schema)
    Draft202012Validator(schema).validate(fixture["steps"]["impact"]["returns"]["data"])
    assert set(compiled.plan["inputs"]["properties"]) == {"owner", "repo"}
    result = asyncio.run(runtime.test_fixture(compiled.plan, compiled.manifests, fixture))
    assert result["ok"], result
    assert result["workflowOutcome"] == "succeeded", result
    assert result["observedCalls"] == ["fetch", "labels", "impact"]
