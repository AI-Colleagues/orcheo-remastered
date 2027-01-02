"""PostgreSQL connection options for hosted databases."""

from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


SUPABASE_CA = Path(__file__).resolve().with_name("supabase-root-2021.crt")


def supabase_connection_url(dsn):
    """Enable verified TLS for Supabase URLs unless explicitly configured."""
    try:
        parts = urlsplit(dsn)
        host = parts.hostname or ""
        if (parts.scheme not in ("postgres", "postgresql")
                or not (host.endswith(".supabase.co") or host.endswith(".pooler.supabase.com"))):
            return dsn
        query = parse_qsl(parts.query, keep_blank_values=True)
        keys = {key.lower() for key, _ in query}
        if "sslmode" not in keys:
            query.append(("sslmode", "verify-full"))
        mode = next((value for key, value in query if key.lower() == "sslmode"), "verify-full")
        if "sslrootcert" not in keys and mode == "verify-full":
            query.append(("sslrootcert", str(SUPABASE_CA)))
        return urlunsplit(parts._replace(query=urlencode(query)))
    except ValueError:
        # Leave malformed DSNs to the PostgreSQL driver to diagnose.
        return dsn
