"""Public URL setup uses the same validation in both deployment wizards."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from orcheo.public_url import prompt_public_url, public_origin


@pytest.mark.parametrize("value", [
    "https://orcheo.example.com/path", "http://orcheo.example.com",
    "https://user@orcheo.example.com", "https://example.com:bad",
    "https://example.com?x=1", "https://exa mple.com",
])
def test_invalid_public_origins(value):
    with pytest.raises(ValueError):
        public_origin(value)


def test_prompt_retries_and_normalizes(monkeypatch):
    answers = iter(["http://example.com", "https://ORCHEO.example.com/"])
    monkeypatch.setattr("builtins.input", lambda: next(answers))
    assert prompt_public_url("http://localhost:5230") == "https://orcheo.example.com"
    assert public_origin("http://[::1]:5230/") == "http://[::1]:5230"


def test_development_saves_missing_public_url_once(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts/dev_setup.py"
    spec = importlib.util.spec_from_file_location("dev_setup_test", path)
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    monkeypatch.setattr(setup.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(setup, "workspace_status", lambda _: (True, True))
    monkeypatch.setattr("builtins.input", lambda: "http://127.0.0.1:5230")
    settings = {
        "ORCHEO_DSN": "postgresql://test@localhost/test", "ORCHEO_STATE_DIR": str(tmp_path),
        "ORCHEO_PAYLOAD_KEY": "test", "ORCHEO_TOKEN": "test",
        "ORCHEO_SMTP_HOST": "smtp.example.com", "ORCHEO_SMTP_USERNAME": "test",
        "ORCHEO_SMTP_PASSWORD": "test",
    }
    env_file = tmp_path / ".env"
    setup.prepare_environment(settings, env_file, tmp_path)
    assert settings["ORCHEO_PUBLIC_URL"] == "http://127.0.0.1:5230"
    assert "ORCHEO_PUBLIC_URL=http://127.0.0.1:5230" in env_file.read_text()
    monkeypatch.setattr("builtins.input", lambda: pytest.fail("unexpected prompt"))
    setup.prepare_environment(settings, env_file, tmp_path)
