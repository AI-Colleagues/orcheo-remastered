"""Synthetic, offline checks for protected webhook previews."""

import json
from contextlib import contextmanager

import pytest
from cryptography.fernet import Fernet

from orcheo import api, triggers
from orcheo.core import Diagnostic, PermissionDenied


class Storage:
    @contextmanager
    def transaction(self, **kwargs):
        yield None, None, True


class Service:
    workspace = "ws_synthetic"
    storage = Storage()

    def __init__(self):
        self.cipher = Fernet(Fernet.generate_key())
        self.triggers = triggers.Triggers(self)

    def encrypt(self, value):
        return self.cipher.encrypt(json.dumps(value).encode()).decode()

    def decrypt(self, value):
        return json.loads(self.cipher.decrypt(value.encode()))

    def caller(self, conn, token):
        return {"actor": token, "permissions": ["read"] if token == "reader" else ["read", "execute"]}

    def revision(self, conn, recipe, revision):
        return {"lock": {"plan": {"inputs": {
            "type": "object", "properties": {"fixed": {"type": "object"}, "name": {"type": "string"}},
            "required": ["fixed", "name"],
        }}}}


@pytest.fixture
def protected(monkeypatch):
    service = Service()
    record = {
        "id": "trg_" + "1" * 32, "recipe": "synthetic", "revision": "rev",
        "kind": "webhook", "sealedInputs": service.encrypt({"fixed": {"PRIVATE_KEY": "PRIVATE_VALUE"}}),
        "webhook": {"inputs": {"name": "/name"}, "conditions": {"/ready": True},
                    "deliveryHeader": None, "secret": "sealed-secret"},
    }
    monkeypatch.setattr(triggers, "load", lambda *args, **kwargs: record)
    return service, record


@pytest.mark.parametrize("token", ["reader", "operator"])
def test_protected_map_withholds_resolved_inputs(protected, token):
    service, record = protected
    result = api.dispatch(service, "POST", f"/triggers/{record['id']}/map",
                          {"delivery": {"name": "Synthetic", "ready": True}}, token)
    assert result["inputs"] is None
    assert result["outcome"] == "started"
    assert result["conditions"][0]["matched"] is True
    assert "PRIVATE_" not in json.dumps(result)
    assert "PRIVATE_" not in json.dumps(triggers.view(record))


def test_protected_validation_diagnostics_hide_input_paths(protected, monkeypatch):
    service, record = protected

    def invalid(*args):
        raise Diagnostic("INVALID_INPUT", path="/inputs/fixed/PRIVATE_KEY")

    monkeypatch.setattr(triggers, "effective_inputs", invalid)
    result = service.triggers.map("reader", record["id"], {"delivery": {"name": "Synthetic"}})
    assert result["inputs"] is None
    assert result["diagnostics"] == [{"code": "INVALID_INPUT"}]
    assert "PRIVATE_" not in json.dumps(result)


def test_unprotected_map_preserves_fixed_inputs(protected):
    service, record = protected
    del record["sealedInputs"]
    record["inputs"] = {"fixed": {"public": "example"}}
    result = service.triggers.map("reader", record["id"], {"delivery": {"name": "Synthetic"}})
    assert result["inputs"] == {"fixed": {"public": "example"}, "name": "Synthetic"}
    assert "inputsProtected" not in result


def test_map_requires_read_access(protected):
    service, record = protected
    service.caller = lambda *args: {"actor": "other", "permissions": ["execute"]}
    with pytest.raises(PermissionDenied):
        service.triggers.map("other", record["id"], {"delivery": {}})


def test_protected_firing_hides_validation_paths(protected, monkeypatch):
    service, record = protected
    record["owner"] = "operator"
    monkeypatch.setattr(service, "grant_valid", lambda *args: True, raising=False)
    monkeypatch.setattr(service, "executable", lambda *args: None, raising=False)
    monkeypatch.setattr(service.triggers, "record", lambda *args, **kwargs: kwargs)

    def invalid(*args):
        raise Diagnostic("INVALID_INPUT", path="/inputs/fixed/PRIVATE_KEY")

    monkeypatch.setattr(triggers, "effective_inputs", invalid)
    result = service.triggers.start(None, None, record, "delivery:sample", {}, {})
    assert result == {}


def test_repoint_requires_fresh_protected_inputs(protected, monkeypatch):
    service, record = protected
    monkeypatch.setattr(service.triggers, "unlocked", lambda *args: None)
    monkeypatch.setattr(service, "authorize", lambda *args: "operator", raising=False)
    with pytest.raises(Diagnostic) as refused:
        service.triggers.update("operator", record["id"], {"revision": "other"})
    assert refused.value.data == {"code": "INVALID_INPUT", "path": "/inputs"}
