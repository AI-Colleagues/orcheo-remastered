"""Direct Stalwart connections using operator-owned mailbox profiles."""
from __future__ import annotations

import hmac
import json
import os
import time
from contextlib import contextmanager

from .core import Diagnostic, canonical, digest, new_id
from .mail_contracts import Grant, MutationUncertain, Refused, TOOLS, address, catalog, execute, validate_call
from .mail_provider import AuthenticationRejected, MailProvider
from .mailbox_binding import _id
from .remote import check_url, fingerprint
from . import stalwart_autoconfig

SCOPE = "urn:ietf:params:oauth:scope:mail"


def denied():
    raise Diagnostic("MAILBOX_BINDING_INVALID", exit_code=3, reason="mismatch")


def validated_profile(p):
    """Validate both legacy profiles and administrator-owned enrollment policies."""
    try:
        if set(p) - {"issuer", "address", "policy", "clientId", "clientSecretEnv", "allowPrivate",
                     "imap", "smtp", "operations", "recipients", "signature", "draftsFolder",
                     "sentFolder", "archiveFolder", "trashFolder", "junkFolder", "inboxFolder"}:
            denied()
        issuer = p["issuer"].rstrip("/")
        url = check_url(issuer)
        if url.scheme != "https" or url.path or url.query:
            denied()
        address(p["address"])
        _id(p["policy"])
        if not isinstance(p["clientId"], str) or not p["clientId"]:
            denied()
        if p.get("clientSecretEnv") and not isinstance(p["clientSecretEnv"], str):
            denied()
        if type(p.get("allowPrivate", False)) is not bool:
            denied()
        for protocol in ("imap", "smtp"):
            config = p[protocol]
            if set(config) - {"host", "port", "tls"}:
                denied()
            host = config["host"]
            if not isinstance(host, str) or not host or any(c.isspace() or c in "/@\\" for c in host):
                denied()
            if type(config["port"]) is not int or not 1 <= config["port"] <= 65535:
                denied()
        # Older IMAP profiles have no mode; implicit TLS remains their default.
        if p["imap"].get("tls", "ssl") not in ("ssl", "starttls"):
            denied()
        if p["smtp"].get("tls") not in ("ssl", "starttls"):
            denied()
        if not isinstance(p["operations"], list) or not p["operations"] or not set(p["operations"]) <= set(TOOLS):
            denied()
        if not isinstance(p["recipients"], list):
            denied()
        for recipient in p["recipients"]:
            address(recipient)
        return {**p, "issuer": issuer}
    except (ValueError, KeyError, TypeError, AttributeError, Refused):
        denied()


def profiles(workspace):
    """Read legacy operator-configured mailbox profiles."""
    try:
        raw = json.loads(os.environ.get("ORCHEO_STALWART_MAILBOXES", "{}"))
        _id(workspace)
        return {_id(name): validated_profile(p) for name, p in raw.get(workspace, {}).items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        denied()


def enrollment_profile(workspace, issuer):
    """Resolve administrator policy for a new issuer, independently of user identity."""
    from .mailbox_binding import _origin

    _id(workspace)
    issuer = _origin(issuer)
    try:
        policies = json.loads(os.environ.get("ORCHEO_STALWART_POLICIES", "{}"))
        options = policies.get(workspace, {}).get(issuer, {})
        if not isinstance(options, dict) or set(options) & {"issuer", "address", "clientId"}:
            denied()
        host = check_url(issuer).hostname
        p = {"issuer": issuer, "address": "unconfirmed@example.invalid", "clientId": "orcheo",
             "policy": "v1",
             "operations": [name for name, (_, read) in TOOLS.items() if read],
             "recipients": [], **options}
        # Preserve the existing default representation (and its policy digest).
        # Merge only explicitly supplied endpoint fields before validation.
        for protocol, defaults in (("imap", {"host": host, "port": 993}),
                                   ("smtp", {"host": host, "port": 587, "tls": "starttls"})):
            override = options.get(protocol, {})
            if not isinstance(override, dict):
                denied()
            p[protocol] = {**defaults, **override}
        p = validated_profile(p)
        del p["address"]
        return p
    except (ValueError, KeyError, TypeError, AttributeError):
        denied()


def default_profile(workspace, issuer):
    """Resolve the current enrollment defaults and optional endpoint overrides."""
    from .mailbox_binding import _origin

    _id(workspace)
    issuer = _origin(issuer)
    try:
        endpoints = json.loads(os.environ.get("ORCHEO_STALWART_ENDPOINTS", "{}"))
        options = endpoints.get(workspace, {}).get(issuer, {})
        allowed = {"imap", "smtp", "allowPrivate", "draftsFolder", "sentFolder",
                   "archiveFolder", "trashFolder", "junkFolder", "inboxFolder"}
        if not isinstance(options, dict) or set(options) - allowed:
            denied()
        host = check_url(issuer).hostname
        p = {"issuer": issuer, "address": "unconfirmed@example.invalid", "clientId": "orcheo",
             "policy": "v2", "operations": list(TOOLS), "recipients": [], **options}
        for protocol, defaults in (("imap", {"host": host, "port": 993}),
                                   ("smtp", {"host": host, "port": 587, "tls": "starttls"})):
            override = options.get(protocol, {})
            if not isinstance(override, dict):
                denied()
            p[protocol] = {**defaults, **override}
        p = validated_profile(p)
        del p["address"]
        return p
    except (ValueError, KeyError, TypeError, AttributeError):
        denied()


def endpoint_options(workspace, issuer):
    """Read explicit operator overrides after validating the profile."""
    default_profile(workspace, issuer)
    return json.loads(os.environ.get("ORCHEO_STALWART_ENDPOINTS", "{}")).get(
        workspace, {}).get(issuer, {})


def discover_endpoints(workspace, issuer, mailbox):
    options = endpoint_options(workspace, issuer)
    return stalwart_autoconfig.discover(
        mailbox, {p: options.get(p, {}) for p in ("imap", "smtp")},
        issuer=issuer, allow_private=options.get("allowPrivate", False))


def discovery_policy(workspace, issuer, endpoints=None):
    """Pin explicit overrides as well as their effective values for v3."""
    return digest([default_profile(workspace, issuer), endpoint_options(workspace, issuer), endpoints])


def profile(workspace, name):
    p = profiles(workspace).get(name)
    if p is None:
        denied()
    return p


def binding(workspace, name):
    p = profile(workspace, name)
    return {"workspaceId": workspace, "mailboxId": name, "policy": digest(p),
            "enrollment": new_id()}


def checked(record, workspace):
    b = record.get("directMailbox")
    if not isinstance(b, dict) or set(b) != {"workspaceId", "mailboxId", "policy", "enrollment"}:
        denied()
    enrollment = record.get("stalwartEnrollment")
    if enrollment is None:
        p = profile(workspace, b["mailboxId"])
        policy = digest(p)
    else:
        if not isinstance(enrollment, dict) or set(enrollment) - {"issuer", "address", "defaults", "endpoints"}:
            denied()
        if "defaults" in enrollment and enrollment["defaults"] not in (2, 3):
            denied()
        resolver = default_profile if enrollment.get("defaults") in (2, 3) else enrollment_profile
        p = resolver(workspace, enrollment.get("issuer"))
        policy = digest(p)
        if enrollment.get("defaults") == 3:
            policy = discovery_policy(workspace, enrollment.get("issuer"))
            if ("address" in enrollment) != ("endpoints" in enrollment):
                denied()
            if "endpoints" in enrollment:
                try:
                    endpoints = enrollment["endpoints"]
                    if not isinstance(endpoints, dict) or set(endpoints) != {"imap", "smtp"}:
                        denied()
                    endpoints = {k: stalwart_autoconfig.endpoint(v) for k, v in endpoints.items()}
                except (ValueError, TypeError):
                    denied()
                policy = discovery_policy(workspace, enrollment.get("issuer"), endpoints)
                options = endpoint_options(workspace, enrollment.get("issuer"))
                p = {**p, **endpoints, "_privateProtocols": [
                    k for k in ("imap", "smtp")
                    if p.get("allowPrivate") is True and "host" in options.get(k, {})
                ]}
        elif "endpoints" in enrollment:
            denied()
        if "address" in enrollment:
            try:
                p = {**p, "address": address(enrollment["address"])}
            except Refused:
                denied()
    if (b["workspaceId"] != workspace or b["policy"] != policy
            or not isinstance(b["enrollment"], str) or len(b["enrollment"]) != 32
            or any(c not in "0123456789abcdef" for c in b["enrollment"])
            or record["url"] != p["issuer"]):
        denied()
    return p


def subject_binding(profile, identity, key):
    """Verify UserInfo and derive a private, issuer-scoped subject binding."""
    if (not isinstance(identity, dict)
            or ("email_verified" in identity and identity["email_verified"] is not True)
            or ("iss" in identity and identity["iss"] != profile["issuer"])):
        raise Diagnostic("SIGN_IN_FAILED")
    try:
        detected = address(identity.get("email"))
        expected = address(profile["address"]) if profile.get("address") else None
    except Refused:
        raise Diagnostic("SIGN_IN_FAILED") from None
    if expected is not None and detected != expected:
        raise Diagnostic("SIGN_IN_FAILED")
    subject = identity.get("sub")
    if (not isinstance(subject, str) or not 1 <= len(subject) <= 255
            or any(not 33 <= ord(c) <= 126 for c in subject)):
        raise Diagnostic("SIGN_IN_FAILED")
    return hmac.digest(key, canonical(["stalwart-subject-v1", profile["issuer"], subject]),
                       "sha256").hex()


def credential_matches(record, value):
    """A rotated token retains the enrollment and verified subject."""
    return (bool(record.get("stalwartSubject"))
            and value.get("_stalwartSubject") == record["stalwartSubject"]
            and value.get("_stalwartEnrollment") == record["directMailbox"].get("enrollment"))


class DirectSession:
    """Worker transport for the same reviewed contracts as the mail adapter."""

    remote = True
    version = "direct-stalwart"
    server_info = {"name": "orcheo-stalwart"}

    @staticmethod
    def workflow_recipients(definition, args):
        """Use only recipients literally bound by the reviewed revision.

        Mailbox-derived recipients cannot be covered by a revision approval.
        Those operations require the direct tool's recipient preview instead.
        """
        from .compiler import is_dynamic, literal_value

        operation = definition["tool"].partition(".")[2]
        if operation in ("reply_to_email", "send_email_draft", "respond_to_email_invitation"):
            raise Diagnostic("DISPATCH_WITHHELD")
        if operation not in ("send_email", "save_email_draft", "forward_email"):
            return None
        result = []
        try:
            for field in ("to", "cc", "bcc"):
                expr = definition["args"].get(field, [])
                if is_dynamic(expr):
                    raise Refused()
                values = literal_value(expr)
                if values != args.get(field, []):
                    raise Refused()
                result.extend(address(value) for value in values)
            if not result:
                raise Refused()
        except (Refused, TypeError):
            raise Diagnostic("DISPATCH_WITHHELD") from None
        return result

    def __init__(self, remotes, record, lifetime):
        self.remotes = remotes
        self.record = record
        self.p = checked(record, remotes.workspace)
        if "stalwartEnrollment" in record and not record.get("stalwartSubject"):
            denied()
        self.deadline = time.monotonic() + lifetime
        self.tools = self.list_tools()
        self.expected = {}
        self.args = {}
        self.token = None
        self.fence = None
        self.execution_fence = None

    def list_tools(self):
        return {t["name"]: t for t in catalog() if t["name"] in self.p["operations"]}

    def prepare(self, expected, arguments=None):
        self.release()
        checked(self.record, self.remotes.workspace)
        for qualified, fp in expected.items():
            tool = self.tools.get(qualified.partition(".")[2])
            if not tool or fingerprint(tool) != fp:
                raise Diagnostic("TOOL_CONTRACT_CHANGED", tool=qualified)
        # Refresh before acquiring the dispatch fence. Disconnect waits for
        # active dispatches after disabling the connection.
        from .remotes import Credentials

        authorization, self.version_used = Credentials(
            self.remotes, self.record["id"]
        ).header_with_version()
        self.token = authorization.removeprefix("Bearer ")
        for qualified, args in (arguments or {}).items():
            try:
                validate_call(self.grant(), qualified.partition(".")[2], args)
            except Refused:
                raise Diagnostic("MCP_INVALID_ARGUMENT") from None
        db = self.remotes.storage.connect()
        try:
            db.autocommit = True
            db.execute("SET lock_timeout = '90000'")
            db.execute("SELECT pg_advisory_lock_shared(hashtextextended(%s, 0))",
                       (self.lock_key(),))
            with self.remotes.db() as conn:
                current = self.remotes.remote(conn, self.record["id"])
                from .github_pr import oauth_disabled
                if (not current["enabled"] or current.get("directMailbox") != self.record["directMailbox"]
                        or current["policyVersion"] != self.record["policyVersion"]
                        or any(oauth_disabled(current, q) for q in expected)):
                    denied()
                checked(current, self.remotes.workspace)
            self.fence = db
        except BaseException:
            db.close()
            raise
        self.expected = dict(expected)
        self.args = {q: digest(a) for q, a in (arguments or {}).items()}

    def admit_write(self):
        # Acquire before the final history check. Pause acquires the exclusive
        # side before changing the workspace state.
        if self.execution_fence is not None:
            return
        fence = self.remotes.storage.execution_fence()
        fence.__enter__()
        self.execution_fence = fence
        try:
            with self.remotes.storage.transaction(execution=True):
                pass
        except BaseException:
            self.release_execution()
            raise

    def release_execution(self):
        if self.execution_fence is not None:
            self.execution_fence.__exit__(None, None, None)
            self.execution_fence = None

    def lock_key(self):
        return f"orcheo-stalwart-dispatch:{self.remotes.workspace}:{self.record['id']}"

    def validate_call(self, qualified, args):
        if (qualified not in self.expected or self.args.get(qualified) != digest(args)
                or self.fence is None or time.monotonic() >= self.deadline):
            raise Diagnostic("MCP_TOOL_NOT_VERIFIED")

    def send_call(self, qualified, args):
        # The worker durably reserves the call before invoking call_result.
        # The dispatch fence remains held until that operation settles.
        self.validate_call(qualified, args)
        return qualified.partition(".")[2], args

    def grant(self):
        p = self.p
        name = self.record["directMailbox"]["mailboxId"]
        return Grant(self.remotes.workspace, name, p["issuer"], p["policy"],
                     tuple(p["operations"]), tuple(p["recipients"]),
                     self.authority_generation(),
                     self.record.get("stalwartEnrollment", {}).get("defaults") in (2, 3))

    def authority_generation(self):
        # A new enrollment gets a new connection ID, even if a profile is
        # restored to an earlier value. Neither old IDs nor claims can follow it.
        return digest([self.record["id"], self.record["directMailbox"]["policy"],
                       self.record["directMailbox"]["enrollment"]])

    def provider(self):
        grant = self.grant()
        p = self.p
        config = {"address": p["address"], "signature": p.get("signature", "")}
        for protocol in ("imap", "smtp"):
            private = (protocol in p["_privateProtocols"] if "_privateProtocols" in p
                       else p.get("allowPrivate", False))
            config[protocol] = {**p[protocol], "username": p["address"],
                                "accessToken": self.token, "allowPrivate": private}
        for key in ("draftsFolder", "sentFolder", "archiveFolder", "trashFolder", "junkFolder", "inboxFolder"):
            if key in p:
                config[key] = p[key]
        return MailProvider({(grant.workspace, grant.mailbox): config}, self.remotes.service.lock_key)

    def call_result(self, handle, qualified, contract=None, *, approved_recipients=None):
        operation, args = handle
        grant = self.grant()
        name = grant.mailbox
        try:
            if operation in ("send_email", "save_email_draft", "forward_email", "reply_to_email",
                             "send_email_draft", "respond_to_email_invitation") and approved_recipients is None:
                raise Refused()
            provider = self.provider()
            provider.approved_recipients = approved_recipients
            validate_call(grant, operation, args)
            key = args.get("idempotencyKey")
            if key is None:
                return execute(provider, grant, operation, args)
            scope = (self.remotes.workspace, name, operation, key)
            # Keep the existing key namespace: a previous generation's claim
            # conflicts instead of returning its result or repeating a write.
            fingerprint = hmac.digest(self.remotes.service.lock_key,
                                      canonical(["stalwart-claim-v2", self.authority_generation(), args]),
                                      "sha256").hex()
            with self.remotes.db() as conn:
                claimed = conn.execute(
                    "INSERT INTO stalwart_claims VALUES (%s,%s,%s,%s,%s,NULL) "
                    "ON CONFLICT DO NOTHING RETURNING key", (*scope, fingerprint)
                ).fetchone()
                if not claimed:
                    row = conn.execute(
                        "SELECT fingerprint,result FROM stalwart_claims WHERE workspace_id=%s "
                        "AND mailbox_id=%s AND operation=%s AND key=%s", scope
                    ).fetchone()
                    if not row or row["fingerprint"] != fingerprint or row["result"] is None:
                        raise Refused()
                    return self.remotes.service.decrypt(row["result"])
            # The claim commits before provider I/O. An interrupted send is
            # never repeated, even if its outcome is unknown.
            result = execute(provider, grant, operation, args)
            sealed = self.remotes.service.encrypt(result)
            with self.remotes.db() as conn:
                conn.execute("UPDATE stalwart_claims SET result=%s WHERE workspace_id=%s "
                             "AND mailbox_id=%s AND operation=%s AND key=%s", (sealed, *scope))
            return result
        except MutationUncertain:
            if approved_recipients is not None:
                raise
            raise Diagnostic("MCP_TOOL_ERROR") from None
        except Exception as exc:
            if isinstance(exc, AuthenticationRejected):
                self.remotes.mark_required(self.record["id"], self.version_used)
            # Never include server replies, credentials or message content.
            raise Diagnostic("MCP_TOOL_ERROR") from None
        finally:
            self.release()

    def release(self):
        self.release_execution()
        if self.fence is not None:
            self.fence.close()
            self.fence = None
        self.token = None

    def close(self):
        self.release()


@contextmanager
def disconnect_fence(remotes, connection_id):
    db = remotes.storage.connect()
    try:
        db.autocommit = True
        db.execute("SET lock_timeout = '90000'")
        db.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                   (f"orcheo-stalwart-dispatch:{remotes.workspace}:{connection_id}",))
        yield
    finally:
        db.close()
