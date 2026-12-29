"""OAuth protected-resource support for the mailbox MCP adapter.

The operator supplies a trusted authorization server and a confidential
introspection client. An OAuth subject has no mailbox authority until an
operator binds it to a grant in the adapter's local database.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from dataclasses import dataclass
from urllib.parse import quote_plus

from orcheo.mailbox_binding import _origin
from orcheo.remote import check_url, fetch, origin

SCOPE = "mailbox"


class OAuthDenied(Exception):
    """The bearer token cannot authorize this resource."""


def issuer_url(value):
    parts = check_url(value)
    if parts.scheme != "https" or parts.query or parts.fragment:
        raise ValueError("Invalid OAuth issuer")
    return value


@dataclass(frozen=True, repr=False)
class OAuthSubject:
    issuer: str
    subject: str
    origin: str | None = None
    issued_at: int | None = None
    authenticated_at: int | None = None

    def key(self):
        issuer_url(self.issuer)
        if (not isinstance(self.subject, str) or not 1 <= len(self.subject) <= 255
                or any(ord(c) < 33 or ord(c) == 127 for c in self.subject)):
            raise ValueError("Invalid OAuth subject")
        data = json.dumps([self.issuer, self.subject], separators=(",", ":")).encode()
        return "oauth:" + hashlib.sha256(data).hexdigest()


class MailOAuth:
    def __init__(self, config):
        self.origin = _origin(config["origin"])
        self.resource = self.origin + "/mcp"
        self.issuer = issuer_url(config["issuer"])
        self.endpoint = config["introspectionEndpoint"]
        endpoint = check_url(self.endpoint)
        if endpoint.scheme != "https" or endpoint.query or origin(self.endpoint) != origin(self.issuer):
            raise ValueError("Introspection must use the configured issuer's HTTPS origin")
        self.client_id = config["clientId"]
        self.secret_env = config["clientSecretEnv"]
        if not isinstance(self.client_id, str) or not self.client_id or not self.secret_env:
            raise ValueError("Invalid introspection client configuration")

    def metadata(self):
        return {"resource": self.resource, "authorization_servers": [self.issuer],
                "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"],
                "resource_name": "Orcheo mailbox adapter"}

    def challenge(self):
        return ('Bearer resource_metadata="' + self.origin
                + '/.well-known/oauth-protected-resource/mcp", scope="' + SCOPE + '"')

    def identity(self, token):
        if (not isinstance(token, str) or not 1 <= len(token) <= 8192
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise OAuthDenied()
        secret = os.environ.get(self.secret_env)
        if not secret:
            raise RuntimeError("OAuth introspection is not configured")
        credentials = quote_plus(self.client_id) + ":" + quote_plus(secret)
        basic = base64.b64encode(credentials.encode()).decode("ascii")
        status, claims = fetch("POST", self.endpoint, server=self.issuer,
                               form={"token": token, "token_type_hint": "access_token"},
                               headers={"Authorization": "Basic " + basic}, timeout=10)
        if status != 200 or not isinstance(claims, dict) or claims.get("active") is not True:
            raise OAuthDenied()
        audiences = claims.get("aud")
        audiences = [audiences] if isinstance(audiences, str) else audiences
        expires = claims.get("exp")
        issued = claims.get("iat")
        authenticated = claims.get("auth_time")
        now = time.time()
        scopes = claims.get("scope")
        if (claims.get("iss") != self.issuer or not isinstance(audiences, list)
                or self.resource not in audiences or type(expires) not in (int, float)
                or not now < expires < float("inf") or type(issued) is not int
                or not 0 <= issued <= now or issued >= expires
                or (authenticated is not None and
                    (type(authenticated) is not int or not 0 <= authenticated <= issued))
                or not isinstance(scopes, str) or SCOPE not in scopes.split()
                or str(claims.get("token_type", "bearer")).lower() != "bearer"):
            raise OAuthDenied()
        subject = OAuthSubject(self.issuer, claims.get("sub"), self.origin, issued, authenticated)
        try:
            subject.key()
        except ValueError:
            raise OAuthDenied() from None
        return subject
