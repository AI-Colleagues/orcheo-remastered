"""Supply synthetic catalogs for isolated tests of generic local and remote tools."""
import json
import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from orcheo.catalog import Catalog
from legacy_mail_adapter import Grants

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


@pytest.fixture
def mail_grants():
    dsn = os.environ.get("ORCHEO_TEST_DSN")
    if not dsn:
        pytest.skip("requires disposable PostgreSQL")
    schema = "test_mail_" + uuid.uuid4().hex

    def create(cls=Grants):
        return cls(dsn, schema=schema)

    yield create
    with psycopg.connect(dsn) as db:
        db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
