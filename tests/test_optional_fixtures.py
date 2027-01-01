import pytest

from orcheo.api import _publish
from orcheo.core import Diagnostic
from orcheo.service import Service


def test_http_publication_defaults_to_no_fixtures():
    class Call(dict):
        body = {"source": "source", "base": "new", "lock": {}, "planDigest": "digest"}
        token = "token"

        class service:
            @staticmethod
            def publish(token, recipe, source, base, lock, accepted, fixtures, digest):
                return fixtures

    assert _publish(Call(recipe="notes")) == {}


def test_execution_requires_fixture_evidence_only_when_fixtures_were_supplied(monkeypatch):
    service = Service.__new__(Service)
    monkeypatch.setattr(service, "require_current_revision", lambda conn, record: None)
    monkeypatch.setattr(service, "build_map", lambda conn, record: {})
    monkeypatch.setattr(service, "evidence_key", lambda record, builds: "key")
    monkeypatch.setattr(service, "evidence", lambda conn, kind, key: False)
    record = {"fixtures": {}, "lock": {"plan": {"steps": {}}}}
    assert service.executable(None, record) == {}
    record["fixtures"] = {"success.json": {}}
    with pytest.raises(Diagnostic, match="FIXTURE_EVIDENCE_REQUIRED"):
        service.executable(None, record)
