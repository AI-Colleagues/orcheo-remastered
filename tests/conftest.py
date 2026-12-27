"""Supply synthetic catalogs for isolated tests of generic local and remote tools."""
import json
from pathlib import Path

from orcheo.catalog import Catalog

ROOT = Path(__file__).resolve().parents[1]
_original_init = Catalog.__init__


def _synthetic_catalog_init(self, manifests=None, recommended=None):
    # Workspace defaults contain bundled packages and the synthetic local
    # sample. Hosted packages must come from workspace connections, never the
    # offline example snapshot, or their names would already be taken.
    default = manifests is None
    _original_init(self, manifests, recommended)
    if default:
        sample = json.loads((ROOT / "tests/data/sample.json").read_text())
        self.register(sample)
        self.recommended.setdefault("sample", sample["version"])


Catalog.__init__ = _synthetic_catalog_init
