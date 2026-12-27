"""The M5 exit scenario, through the production server behind the TLS proxy.

Every request to Orcheo goes to https://localhost:8443 and is verified
against the run's test CA. Three actors take part:

- the operator, making the console's own API calls with their session and
  following the provider's redirects as their browser would;
- an agent, speaking MCP 2026-07-28 to /mcp with an agent grant that can
  read, publish and execute but not administer;
- GitHub, delivering signed release webhooks.

The synthetic provider changes its issue tool between the first and second
deliveries. Evidence is written to ORCHEO_M5_RUN/evidence.json without
any secret.
"""

import hashlib
import hmac
import http.client
import json
import os
import ssl
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

RUN = Path(os.environ["ORCHEO_M5_RUN"]).resolve()
ENV = dict(
    line.split("=", 1) for line in (RUN / "workspace.env").read_text().splitlines() if line
)
CONTEXT = ssl.create_default_context(cafile=ENV["SSL_CERT_FILE"])
PUBLIC = "https://localhost:8443"
OPERATOR, AGENT = ENV["ORCHEO_TOKEN"], ENV["AGENT_TOKEN"]
CONTROL = ("127.0.0.1", 9301)
MODERN = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
evidence = {"publicUrl": PUBLIC, "steps": []}
started = time.monotonic()


def note(step, **detail):
    entry = {"step": step, "seconds": round(time.monotonic() - started, 2), **detail}
    evidence["steps"].append(entry)
    print(json.dumps(entry)[:400], flush=True)
    return entry


def request(url, method="GET", body=None, headers=None):
    parts = urlsplit(url)
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(parts.hostname, parts.port, context=CONTEXT, timeout=60)
    else:
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=60)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    conn.request(method, target, body, headers or {})
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, dict(response.getheaders()), data


def console(method, path, body=None):
    """A call the console makes, with the operator's session."""
    status, _, data = request(
        PUBLIC + path,
        method,
        None if body is None else json.dumps(body).encode(),
        {"Authorization": f"Bearer {OPERATOR}", "Content-Type": "application/json"},
    )
    envelope = json.loads(data)
    if not envelope["ok"]:
        raise RuntimeError(f"{method} {path}: {status} {envelope['diagnostics']}")
    return envelope["data"]


def control(method="GET", path="/", body=None):
    status, _, data = request(f"http://{CONTROL[0]}:{CONTROL[1]}{path}", method, body)
    return json.loads(data)


class AgentError(Exception):
    pass


class Agent:
    def __init__(self, token):
        self.token = token
        self.id = 0

    def headers(self):
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
        }

    def send(self, method, params):
        self.id += 1
        message = {"jsonrpc": "2.0", "id": self.id, "method": method, "params": {"_meta": MODERN, **params}}
        status, headers, data = request(PUBLIC + "/mcp", "POST", json.dumps(message).encode(), self.headers())
        if headers.get("Content-Type", "").startswith("text/event-stream"):
            replies = [
                json.loads(line[5:])
                for line in data.decode().splitlines()
                if line.startswith("data:")
            ]
            reply = next(r for r in replies if r.get("id") == self.id)
        else:
            reply = json.loads(data)
        if "error" in reply:
            raise AgentError(reply["error"])
        return reply["result"]

    def tool(self, name, **arguments):
        result = self.send("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise AgentError(result["structuredContent"])
        return result["structuredContent"]

    def listen(self, heard):
        """Subscribe to orcheo://events and record each notification's time."""
        message = {
            "jsonrpc": "2.0",
            "id": "listen",
            "method": "subscriptions/listen",
            "params": {"_meta": MODERN, "notifications": {"resourceSubscriptions": ["orcheo://events"]}},
        }
        conn = http.client.HTTPSConnection("localhost", 8443, context=CONTEXT, timeout=120)
        conn.request("POST", "/mcp", json.dumps(message).encode(), self.headers())
        response = conn.getresponse()
        ready = threading.Event()

        def read():
            try:
                for raw in response:
                    line = raw.decode().rstrip("\r\n")
                    if line.startswith("data:"):
                        heard.append((time.monotonic(), json.loads(line[5:])))
                        ready.set()
            except (AttributeError, OSError, ValueError):
                pass  # closed by the agent

        threading.Thread(target=read, daemon=True).start()
        assert ready.wait(10), "no acknowledgment"
        return conn


def deliver(trigger, secret, delivery, payload):
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    status, _, data = request(
        f"{PUBLIC}/hooks/{trigger}",
        "POST",
        body,
        {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": signature,
            "X-GitHub-Delivery": delivery,
            "User-Agent": "GitHub-Hookshot/m5",
        },
    )
    return status, json.loads(data)


def run_started(status, reply):
    assert status == 202 and reply.get("outcome") == "started", (status, reply)
    return reply["run"]


def finished(agent, run_id):
    for _ in range(20):
        run = agent.tool("get_run", run_id=run_id, wait_seconds=10)
        if run["state"] not in ("queued", "running"):
            return run
    raise AssertionError(f"run {run_id} did not finish")


def steps_of(run):
    return {
        s["step"]: {k: v for k, v in s.items() if k not in ("step", "args", "result", "started", "finished")}
        for s in run["steps"]
    }


SOURCE = '''from orcheo import END, START, Input, StateGraph, state, tool

read_release = tool("sample.get_latest_release", version="1.0.0", connection="source")
create_issue = tool("linear.create_issue", connection="tracker")

graph = StateGraph(inputs={
    "owner": Input(str, min_length=1),
    "repo": Input(str, min_length=1),
    "team": Input(str, min_length=1),
})
graph.add_node("fetch", read_release(owner=state.owner, repo=state.repo))
graph.add_node("file", create_issue(team=state.team, title=state.fetch.tag_name))

graph.add_edge(START, "fetch")
graph.add_edge("fetch", "file")
graph.add_edge("file", END)

workflow = graph.compile(name="release-issue", output={"issue": state.file.id})
'''
FIXED = SOURCE.replace(
    "create_issue(team=state.team, title=state.fetch.tag_name)",
    "create_issue(team=state.team, title=state.fetch.tag_name, description=state.fetch.body)",
)
INPUTS = {"owner": "acme", "repo": "widget", "team": "eng"}
RELEASE = {
    "action": "published",
    "release": {"tag_name": "v2.1.0"},
    "repository": {"name": "widget", "owner": {"login": "acme"}},
}


def fixtures(pins, file_args):
    target = lambda step: {  # noqa: E731
        key: pins[step][key]
        for key in ("tool", "connection", "connectionId", "version")
        if pins[step].get(key) and not (key == "version" and pins[step]["version"].startswith("remote-"))
    }
    return {
        "success.json": {
            "inputs": INPUTS,
            "steps": {
                "fetch": {
                    "expectTarget": target("fetch"),
                    "expectArgs": {"owner": "acme", "repo": "widget"},
                    "returns": {"tag_name": "v2.1.0", "body": "Improved search."},
                },
                "file": {
                    "expectTarget": target("file"),
                    "expectArgs": file_args,
                    "returns": {"id": "ENG-9", "url": "https://linear.test/ENG-9"},
                },
            },
            "expectCalls": ["fetch", "file"],
            "expectOutputs": {"issue": "ENG-9"},
        }
    }


def main():
    # 1. The operator adds the remote server in the console and signs in.
    remote_url = "http://127.0.0.1:9300/mcp"
    probed = console("POST", "/connections/remote/probe", {"url": remote_url})
    note("probe", signIn=probed["signIn"])
    added = console(
        "POST", "/connections/remote", {"url": remote_url, "package": "linear", "alias": "tracker"}
    )
    note("add", connection=added["id"], auth=added["auth"], signIn=added["signIn"])
    begun = console("POST", f"/connections/{added['id']}/sign-in", {})
    query = parse_qs(urlsplit(begun["authorizationUrl"]).query)
    note(
        "sign-in started",
        clientId=query["client_id"][0],
        redirectUri=query["redirect_uri"][0],
        resource=query["resource"][0],
        codeChallengeMethod=query["code_challenge_method"][0],
    )
    # The browser: provider consent, back to Orcheo, then into the console.
    status, headers, _ = request(begun["authorizationUrl"])
    assert status == 302
    callback = headers["Location"]
    assert callback.startswith(PUBLIC + "/connections/oauth/callback?")
    status, headers, _ = request(callback)
    assert status == 302
    page = urljoin(callback, headers["Location"])
    status, _, html = request(page.split("#")[0])
    assert status == 200 and b"<html" in html.lower()
    handed = parse_qs(urlsplit(page).fragment.partition("?")[2])
    note(
        "provider returned",
        callbackStatus=302,
        consoleRoute=urlsplit(page).fragment.partition("?")[0],
        consolePage=status,
        handedKeys=sorted(handed),
    )
    signed = console(
        "POST",
        "/connections/oauth/callback",
        {"code": handed["code"][0], "state": handed["state"][0]},
    )
    tools = console("GET", f"/connections/{added['id']}/tools")
    note(
        "signed in",
        signIn=signed["connection"]["signIn"],
        tools={t["tool"]: t["effect"] for t in tools["tools"]},
        metadataDocumentServed=request(PUBLIC + "/oauth/client-metadata.json")[0],
    )

    # 2. The agent finds the remote tool, writes the recipe and publishes it.
    agent = Agent(AGENT)
    discovered = agent.send("server/discover", {})
    found = agent.tool("search_nodes", query="issue")["matches"]
    shown = agent.tool("show_node", tool="linear.create_issue")
    note(
        "agent found tools",
        protocol=discovered["supportedVersions"],
        matches={m["tool"]: m.get("remote", False) for m in found},
        createIssue={"effect": shown["effect"], "example": shown["example"]},
    )
    names = [t["name"] for t in agent.send("tools/list", {})["tools"]]
    note("agent tools touching connections", tools=[n for n in names if "connection" in n or "remote" in n])
    validated = agent.tool("validate_workflow", source=SOURCE)
    resolved = agent.tool("resolve_workflow", source=SOURCE, base="new")
    published = agent.tool(
        "publish_workflow",
        source=SOURCE,
        base="new",
        lock=resolved["lock"],
        fixtures=fixtures(resolved["pins"], {"team": "eng", "title": "v2.1.0"}),
        accept_plan_digest=resolved["planDigest"],
    )
    note(
        "agent published",
        revision=published["revision"],
        writeSet=published["writeSet"],
        warnings=[d["code"] for d in validated.get("diagnostics", [])],
        pins={s: {"tool": p["tool"], "effect": p["effect"], "version": p["version"]} for s, p in resolved["pins"].items()},
    )

    # 3. The operator creates a GitHub release webhook in the console.
    preview = console("POST", f"/recipes/release-issue/revisions/{published['revision']}/preview", {})
    trigger = console(
        "POST",
        "/triggers",
        {
            "recipe": "release-issue",
            "revision": published["revision"],
            "approval": preview["approval"],
            "inputs": {"team": "eng"},
            "webhook": {
                "scheme": "hmac",
                "signatureHeader": "X-Hub-Signature-256",
                "signaturePrefix": "sha256=",
                "deliveryHeader": "X-GitHub-Delivery",
                "inputs": {"owner": "/repository/owner/login", "repo": "/repository/name"},
                "conditions": {"/action": "published"},
            },
        },
    )
    secret = trigger.pop("secret")
    note("webhook created", trigger=trigger["id"], path=trigger["webhook"]["path"], writes=trigger["writes"])

    # 4. A release is published: the recipe files an issue.
    status, first = deliver(trigger["id"], secret, "delivery-1", RELEASE)
    run_started(status, first)
    run = finished(agent, first["run"])
    note("delivery 1", status=status, outcome=first["outcome"], run=run["id"], state=run["state"], steps=steps_of(run), outputs=run.get("outputs"))
    assert run["state"] == "succeeded"

    # 5. The agent listens for events; the provider changes its issue tool.
    heard = []
    listener = agent.listen(heard)
    acknowledged = heard[0][1]
    note("agent subscribed", method=acknowledged["method"])
    cursor = agent.tool("list_events", after="latest")["cursor"]
    control("POST", "/change")
    note("provider changed linear.create_issue", required=["team", "title", "description"])

    status, second = deliver(trigger["id"], secret, "delivery-2", RELEASE)
    run_started(status, second)
    sent_at = time.monotonic()
    run2 = finished(agent, second["run"])
    while len(heard) < 2 and time.monotonic() - sent_at < 10:
        time.sleep(0.05)
    latency = round(heard[1][0] - sent_at, 2) if len(heard) > 1 else None
    calls = control()["calls"]
    note(
        "delivery 2",
        status=status,
        outcome=second["outcome"],
        run=run2["id"],
        state=run2["state"],
        steps=steps_of(run2),
        createIssueCalls=sum(1 for c in calls if c["name"] == "create_issue"),
        notification=heard[1][1]["method"] if len(heard) > 1 else None,
        notificationSeconds=latency,
    )
    assert run2["state"] == "failed" and latency is not None and latency < 5

    # 6. The agent reads what happened.
    events = agent.tool("list_events", after=cursor)["events"]
    triggers = agent.tool("list_triggers")["triggers"]
    paused = next(t for t in triggers if t["id"] == trigger["id"])
    note(
        "agent read events",
        events=[{k: e.get(k) for k in ("type", "state", "code", "step", "run", "trigger")} for e in events],
        trigger={"state": paused["state"], "pausedReason": paused.get("pausedReason")},
    )
    status, third = deliver(trigger["id"], secret, "delivery-3", RELEASE)
    note("delivery while paused", status=status, outcome=third["outcome"], code=third.get("code"), run=third.get("run"))

    # 7. The agent fixes the recipe against the changed tool and republishes.
    head = published["revision"]
    failed_step = next(s for s in run2["steps"] if s["step"] == "file")
    try:
        agent.tool("resolve_workflow", source=SOURCE, base=head, refresh_steps=[failed_step["step"]])
        raise AssertionError("the unchanged recipe resolved")
    except AgentError as error:
        [detail] = error.args[0]["diagnostics"]
    shown = agent.tool("show_node", tool="linear.create_issue")
    validated = agent.tool("validate_workflow", source=FIXED)
    note(
        "agent learned the change",
        resolveUnchanged={k: detail.get(k) for k in ("code", "path", "expected", "missing")},
        showNode={"version": shown["version"], "required": shown["arguments"]["required"]},
        validateFix=validated.get("ok", True),
    )
    refreshed = agent.tool("resolve_workflow", source=FIXED, base=head, refresh_steps=["file"])
    republished = agent.tool(
        "publish_workflow",
        source=FIXED,
        base=head,
        lock=refreshed["lock"],
        fixtures=fixtures(
            refreshed["pins"],
            {"team": "eng", "title": "v2.1.0", "description": "Improved search."},
        ),
        accept_plan_digest=refreshed["planDigest"],
    )
    approval = agent.tool("preview_revision", recipe="release-issue", revision=republished["revision"])["approval"]
    repointed = agent.tool("update_trigger", trigger_id=trigger["id"], revision=republished["revision"], approval=approval)
    note(
        "agent republished and re-pointed",
        pinChanges=[
            {"step": c["step"], "fingerprintChanged": c["before"].get("contractFingerprint") != c["after"].get("contractFingerprint")}
            for c in refreshed["pinChanges"]
        ],
        revision=republished["revision"],
        trigger={"state": repointed["state"], "revision": repointed["revision"]},
    )

    # 8. The next release files an issue with the new argument.
    status, fourth = deliver(trigger["id"], secret, "delivery-4", RELEASE)
    run_started(status, fourth)
    run4 = finished(agent, fourth["run"])
    state = control()
    note(
        "delivery 4",
        status=status,
        outcome=fourth["outcome"],
        run=run4["id"],
        state=run4["state"],
        steps=steps_of(run4),
        outputs=run4.get("outputs"),
        issues=state["issues"],
        createIssueCalls=sum(1 for c in state["calls"] if c["name"] == "create_issue"),
    )
    assert run4["state"] == "succeeded"
    timer = time.monotonic()
    listener.close()
    closing = round(time.monotonic() - timer, 2)

    # 9. Records and the absence of secrets.
    timer = time.monotonic()
    audit = console("GET", "/audit?limit=50")
    firings = console("GET", f"/triggers/{trigger['id']}/firings")
    note("records read", listenerCloseSeconds=closing, readSeconds=round(time.monotonic() - timer, 2))
    evidence["provider"] = {k: state[k] for k in ("mcpRequests", "clients", "authorizations", "proxiedConnections")}
    evidence["audit"] = sorted({e["action"] for e in audit.get("events", [])})
    evidence["firings"] = [{k: f.get(k) for k in ("key", "outcome", "code", "run", "revision")} for f in firings["firings"]]
    text = json.dumps(evidence)
    scanned = control("POST", "/scan", json.dumps([text, json.dumps(audit), json.dumps(firings)]).encode())
    evidence["secrets"] = {
        "providerTokensIssued": scanned["tokensIssued"],
        "providerTokensFound": scanned["found"],
        "orcheoTokensFound": sum(token in text for token in (OPERATOR, AGENT, secret)),
    }
    evidence["secrets"]["atRest"] = at_rest()
    (RUN / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
    note("done", secrets=evidence["secrets"])


def at_rest():
    """Look for the provider's tokens in every database row, every state
    file and the service logs in the run directory."""
    import psycopg

    parts, rows = [], 0
    with psycopg.connect(ENV["ORCHEO_DSN"]) as conn:
        tables = [r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")]
        for table in tables:
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                parts.append(repr(row))
                rows += 1
    files = [p for p in (RUN / "state").rglob("*") if p.is_file()]
    logs = sorted(RUN.glob("*.log"))
    parts += [p.read_bytes().decode("latin-1") for p in files + logs]
    found = control("POST", "/scan", json.dumps(parts).encode())
    return {
        "tables": len(tables),
        "rows": rows,
        "stateFiles": len(files),
        "serviceLogs": [p.name for p in logs],
        "providerTokensIssued": found["tokensIssued"],
        "providerTokensFound": found["found"],
    }


if __name__ == "__main__":
    main()
