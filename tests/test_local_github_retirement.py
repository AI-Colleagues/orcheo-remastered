"""Retired local GitHub bindings cannot be resolved or dispatched."""
from importlib.resources import files

import pytest

from orcheo.core import Diagnostic
from orcheo.service import Service


def test_no_local_github_manifest_ships():
    names = {path.name for path in files("orcheo").joinpath("manifests").iterdir()}
    assert not any(name.startswith("github") for name in names)


def test_old_local_github_pins_cannot_dispatch_or_be_resolved():
    class Workspace:
        def connection(self, conn, id):
            return {"id": id, "package": "github", "profile": "old-profile"}

        def aliases(self, conn):
            return {"source": "old-connection"}

    workspace = Workspace()
    step = {"pin": {"connectionId": "old-connection"}}
    with pytest.raises(Diagnostic, match="PIN_CONFLICT"):
        Service.check_pin(workspace, None, step)
    with pytest.raises(Diagnostic, match="PIN_CONFLICT"):
        Service.pin_for(
            workspace, None, None,
            {"tool": "github.get_latest_release", "connection": "source"},
        )
