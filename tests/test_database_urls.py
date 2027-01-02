"""Connection URL handling for hosted PostgreSQL and the development wizard."""

import importlib.util
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from psycopg.conninfo import conninfo_to_dict

from orcheo.database import SUPABASE_CA, supabase_connection_url


POOLER = "postgresql://postgres.project:p%40ss%3Aword@aws-0-eu-west-1.pooler.supabase.com:5432/postgres"


def test_supabase_pooler_url_uses_verified_tls():
    options = conninfo_to_dict(supabase_connection_url(POOLER))
    assert options["user"] == "postgres.project"
    assert options["password"] == "p@ss:word"
    assert options["port"] == "5432"
    assert options["sslmode"] == "verify-full"
    assert options["sslrootcert"] == str(SUPABASE_CA)
    assert SUPABASE_CA.read_text().startswith("-----BEGIN CERTIFICATE-----")


def test_explicit_tls_and_local_urls_are_preserved():
    url = POOLER + "?sslmode=verify-full&sslrootcert=%2Fetc%2Fca.crt"
    query = parse_qs(urlsplit(supabase_connection_url(url)).query)
    assert query == {"sslmode": ["verify-full"], "sslrootcert": ["/etc/ca.crt"]}
    local = "postgresql://orcheo@localhost/orcheo"
    assert supabase_connection_url(local) == local


def test_development_wizard_separates_password():
    path = Path(__file__).resolve().parents[1] / "scripts/dev_setup.py"
    spec = importlib.util.spec_from_file_location("dev_setup_url", path)
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    url, password = setup.database_credentials(POOLER)
    assert password == "p@ss:word"
    assert conninfo_to_dict(url)["user"] == "postgres.project"
    assert "password" not in conninfo_to_dict(url)
