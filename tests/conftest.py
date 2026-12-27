"""Supply synthetic catalogs for isolated tests of generic local and remote tools."""
import json
from pathlib import Path

from orcheo.catalog import Catalog

ROOT = Path(__file__).resolve().parents[1]
_original_init = Catalog.__init__


def _synthetic_catalog_init(self, manifests=None, recommended=None):
    if manifests is None:
        snapshot = json.loads((ROOT / "project/examples/github-catalog.json").read_text())
        sample = json.loads((ROOT / "tests/data/sample.json").read_text())
        manifests = [*snapshot["manifests"], sample]
        recommended = {**snapshot["recommended"], "sample": "1.0.0", **(recommended or {})}
    _original_init(self, manifests, recommended)


Catalog.__init__ = _synthetic_catalog_init
