"""Synthetic webhook admission tests; the database must be disposable."""

import http.client
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.fernet import Fernet

from orcheo.api import create_server
from orcheo.compiler import approval, compile_source
from orcheo.core import Diagnostic
from orcheo.service import Service
from orcheo.storage import Storage
from orcheo.triggers import HookRefused, check_webhook
from console_page import needs_node
from test_service import RECIPE, SOURCE, TOKEN, compatibility, environment, publish
from test_triggers import triggers_page

database = pytest.mark.skipif(
    not os.environ.get("ORCHEO_TEST_DSN"), reason="requires disposable PostgreSQL"
)

RATE = {"requests": 3, "windowSeconds": 60}
WEBHOOK = {"scheme": "bearer", "inputs": {"repo": "/repo"}}


def test_rate_limit_validation_and_declarations():
    assert "rateLimit" not in check_webhook(WEBHOOK)
    assert check_webhook({**WEBHOOK, "rateLimit": RATE})["rateLimit"] == RATE
    for bad in ({}, {"requests": True, "windowSeconds": 60},
                {"requests": 0, "windowSeconds": 60},
                {"requests": 1, "windowSeconds": 86401},
                {"requests": 1, "windowSeconds": 60, "extra": 1}):
        with pytest.raises(Diagnostic, match="INVALID_WEBHOOK"):
            check_webhook({**WEBHOOK, "rateLimit": bad})
    source = "from orcheo import webhook\n" + SOURCE + """
webhook("forms", inputs={"owner": "acme"}, from_payload={"repo": "/repo"},
        rate_limit={"requests": 20, "window_seconds": 60})
"""
    plan = compile_source(source).plan
    assert plan["triggers"]["forms"]["rate_limit"] == {"requests": 20, "window_seconds": 60}
    with pytest.raises(Diagnostic, match="INVALID_WEBHOOK"):
        compile_source(source.replace('"window_seconds": 60', '"window_seconds": 0'))


@pytest.fixture
def pair(tmp_path):
    key = Fernet.generate_key()
    service, _, _ = environment(tmp_path, key=key)
    published = publish(service)
    compatibility(service)
    reviewed = approval(service.workspace, RECIPE, published["revision"], published["planDigest"])
    storage = Storage(service.storage.dsn, service.workspace, service.storage.directory)
    other = Service(storage, key, service.profiles, runtime=service.runtime)
    return service, other, published, reviewed


def make_trigger(service, published, reviewed, rate=RATE):
    config = dict(WEBHOOK)
    if rate is not None:
        config["rateLimit"] = rate
    return service.triggers.create(TOKEN, {
        "recipe": RECIPE, "revision": published["revision"], "approval": reviewed,
        "inputs": {"owner": "acme"}, "webhook": config,
    })


def send(service, trigger, number, secret=None, payload=None):
    body = json.dumps(payload or {"repo": "widget", "private": "synthetic-private-payload",
                                 "delivery": number}).encode()
    return service.triggers.deliver(
        trigger["id"], {"Authorization": "Bearer " + (secret or trigger["secret"])}, body
    )


@database
def test_concurrent_instances_share_admission_and_retries(pair):
    first, second, published, reviewed = pair
    trigger = make_trigger(first, published, reviewed)
    # Distinct bodies identify distinct deliveries across both API service instances.
    barrier = threading.Barrier(8)

    def deliver(number):
        barrier.wait(timeout=10)
        return send((first, second)[number % 2], trigger, number)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(deliver, range(8)))
    assert sorted(status for status, _ in results) == [202] * 3 + [429] * 5
    admitted = next(i for i, (status, _) in enumerate(results) if status == 202)
    original = results[admitted][1]
    status, repeated = send(second, trigger, admitted)
    assert status == 200 and repeated == original
    for status, firing in results:
        if status == 429:
            assert firing["code"] == "WEBHOOK_RATE_LIMITED"
            assert 1 <= firing["retryAfter"] <= 60 and firing["run"] is None
    records = first.triggers.firings(TOKEN, trigger["id"])["firings"]
    assert len([r for r in records if r["run"]]) == 3
    assert "synthetic-private-payload" not in json.dumps(records)
    assert trigger["secret"] not in json.dumps(records)


@database
def test_twenty_per_minute_expiry_and_legacy_behavior(pair):
    first, second, published, reviewed = pair
    trigger = make_trigger(first, published, reviewed, {"requests": 20, "windowSeconds": 60})
    # Cancel each run so the independent unfinished queue bound does not apply.
    for number in range(20):
        status, firing = send(first, trigger, number)
        assert status == 202
        if number == 0:
            first_key = firing["key"]
        first.cancel(TOKEN, firing["run"])
    assert send(second, trigger, 20)[0] == 429
    # Move only the first accepted firing outside the window, using the test DB clock.
    with first.storage.transaction(write=True) as (conn, _, _):
        conn.execute(
            """UPDATE firings SET created=clock_timestamp() - interval '61 seconds'
               WHERE workspace_id=%s AND trigger_id=%s AND key=%s""",
            (first.workspace, trigger["id"], first_key),
        )
    assert send(second, trigger, 20)[0] == 202
    legacy = make_trigger(first, published, reviewed, None)
    for number in range(4):
        status, firing = send(second, legacy, number)
        assert status == 202
        first.cancel(TOKEN, firing["run"])


@database
def test_http_retry_after_and_rejected_requests_do_not_consume_slots(pair):
    first, second, published, reviewed = pair
    trigger = make_trigger(first, published, reviewed, {"requests": 1, "windowSeconds": 60})
    with pytest.raises(HookRefused) as rejected:
        send(second, trigger, 0, secret="wrong-synthetic-secret")
    assert rejected.value.status == 401
    assert send(second, trigger, 1, payload={"missing": True})[0] == 422
    assert send(first, trigger, 2)[0] == 202
    server = create_server(second, port=0, synthetic=True)
    server.api.scheduling = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
        conn.request("POST", "/hooks/" + trigger["id"], json.dumps({"repo": "widget", "x": 4}),
                     {"Authorization": "Bearer " + trigger["secret"], "Content-Type": "application/json"})
        response = conn.getresponse()
        data = json.loads(response.read())
        assert response.status == 429 and data["code"] == "WEBHOOK_RATE_LIMITED"
        assert response.getheader("Retry-After") == str(data["retryAfter"])
        assert 1 <= data["retryAfter"] <= 60
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@database
def test_declared_webhook_urls_share_limit_and_keep_authorization(tmp_path):
    key = Fernet.generate_key()
    service, _, _ = environment(tmp_path, key=key)
    source = "from orcheo import webhook\n" + SOURCE + """
webhook("forms", inputs={"owner": "acme"}, from_payload={"repo": "/repo"},
        rate_limit={"requests": 1, "window_seconds": 60})
"""
    published = publish(service, source=source)
    compatibility(service)
    reviewed = approval(service.workspace, RECIPE, published["revision"], published["planDigest"])
    trigger = service.triggers.create(TOKEN, {
        "recipe": RECIPE, "revision": published["revision"],
        "declaration": "forms", "approval": reviewed,
    })
    assert trigger["webhook"]["rateLimit"] == {"requests": 1, "windowSeconds": 60}
    auth = {"Authorization": "Bearer " + TOKEN}
    body = b'{"repo":"widget"}'
    with pytest.raises(HookRefused) as refused:
        service.triggers.deliver_named(RECIPE, "forms", {"Authorization": "Bearer invalid"}, body)
    assert refused.value.status == 401
    status, firing = service.triggers.deliver_named(RECIPE, "forms", auth, body)
    assert status == 202
    assert service.triggers.deliver(trigger["id"], auth, body) == (200, firing)
    status, limited = service.triggers.deliver(trigger["id"], auth, b'{"repo":"other"}')
    assert (status, limited["code"]) == (429, "WEBHOOK_RATE_LIMITED")


@database
def test_editing_limit_keeps_history_and_other_triggers_are_independent(pair):
    first, second, published, reviewed = pair
    trigger = make_trigger(first, published, reviewed, None)
    for number in range(3):
        assert send(first, trigger, number)[0] == 202
    first.triggers.update(TOKEN, trigger["id"], {"webhook": {
        **WEBHOOK, "rateLimit": {"requests": 2, "windowSeconds": 60},
    }})
    assert send(second, trigger, 4)[0] == 429
    independent = make_trigger(first, published, reviewed, {"requests": 1, "windowSeconds": 60})
    assert send(second, independent, 4)[0] == 202
    first.triggers.update(TOKEN, trigger["id"], {"webhook": WEBHOOK})
    assert send(second, trigger, 4)[0] == 202


@database
@needs_node
def test_console_edits_rate_limit(pair, tmp_path):
    service, _, published, reviewed = pair
    trigger = make_trigger(service, published, reviewed, None)
    server = create_server(service, port=0, synthetic=True)
    server.api.scheduling = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        triggers_page(tmp_path, server, """
        await dom.press("Edit");
        await dom.waitFor(() => dom.buttons("Save")[0], "the edit form");
        enter("Rate limit", "20");
        enter("Rate window (seconds)", "60");
        await dom.press("Save");
        await dom.waitFor(() => !dom.buttons("Save")[0], "the saved form");
        report(true);
        """)
        rate = service.triggers.get(TOKEN, trigger["id"])["webhook"]["rateLimit"]
        assert rate == {"requests": 20, "windowSeconds": 60}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
