"""Load the hosted example snapshot explicitly for offline authoring tests."""

import json
from pathlib import Path

from orcheo.catalog import Catalog

EXAMPLE_CATALOG = Path(__file__).resolve().parents[1] / "project/examples/github-catalog.json"


def example_catalog():
    snapshot = json.loads(EXAMPLE_CATALOG.read_text())
    return Catalog(snapshot["manifests"], snapshot["recommended"])
