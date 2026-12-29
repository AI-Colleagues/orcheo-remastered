"""Reviewed MCP URL options and their connection boundaries."""

from contextlib import nullcontext
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet

from orcheo import remote
from orcheo.core import Diagnostic
from orcheo.remote import HTTPSession, canonical_connection_url, check_connection_url
from orcheo.remotes import Remotes, safe_remote
from remote_server import RemoteServer


SUPABASE = "https://mcp.supabase.com/mcp"
CLOUDFLARE = "https://mcp.cloudflare.com/mcp"
REF = "abcdefghijklmnopqrst"
SCOPED = f"{SUPABASE}?features=database&project_ref={REF}&read_only=true"


@pytest.mark.parametrize("url", [
    CLOUDFLARE + "?codemode=false",
    SUPABASE + "?read_only=true",
    SUPABASE + "?features=database",
    SUPABASE + "?project_ref=" + REF,
    SCOPED,
    "https://example.com/mcp",
])
def test_reviewed_options_and_query_free_urls_are_accepted(url):
    assert check_connection_url(url).hostname == urlsplit(url).hostname


@pytest.mark.parametrize("url", [
    CLOUDFLARE + "?codemode=true",
    CLOUDFLARE + "?codemode=false&codemode=false",
    CLOUDFLARE + "?read_only=true",
    SUPABASE + "?read_only=false",
    SUPABASE + "?features=database,docs",
    SUPABASE + "?project_ref=short",
    SUPABASE + "?project_ref=" + "A" * 20,
    SUPABASE + "?read_only=true&read_only=true",
    SUPABASE + "?read_only=true&access_token=SYNTHETIC_SECRET",
    SUPABASE + "?skip_elicitations=execute_sql",
    SUPABASE + "?read_only=%74rue",
    SUPABASE + "?read%5fonly=true",
    SUPABASE + "?read_only=true&",
    SUPABASE + "?read_only=true;features=database",
    SUPABASE + "?",
    SUPABASE + "?read_only=true#",
    "https://mcp.supabase.com.evil.example/mcp?read_only=true",
    "https://mcp.supabase.com:444/mcp?read_only=true",
    "https://mcp.supabase.com/other?read_only=true",
    "https://user@mcp.supabase.com/mcp?read_only=true",
    "https://example.com/mcp?read_only=true",
    "http://localhost/mcp?read_only=true",
])
def test_unreviewed_options_are_refused_without_disclosing_values(url):
    with pytest.raises(Diagnostic, match="INVALID_REMOTE_URL") as error:
        check_connection_url(url)
    assert "SYNTHETIC_SECRET" not in str(error.value)


def test_canonical_identity_and_safe_views():
    reordered = f"https://MCP.SUPABASE.COM:443/mcp?read_only=true&project_ref={REF}&features=database"
    assert canonical_connection_url(reordered) == SCOPED
    assert canonical_connection_url(SUPABASE + "?read_only=true") != SCOPED
    record = {"id": "conn_example", "kind": "remote", "package": "db", "url": reordered,
              "auth": "oauth", "policyVersion": "v1", "enabled": True, "disabledTools": []}
    assert safe_remote(record)["url"] == SCOPED
    record["url"] = SUPABASE + "?access_token=SYNTHETIC_SECRET"
    assert safe_remote(record)["url"] == SUPABASE
    assert record["url"].endswith("SYNTHETIC_SECRET")


def test_declarations_compare_canonical_options_and_reject_policy_retargeting():
    owner = SimpleNamespace(check_names=lambda *args: None)
    item = {"id": "conn_example", "kind": "remote", "package": "db", "alias": "db",
            "url": f"{SUPABASE}?read_only=true&project_ref={REF}&features=database",
            "auth": "oauth", "enabled": True}
    record = Remotes.declared(owner, None, item, {}, {})
    assert record["url"] == SCOPED
    assert Remotes.declared(owner, None, item, {item["id"]: record}, {"db": item["id"]}) is None
    changed = {**item, "url": SCOPED.replace(REF, "01234567890123456789")}
    with pytest.raises(Diagnostic, match="REMOTE_CONNECTION_IN_CONSOLE"):
        Remotes.declared(owner, None, changed, {item["id"]: record}, {"db": item["id"]})


def test_scoped_connection_policy_changes_require_impact_and_new_version(monkeypatch):
    record = {"id": "conn_example", "url": SCOPED, "package": "db", "enabled": True,
              "policyVersion": "original", "disabledTools": []}
    writes = []
    conn = SimpleNamespace(execute=lambda sql, args: writes.append((sql, args)))
    storage = SimpleNamespace(transaction=lambda **kw: nullcontext((conn, None, None)),
                              audit=lambda *a, **kw: None)
    service = SimpleNamespace(storage=storage, workspace="synthetic", authorize=lambda *a: "admin")
    remotes = Remotes(service)
    monkeypatch.setattr(remotes, "remote", lambda *a: record)
    monkeypatch.setattr(remotes, "alias", lambda *a: "db")
    monkeypatch.setattr(remotes, "pinned", lambda *a: [{"recipe": "flow", "revision": "r1", "head": True}])
    monkeypatch.setattr(remotes, "view", lambda conn, value: value)
    change = {"disabledTools": ["db.get_issue"]}
    preview = remotes.update("admin", "conn_example", {**change, "dryRun": True})
    assert preview["changes"][0]["policyChanged"] and preview["blocked"]
    with pytest.raises(Diagnostic, match="IMPACT_ACCEPTANCE_REQUIRED"):
        remotes.update("admin", "conn_example", change)
    assert not writes
    result = remotes.update("admin", "conn_example", {**change, "acceptImpact": preview["impactDigest"]})
    assert result["connection"]["policyVersion"] != "original"
    assert result["connection"]["url"] == SCOPED
    assert record["policyVersion"] == "original"


def test_scoped_redirect_cannot_drop_or_change_restrictions():
    session = HTTPSession.__new__(HTTPSession)
    session.parts = urlsplit(SCOPED)
    session.origin = remote.origin(SCOPED)
    def exchange(location):
        response = SimpleNamespace(status=307, getheader=lambda name: location)
        return SimpleNamespace(response=response)
    assert session.redirect(exchange(SCOPED)) == remote.target(session.parts)
    for location in (SUPABASE, SUPABASE + "?read_only=false", "/other?read_only=true",
                     "https://other.example/mcp?read_only=true"):
        with pytest.raises(Diagnostic, match="MCP_REDIRECT_REFUSED"):
            session.redirect(exchange(location))


@pytest.mark.parametrize("location", [
    "/mcp?read_only=false&access_token=SYNTHETIC",
    SUPABASE + "?read_only=false&access_token=SYNTHETIC",
    "/mcp?", SUPABASE + "#fragment", "https://user@mcp.supabase.com/mcp",
])
def test_query_free_redirect_cannot_introduce_options(location):
    session = HTTPSession.__new__(HTTPSession)
    session.parts = urlsplit(SUPABASE)
    session.origin = remote.origin(SUPABASE)
    response = SimpleNamespace(status=307, getheader=lambda name: location)
    with pytest.raises(Diagnostic, match="MCP_REDIRECT_REFUSED"):
        session.redirect(SimpleNamespace(response=response))


def test_query_free_redirect_may_change_path_without_options():
    session = HTTPSession.__new__(HTTPSession)
    session.parts = urlsplit(SUPABASE)
    session.origin = remote.origin(SUPABASE)
    response = SimpleNamespace(status=308, getheader=lambda name: "/other")
    assert session.redirect(SimpleNamespace(response=response)) == "/other"


def test_scoped_query_is_sent_on_handshake_listing_and_calls(monkeypatch):
    # Route only the reviewed provider endpoint to a disposable local server.
    with RemoteServer() as server:
        local = urlsplit(server.url)
        original = remote.open_connection
        def connect(parts, deadline):
            assert parts.hostname == "mcp.supabase.com"
            return original(local, deadline)
        monkeypatch.setattr(remote, "open_connection", connect)
        session = HTTPSession(canonical_connection_url(SCOPED))
        try:
            tools = session.list_tools()
            session.prepare({"db.get_issue": remote.fingerprint(tools["get_issue"])},
                            {"db.get_issue": {"key": "ENG-7"}})
            session.validate_call("db.get_issue", {"key": "ENG-7"})
            handle = session.send_call("db.get_issue", {"key": "ENG-7"})
            session.call_result(handle, "db.get_issue")
        finally:
            session.close()
        assert server.mcp_requests("tools/call")
        assert all(r["path"] == remote.target(urlsplit(SCOPED)) for r in server.mcp_requests())


def test_oauth_requests_and_stores_the_full_scoped_resource(monkeypatch):
    with RemoteServer(auth="oauth") as server:
        local = urlsplit(server.url)
        server.url = SCOPED
        server.base = "https://auth.example"
        original = remote.open_connection

        def connect(parts, deadline):
            assert parts.hostname in ("mcp.supabase.com", "auth.example")
            return original(local, deadline)

        monkeypatch.setattr(remote, "open_connection", connect)
        writes = []
        conn = SimpleNamespace(execute=lambda sql, args: writes.append((sql, args)))
        storage = SimpleNamespace(transaction=lambda: nullcontext((conn, None, None)),
                                  lock=lambda: nullcontext())
        service = SimpleNamespace(storage=storage, workspace="synthetic", authorize=lambda *a: None)
        remotes = Remotes(service, Fernet.generate_key(), "http://127.0.0.1:9")
        monkeypatch.setattr(remotes, "person", lambda *a: None)
        monkeypatch.setattr(remotes, "remote", lambda *a: {"url": SCOPED, "auth": "oauth"})
        monkeypatch.setattr(remotes, "binding", lambda *a: "synthetic-session")
        monkeypatch.setattr(remotes, "existing", lambda *a: None)
        monkeypatch.setattr(remotes, "db", lambda: nullcontext(conn))
        started = remotes.begin_sign_in("synthetic", "conn_example")
        query = parse_qs(urlsplit(started["authorizationUrl"]).query)
        assert query["resource"] == [SCOPED]
        pending = remotes.unseal(writes[-1][1][4])
        assert pending["resource"] == SCOPED
        assert all(r["path"] == remote.target(urlsplit(SCOPED)) for r in server.mcp_requests())
