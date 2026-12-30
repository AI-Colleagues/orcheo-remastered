"""Remote MCP servers over Streamable HTTP.

A remote server's provider runs and changes it, so Orcheo trusts the tool
list and hints it publishes and keeps two defenses: a fingerprint check of
the called tool before every send, and conservative write outcomes. This
module lists tools into generated package manifests, decodes results and
runs one transport session per connection per run, negotiating the
stateless 2026-07-28 revision or an earlier one from 2025-03-26 on. A
2026-07-28 request repeats in HTTP headers what its body says.

The session mirrors the stdio session's interface, so the worker's
reservation, send lock and outcome rules apply unchanged: `prepare` lists
or checks the subscription and checks the arguments outside any lock,
`validate_call` and `send_call` run under the send lock, and `call_result`
settles the reply.
"""

from __future__ import annotations

import base64
import http.client
import io
import ipaddress
import logging
import re
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from jsonschema import (
    Draft3Validator,
    Draft4Validator,
    Draft6Validator,
    Draft7Validator,
)

from . import __version__
from .core import MAX_BYTES, Diagnostic, canonical, digest, exceeds, parse_json
from .schemas import (
    CHECK_SECONDS,
    INSTANCE_KEYWORDS,
    NAME_MAPS,
    bounded_error,
    refers_outside,
    schema_validator,
)

logger = logging.getLogger("orcheo.remote")

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
SUBSCRIPTION_KEY = "io.modelcontextprotocol/subscriptionId"
CLIENT_INFO = {"name": "orcheo", "version": __version__}
USER_AGENT = f"orcheo/{__version__}"
TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
PACKAGE = re.compile(r"[a-z][a-z0-9_-]{0,39}")
PAGES = 100
# The most one server's tools may take, and so may the package generated from
# them, which inlining `$ref`s can make far larger than the listing.
LISTING_BYTES = 4 * MAX_BYTES
# Endpoint-mode Cloudflare may need to carry a 5 MiB R2 object as base64.
# Keep the ordinary application payload and other transports at MAX_BYTES.
R2_WIRE_BYTES = 10 * 1024 * 1024
# What an inlined copy may grow to, in times its schema's size, however much
# the rest of its listing has grown.
GROWTH = 4
REDIRECTS = 3
# Server requests (sampling, elicitation, roots) refused during one reply.
INTERACTIONS = 8
# How long to wait for a subscription's acknowledgment before re-listing
# before every call instead.
ACKNOWLEDGE_SECONDS = 5
DEFAULT_TIMEOUT = 30
# The JSON-RPC error for headers that are missing or contradict the body.
HEADER_MISMATCH = -32020
# What `x-mcp-header` may name a header after, and the arguments it may mirror.
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
MIRRORED = ("integer", "string", "boolean")
# Integers beyond this change when a server reads them as doubles.
SAFE_INTEGER = 2**53 - 1


class CallNotSent(Diagnostic):
    """The prepared call was rejected before the HTTP request began."""

    def __init__(self, cause):
        super().__init__(exit_code=cause.exit_code, **cause.data)


class Unauthorized(Diagnostic):
    """The server answered 401. `challenge` is its WWW-Authenticate value,
    which stays out of the diagnostic."""

    def __init__(self, challenge):
        super().__init__("MCP_UNAUTHORIZED")
        self.challenge = challenge


class ModernRefusal(Diagnostic):
    """A refusal that only a 2026-07-28 server gives, so falling back to
    `initialize` would downgrade the session."""


# Addresses and URLs


def loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_url(url, *, code="INVALID_REMOTE_URL"):
    """Return the parts of an HTTPS URL, or HTTP on this host only."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except (TypeError, ValueError, AttributeError):
        raise Diagnostic(code) from None
    if (
        not isinstance(url, str)
        or len(url) > 2048
        or parts.scheme not in ("https", "http")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
        or any(c.isspace() for c in url)
    ):
        raise Diagnostic(code)
    if parts.scheme == "http" and not loopback(parts.hostname):
        raise Diagnostic("HTTPS_REQUIRED")
    del port
    return parts


def check_connection_url(url):
    """Accept only reviewed, nonsecret options on exact hosted MCP endpoints."""
    parts = check_url(url)
    if "#" in url or any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise Diagnostic("INVALID_REMOTE_URL")
    if "?" in url:
        # Match the raw spelling too: encoded names, duplicate keys and alternate
        # paths must never acquire the privileges of a reviewed URL.
        host = parts.hostname.lower()
        if (
            parts.scheme != "https"
            or parts.netloc.lower() not in (host, host + ":443")
            or parts.path != "/mcp"
            or host not in ("mcp.cloudflare.com", "mcp.supabase.com")
        ):
            raise Diagnostic("INVALID_REMOTE_URL")
        options = {}
        for pair in parts.query.split("&"):
            key, separator, value = pair.partition("=")
            if not separator or key in options:
                raise Diagnostic("INVALID_REMOTE_URL")
            if host == "mcp.cloudflare.com":
                valid = key == "codemode" and value == "false"
            else:
                valid = (
                    (key == "project_ref" and re.fullmatch(r"[a-z0-9]{20}", value))
                    or (key == "features" and value == "database")
                    or (key == "read_only" and value == "true")
                )
            if not valid:
                raise Diagnostic("INVALID_REMOTE_URL")
            options[key] = value
    return parts


def wire_limit(parts):
    """Allow a larger HTTP envelope only for reviewed Cloudflare endpoint mode."""
    if (parts.scheme == "https"
            and parts.netloc.lower() in ("mcp.cloudflare.com", "mcp.cloudflare.com:443")
            and parts.path == "/mcp" and parts.query == "codemode=false"
            and not parts.fragment):
        return R2_WIRE_BYTES
    return MAX_BYTES


def canonical_connection_url(url):
    """One identity for a reviewed option set, preserving query-free URLs."""
    parts = check_connection_url(url)
    if not parts.query:
        return url
    query = "&".join(sorted(parts.query.split("&")))
    return urlunsplit((parts.scheme, parts.hostname.lower(), parts.path, query, ""))


def this_host(host):
    """Whether a request to `host` can reach this host. Broader than
    `loopback`, which says where plain HTTP is allowed."""
    host = host.rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_unspecified


def check_provider_url(url, server):
    """Return the parts of a URL that the remote server at `server`, or its
    provider, named for sign-in. Only a server on this host may name one on
    this host, so that no other can point requests at local services."""
    parts = check_url(url, code="INVALID_PROVIDER_URL")
    if this_host(parts.hostname) and not this_host(urlsplit(server).hostname):
        raise Diagnostic("INVALID_PROVIDER_URL")
    return parts


def origin(url):
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return (parts.scheme, (parts.hostname or "").lower(), port)


def target(parts):
    return urlunsplit(("", "", parts.path or "/", parts.query, ""))


# Tools, fingerprints and manifests


def read_only(tool):
    """The effective read-only hint: true only when the server says so."""
    annotations = tool.get("annotations")
    return isinstance(annotations, dict) and annotations.get("readOnlyHint") is True


def fingerprint(tool):
    """Hash what a call depends on, and nothing else, so that a reworded
    description or title blocks nothing."""
    return digest(
        {
            "name": tool["name"],
            "inputSchema": tool["inputSchema"],
            "outputSchema": tool.get("outputSchema"),
            "readOnly": read_only(tool),
        }
    )


def check_tool(tool):
    """Check one listed tool's shape. Returns it, keeping only the fields a
    snapshot records."""
    if not isinstance(tool, dict):
        raise ValueError
    name = tool.get("name")
    if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
        raise ValueError
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError
    schema_validator(schema).check_schema(schema)
    if refers_outside(schema):
        raise ValueError
    kept = {"name": name, "inputSchema": schema}
    if tool.get("outputSchema") is not None:
        output = tool["outputSchema"]
        if not isinstance(output, dict):
            raise ValueError
        schema_validator(output).check_schema(output)
        if refers_outside(output):
            raise ValueError
        kept["outputSchema"] = output
    for key in ("title", "description"):
        if isinstance(tool.get(key), str):
            kept[key] = tool[key][:20000]
    if isinstance(tool.get("annotations"), dict):
        kept["annotations"] = tool["annotations"]
    return kept


def resolve_ref(root, ref):
    """What the reference `ref` names inside `root`, or None."""
    if ref == "#":
        return root
    if not ref.startswith("#/"):
        return None
    node = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif (
            isinstance(node, list)
            # `isdigit` alone takes what `int` refuses, such as `²`.
            and re.fullmatch("[0-9]{1,9}", part)
            and int(part) < len(node)
        ):
            node = node[int(part)]
        else:
            return None
    return node


# Keywords that don't decide which values are valid: annotations, and those
# that name a schema or its dialect.
ANNOTATIONS = frozenset(
    (
        "$anchor",
        "$comment",
        "$dynamicAnchor",
        "$id",
        "$schema",
        "$vocabulary",
        "default",
        "deprecated",
        "description",
        "examples",
        "readOnly",
        "title",
        "writeOnly",
    )
)
# Keywords whose meaning depends on the others of their group beside them.
GROUPS = (
    ("properties", "patternProperties", "additionalProperties"),
    ("prefixItems", "items", "additionalItems"),
    ("if", "then", "else"),
    ("contains", "minContains", "maxContains"),
)
GROUPED = frozenset(key for group in GROUPS for key in group)
# Keywords of those that let anything through when they are `true` or `{}`.
OPEN = frozenset(("additionalProperties", "items", "additionalItems"))
UNEVALUATED = frozenset(("unevaluatedProperties", "unevaluatedItems"))
# Keywords that evaluate properties or items, which the two above pass over.
EVALUATING = (
    GROUPED
    | UNEVALUATED
    | {"allOf", "anyOf", "oneOf", "dependentSchemas", "dependencies"}
)
# Dialects in which nothing beside a `$ref` applies.
REF_ALONE = (Draft3Validator, Draft4Validator, Draft6Validator, Draft7Validator)


def same(first, second):
    """Whether two parts of a schema say the same, which `==` would answer
    wrongly because Python has 1 == True."""
    # `==` stops at the first difference, and serializing reads everything.
    return first == second and canonical(first) == canonical(second)


def lets_through(keyword, value):
    return keyword in OPEN and (value is True or value == {})


def both(first, second):
    """A schema for two schemas that apply to one value from different places,
    so that neither sees what the other evaluates."""
    if second is True or first is False or same(first, second):
        return first
    if first is True or second is False:
        return second
    if (
        isinstance(first, dict)
        and isinstance(second, dict)
        and not (first.keys() | second.keys()) & UNEVALUATED
    ):
        return beside(first, second)
    return {"allOf": [first, second]}


def beside(target, siblings):
    """One schema for a `$ref`'s target and the keywords beside it. Both apply,
    so it accepts what both accept and nothing else. The target's keywords stay
    at the top, where the compiler reads a value's type and properties. A
    keyword beside the `$ref` joins them unless that would change what one of
    them means, or what it means itself, and otherwise goes into a schema of
    its own under `allOf`."""
    if target.keys() & UNEVALUATED and siblings.keys() & EVALUATING:
        # At the top, the target's would pass over what the siblings evaluate.
        wrapped = {**siblings, "allOf": [target, *siblings.get("allOf", [])]}
        # Repeated from the target, where the compiler reads them.
        for key in ("type", "required"):
            if key in target:
                wrapped.setdefault(key, target[key])
        return wrapped
    merged, apart = dict(target), {}
    for group in GROUPS:
        ours = {key: siblings[key] for key in group if key in siblings}
        theirs = {key: target[key] for key in group if key in target}
        if not ours:
            continue
        # Beside a tuple, `true` and `{}` still say which items were evaluated.
        tuples = any(isinstance(side.get("items"), list) for side in (ours, theirs))
        if (
            not theirs
            or same(ours, theirs)
            or (not tuples and all(map(lets_through, theirs, theirs.values())))
        ):
            # The target has nothing here that ours could change.
            merged.update(ours)
        elif not tuples and all(map(lets_through, ours, ours.values())):
            merged.update({**ours, **theirs})
        elif ours.keys() == theirs.keys() == {"items"} and not tuples:
            # With no tuple beside them, both apply to every item.
            merged["items"] = both(theirs["items"], ours["items"])
        elif "properties" in group and all(
            lets_through(key, value)
            or (key != "additionalProperties" and isinstance(value, dict))
            for side in (ours, theirs)
            for key, value in side.items()
        ):
            # With nothing said of the other properties, each name and pattern
            # applies on its own.
            for key, declarations in ours.items():
                if key == "additionalProperties":
                    merged.setdefault(key, declarations)
                    continue
                found = dict(merged.get(key, {}))
                for name, declaration in declarations.items():
                    found[name] = (
                        both(found[name], declaration) if name in found else declaration
                    )
                merged[key] = found
        else:
            apart.update(ours)
    if not isinstance(merged.get("items"), list):
        # It says nothing then, and jsonschema fails on it beside `items: true`.
        merged.pop("additionalItems", None)
    for key, value in siblings.items():
        if key in GROUPED:
            continue
        if key not in target or key in ANNOTATIONS:
            merged[key] = value
            continue
        theirs = target[key]
        listed = isinstance(value, list) and isinstance(theirs, list)
        if key == "allOf" and listed:
            merged[key] = theirs + value
        elif key == "required" and listed:
            named = {name for name in theirs if isinstance(name, str)}
            merged[key] = theirs + [
                name
                for name in value
                if not (isinstance(name, str) and name in named)
            ]
        elif not same(theirs, value):
            apart[key] = value
    if apart:
        merged["allOf"] = [*merged.get("allOf", []), apart]
    return merged


# Keywords that apply a schema to the same value, so that what it evaluates
# counts for `unevaluatedProperties` and `unevaluatedItems` beside them.
IN_PLACE = {"$ref", "allOf", "anyOf", "oneOf", "if", "then", "else", "dependentSchemas"}


def relax(schema, weakened):
    """Drop from `schema` what would refuse more for accepting more, now that
    the copies under its `weakened` keywords may accept what theirs don't."""
    also = []
    if "oneOf" in weakened:
        also.append({"anyOf": schema.pop("oneOf")})
    if "if" in weakened:
        # Moved where they refuse nothing, so that the arguments they declare
        # are still found.
        parts = [schema.pop(key) for key in ("if", "then", "else") if key in schema]
        also.append({"anyOf": parts + [{}]})
    if also:
        schema["allOf"] = schema.get("allOf", []) + also
    if "not" in weakened:
        schema.pop("not", None)
    if "contains" in weakened:
        schema.pop("maxContains", None)
    if weakened & IN_PLACE:
        schema.pop("unevaluatedProperties", None)
        schema.pop("unevaluatedItems", None)


def inline_refs(schema, limit=MAX_BYTES, spare=None):
    """Return `schema` with its local `$ref`s inlined, so each property's
    schema can be checked on its own. A recursive or unresolved reference
    becomes `{}`, which accepts anything, and what would turn that against a
    value is relaxed, so a cut never makes the result refuse what `schema`
    accepts. The live schema still checks every call.

    Returns None for a copy over `limit`. A copy costs as much to drop as to
    keep, so the schemas of one listing share `spare`, a one-item list, for
    what they need beyond `GROWTH` times their own size."""
    if spare is not None:
        own = min(limit, GROWTH * len(canonical(schema)))
        limit = min(limit, own + spare[0])
    budget = [limit]
    # Whether what stands beside a `$ref` is left out of the copy.
    alone = schema_validator(schema) in REF_ALONE
    # How many references were replaced by something that accepts more.
    cuts = [0]
    # The budget is spent on what the serialized result would hold: one for
    # each object or list, and the size of every key and value copied in, each
    # time it is copied. Counting nodes alone would let what many `$ref`s
    # share be serialized once per use before its size was ever checked.
    sizes = {}

    def spend(cost):
        budget[0] -= cost
        if budget[0] < 0:
            raise OverflowError

    def charge(value):
        # Sized once per object, so charging it again is cheap.
        size = sizes.get(id(value))
        if size is None:
            size = sizes[id(value)] = len(canonical(value))
        spend(size)

    def walk(node, stack, names=False):
        if isinstance(node, list):
            spend(1)
            return [walk(item, stack) for item in node]
        if not isinstance(node, dict):
            charge(node)
            return node
        spend(1)
        # In a map of names, such as `properties`, `$ref` is only a name.
        reference = None if names else node.get("$ref")
        if not isinstance(reference, str):
            reference = None
        rest = {}
        inlined = {}
        weakened = set()
        for key, value in node.items():
            if reference is not None:
                if key == "$ref" or (alone and key not in ANNOTATIONS):
                    continue
            if node is schema and key in ("$defs", "definitions"):
                continue
            if key in ("$dynamicRef", "$recursiveRef") and not names:
                # It may name a definition that the copy doesn't keep.
                cuts[0] += 1
                weakened.add("$ref")
                continue
            charge(key)
            before = cuts[0]
            if names:
                rest[key] = walk(value, stack)
            elif key in INSTANCE_KEYWORDS:
                charge(value)
                rest[key] = value
            else:
                rest[key] = walk(value, stack, key in NAME_MAPS)
            if cuts[0] > before:
                weakened.add(key)
        if reference is not None:
            # Following it reads the whole string, however little it adds.
            charge(reference)
            target = None
            if reference not in stack and len(stack) < 32:
                target = resolve_ref(schema, reference)
            before = cuts[0]
            inlined = None if target is None else walk(target, stack + (reference,))
            if not isinstance(inlined, dict):
                # `{}` says all that `true` does, and less than anything else.
                cuts[0] += inlined is not True
                inlined = {}
            if cuts[0] > before:
                weakened.add("$ref")
        # A target has relaxed its own keywords, which leaves those beside it.
        if weakened and not names:
            relax(rest, weakened)
        return rest if reference is None else beside(inlined, rest)

    try:
        result = walk(schema, ())
        if len(canonical(result)) > limit:
            raise OverflowError
        return result
    except (OverflowError, RecursionError):
        return None
    finally:
        if spare is not None:
            spare[0] -= max(0, limit - max(budget[0], 0) - own)


def summary(tool):
    text = tool.get("description") or tool.get("title") or tool["name"]
    line = text.strip().splitlines()[0] if text.strip() else tool["name"]
    return line[:200]


def declared(schema):
    """The arguments an input schema declares, each with the declarations that
    always apply to it, and the names it always requires. Besides its own
    keywords, those of a `$ref` beside them and of the schemas composing it
    count. A name declared only for some values, as under `anyOf`, has no
    declaration that always applies."""
    names, required = {}, {}
    pending, seen = [(schema, True)], set()
    # `pending` grows as it is walked, and keeps every node in it alive.
    for node, always in pending:
        if not isinstance(node, dict) or (id(node), always) in seen:
            continue
        seen.add((id(node), always))
        if isinstance(node.get("properties"), dict):
            for name, declaration in node["properties"].items():
                declarations = names.setdefault(name, [])
                if always:
                    declarations.append(declaration)
        if always and isinstance(node.get("required"), list):
            required.update(
                dict.fromkeys(n for n in node["required"] if isinstance(n, str))
            )
        if isinstance(node.get("$ref"), str):
            pending.append((resolve_ref(schema, node["$ref"]), always))
        for key in ("allOf", "anyOf", "oneOf"):
            if isinstance(node.get(key), list):
                every = always and key == "allOf"
                pending.extend((part, every) for part in node[key])
        pending.extend((node.get(key), False) for key in ("if", "then", "else"))
        for key in ("dependentSchemas", "dependencies"):
            if isinstance(node.get(key), dict):
                pending.extend((part, False) for part in node[key].values())
    for name in required:
        names.setdefault(name, [])
    return names, list(required)


def argument_schema(source, spare=None):
    """The input schema a recipe is compiled against: the server's with its
    references inlined, and at its top every argument it declares or requires
    anywhere. The live schema still checks every call before it is sent."""
    arguments = inline_refs(source, spare=spare)
    if arguments is None:
        # Too large or deep to inline: keep the names only.
        names, required = declared(source)
        properties = {name: {} for name in names}
        return {"type": "object", "properties": properties, "required": required}
    names, required = declared(arguments)
    # Also the arguments named beside a `$ref` that the copy leaves out.
    for name in declared(source)[0]:
        names.setdefault(name, [])
    arguments.setdefault("type", "object")
    if not isinstance(arguments.get("properties"), dict):
        arguments["properties"] = {}
    for name, found in names.items():
        # Checked on its own only where every declaration agrees.
        agreed = found and all(item == found[0] for item in found)
        arguments["properties"].setdefault(name, found[0] if agreed else {})
    if required:
        arguments["required"] = required
    return arguments


def contract(tool, qualified, alias, spare=None):
    arguments = argument_schema(tool["inputSchema"], spare)
    result = {}
    if "outputSchema" in tool:
        output = tool["outputSchema"]
        result = inline_refs(output, spare=spare)
        if result is None:
            # Too large to inline. Asking more of a result than the type the
            # schema declares could fail a run after its write.
            result = {"type": output["type"]} if "type" in output else {}
    variable = re.sub(r"[^a-z0-9_]", "_", tool["name"].lower()) or "call"
    if variable[0].isdigit():
        variable = "t_" + variable
    return {
        "summary": summary(tool),
        **({"title": tool["title"]} if "title" in tool else {}),
        **({"description": tool["description"]} if "description" in tool else {}),
        "annotations": tool.get("annotations", {}),
        "effect": "read" if read_only(tool) else "write",
        "arguments": arguments,
        "result": result,
        "decoder": "remote",
        "policy": "remote",
        "upstreamFingerprint": fingerprint(tool),
        "example": f'{variable} = tool("{qualified}", connection="{alias}")',
    }


def manifest(package, alias, tools, *, github_triage=False):
    """A generated package for one listing. Its version is the digest of its
    content, so each distinct listing is its own immutable package."""
    contracts = {}
    size = 0
    # Enough for every copy a package that is small enough can hold.
    spare = [LISTING_BYTES]
    for tool in sorted(tools.values(), key=lambda item: item["name"]):
        entry = contract(tool, f"{package}.{tool['name']}", alias, spare)
        # Checked tool by tool, so an oversized package is never built whole.
        size += len(canonical(entry))
        if size > LISTING_BYTES:
            raise Diagnostic("MCP_TOOL_LIST_LIMIT")
        contracts[tool["name"]] = entry
    if github_triage:
        from .github_pr import oauth_contracts

        for name, entry in oauth_contracts(tools).items():
            size += len(canonical(entry))
            if size > LISTING_BYTES:
                raise Diagnostic("MCP_TOOL_LIST_LIMIT")
            contracts[name] = entry
    body = {"package": package, "kind": "remote", "tools": contracts}
    return {**body, "version": "remote-" + digest(body)[:16]}


def decode(reply):
    """The remote result rules: structured content when present, else the
    text. A reply that isn't an error always decodes."""
    if not isinstance(reply, dict) or reply.get("isError"):
        raise Diagnostic("MCP_TOOL_ERROR")
    if "structuredContent" in reply:
        return reply["structuredContent"]
    content = reply.get("content")
    texts = [
        block["text"]
        for block in (content if isinstance(content, list) else [])
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    if not texts:
        return None
    if len(texts) > 1:
        return texts
    try:
        return parse_json(texts[0])
    except (ValueError, UnicodeError):
        return texts[0]


# Request headers


def header_value(value):
    """`value` as the text of a header: base64 encoded when it isn't safe as
    it stands, or when it would read as encoded."""
    plain = all(" " <= c <= "~" for c in value) and value == value.strip(" ")
    if plain and not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    return "=?base64?" + base64.b64encode(value.encode()).decode() + "?="


def header_params(schema):
    """The arguments that a tool's input schema has mirrored into headers, as
    `{header name: property names leading to it}`. Raises `ValueError` for an
    `x-mcp-header` that the 2026-07-28 transport doesn't allow."""
    found, taken = {}, set()
    # The path is None once anything but `properties` leads to a schema.
    pending = [(schema, ())]
    for node, path in pending:
        if isinstance(node, list):
            pending.extend((item, None) for item in node)
        if not isinstance(node, dict):
            continue
        if "x-mcp-header" in node:
            name = node["x-mcp-header"]
            kinds = node.get("type")
            kinds = kinds if isinstance(kinds, list) else [kinds]
            # A nullable argument is left out of the headers when it is null.
            kinds = [kind for kind in kinds if kind != "null"]
            if (
                not path
                or len(kinds) != 1
                or kinds[0] not in MIRRORED
                or not isinstance(name, str)
                or not HEADER_NAME.fullmatch(name)
                or name.lower() in taken
            ):
                raise ValueError("x-mcp-header")
            taken.add(name.lower())
            found[name] = path
        for key, value in node.items():
            if key in INSTANCE_KEYWORDS:
                continue
            if key in NAME_MAPS and isinstance(value, dict):
                inside = key == "properties" and path is not None
                pending.extend(
                    (item, path + (name,) if inside else None)
                    for name, item in value.items()
                )
            else:
                pending.append((value, None))
    return found


def mirrored(schema, args):
    """The `Mcp-Param` headers of a call with `args` to a tool whose input
    schema is `schema`."""
    headers = {}
    for name, path in header_params(schema).items():
        value = args
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        if value is None:
            continue
        if isinstance(value, str):
            text = value
        elif isinstance(value, bool):
            text = "true" if value else "false"
        elif (
            isinstance(value, (int, float))
            and abs(value) <= SAFE_INTEGER
            and value == int(value)
        ):
            text = str(int(value))
        else:
            raise Diagnostic("MCP_INVALID_ARGUMENT")
        headers["Mcp-Param-" + name] = header_value(text)
    return headers


def error_code(response):
    """The JSON-RPC error code in a refusal's body, if it holds one."""
    try:
        return parse_json(response.read(MAX_BYTES))["error"]["code"]
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
    ):
        return None


# Transport


class Timed:
    """An HTTP connection that is over at `deadline`, a monotonic time. A
    socket timeout alone starts again with each read and write, so a reply
    that trickles in would never time out. Here each one is given only what
    is left until the deadline."""

    def __init__(self, *args, deadline, **kwargs):
        super().__init__(*args, **kwargs)
        self.deadline = deadline
        self.aborted = False
        # Our own reference, because http.client drops `sock` as soon as a
        # reply is to close the connection, while that reply still reads it.
        self.channel = None
        self._create_connection = self.dial

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0 or self.aborted:
            raise TimeoutError
        return left

    def allow(self):
        self.channel.settimeout(self.remaining())

    def dial(self, address, *ignored):
        """`socket.create_connection`, but with one deadline for all of a
        name's addresses instead of a whole timeout for each. Each gets an
        equal share of the time left, so one that answers nothing leaves
        time for the next."""
        failure = OSError()
        found = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
        for tried, (family, kind, protocol, _, where) in enumerate(found):
            sock = None
            try:
                sock = socket.socket(family, kind, protocol)
                sock.settimeout(self.remaining() / (len(found) - tried))
                sock.connect(where)
                # What is left then bounds a TLS handshake.
                sock.settimeout(self.remaining())
                return sock
            except OSError as exc:
                failure = exc
                if sock is not None:
                    sock.close()
        raise failure

    def connect(self):
        super().connect()
        self.channel = self.sock

    def send(self, data):
        if self.channel is not None:
            self.allow()
        super().send(data)

    def response_class(self, sock, *args, **kwargs):
        response = http.client.HTTPResponse(sock, *args, **kwargs)
        response.fp = io.BufferedReader(TimedReader(response.fp.detach(), self))
        return response

    def abort(self):
        """End the connection now, also under another thread's read."""
        self.aborted = True
        if self.channel is not None:
            try:
                self.channel.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class TimedReader(io.RawIOBase):
    """A reply's socket reader, held to its connection's deadline."""

    def __init__(self, raw, connection):
        self.raw = raw
        self.connection = connection

    def readable(self):
        return True

    def readinto(self, buffer):
        self.connection.allow()
        return self.raw.readinto(buffer)

    def close(self):
        self.raw.close()
        super().close()


class PlainConnection(Timed, http.client.HTTPConnection):
    pass


class TLSConnection(Timed, http.client.HTTPSConnection):
    pass


def open_connection(parts, deadline):
    """A connection, not yet made, to the server of a checked URL."""
    if parts.scheme == "https":
        return TLSConnection(
            parts.hostname,
            parts.port,
            deadline=deadline,
            context=ssl.create_default_context(),
        )
    return PlainConnection(parts.hostname, parts.port, deadline=deadline)


def server_events(response, budget):
    """Yield the data of each server-sent event in `response`."""
    data = []
    while True:
        try:
            line = response.readline(budget[0] + 1)
        except (socket.timeout, TimeoutError):
            raise Diagnostic("MCP_CALL_TIMEOUT") from None
        except (OSError, http.client.HTTPException):
            raise Diagnostic("MCP_TRANSPORT_LOST") from None
        if not line:
            if data:
                yield "\n".join(data)
            return
        budget[0] -= len(line)
        if budget[0] < 0:
            raise Diagnostic("PAYLOAD_LIMIT")
        line = line.rstrip(b"\r\n")
        if not line:
            if data:
                yield "\n".join(data)
                data = []
            continue
        if line.startswith(b":"):
            continue
        name, _, value = line.partition(b":")
        if name == b"data":
            data.append(value.removeprefix(b" ").decode("utf-8", "replace"))


class Exchange:
    """One HTTP request on its own connection, read as JSON-RPC messages."""

    def __init__(self, session, conn):
        self.session = session
        self.conn = conn
        self.response = None

    def messages(self):
        response = self.response
        kind = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
        limit = wire_limit(self.session.parts)
        budget = [limit]
        if kind == "application/json":
            try:
                data = response.read(limit + 1)
            except (socket.timeout, TimeoutError):
                raise Diagnostic("MCP_CALL_TIMEOUT") from None
            except (OSError, http.client.HTTPException):
                raise Diagnostic("MCP_TRANSPORT_LOST") from None
            if len(data) > limit:
                raise Diagnostic("PAYLOAD_LIMIT")
            try:
                message = parse_json(data)
            except (ValueError, UnicodeError):
                raise Diagnostic("MCP_INVALID_MESSAGE") from None
            yield from message if isinstance(message, list) else [message]
            return
        if kind != "text/event-stream":
            raise Diagnostic("MCP_INVALID_MESSAGE")
        for data in server_events(response, budget):
            try:
                yield parse_json(data)
            except (ValueError, UnicodeError):
                raise Diagnostic("MCP_INVALID_MESSAGE") from None

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


class HTTPSession:
    """One transport session with a remote server, for one run or listing.

    `auth` supplies the Authorization header and refreshes it after a
    refused request; None sends no credentials. The token goes only to the
    origin of `url`, and a redirect to another origin is never followed.
    """

    remote = True

    def __init__(self, url, auth=None, *, timeout=DEFAULT_TIMEOUT, lifetime=600):
        self.parts = check_url(url)
        self.url = url
        self.origin = origin(url)
        self.path = target(self.parts)
        # Where the last handshake or listing request was answered, which after
        # a temporary redirect is not `path`. What can't follow a redirect,
        # such as a call, is sent here.
        self.answered = self.path
        self.auth = auth
        self.timeout = min(max(float(timeout), 1), 120)
        self.deadline = time.monotonic() + min(max(lifetime, 1), 3600)
        self.version = None
        self.modern = False
        self.session_id = None
        self.capabilities = {}
        self.server_info = {}
        self.next_id = 0
        self.closed = False
        self.listener = None
        self.subscribed = False
        self.tools = {}
        self.listed_changes = None
        self.expected = {}
        self.checked = {}
        self.call = None
        self.call_header = None
        self.call_version = ...
        self.lock = threading.Lock()
        try:
            self.negotiate()
        except BaseException:
            self.close()
            raise

    # HTTP

    def until(self, seconds=None):
        """The deadline of a request that starts now: the connection's
        timeout from now, or `seconds`, and never after the session's."""
        return min(self.deadline, time.monotonic() + (seconds or self.timeout))

    def connect(self, deadline=None):
        """A new connection for one request, over at `deadline`."""
        if time.monotonic() >= self.deadline:
            raise Diagnostic("MCP_SESSION_DEADLINE")
        conn = open_connection(self.parts, deadline or self.until())
        try:
            conn.connect()
        except (OSError, http.client.HTTPException):
            conn.close()
            raise Diagnostic("MCP_CONNECT_FAILED") from None
        return conn

    def routing(self, message):
        """The headers by which a 2026-07-28 request says what it holds."""
        headers = {"Mcp-Method": message["method"]}
        if message["method"] == "tools/call":
            params = message["params"]
            headers["Mcp-Name"] = header_value(params["name"])
            tool = self.tools.get(params["name"])
            if tool is not None:
                headers.update(mirrored(tool["inputSchema"], params["arguments"]))
        return headers

    def headers(self, authorization, message=None):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": USER_AGENT,
        }
        # Known before `server/discover` answers: it is the one in `_meta`.
        version = MODERN if self.modern else self.version
        if version:
            headers["MCP-Protocol-Version"] = version
        # A response to a server request has no method to repeat.
        if self.modern and message is not None and "method" in message:
            headers.update(self.routing(message))
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if authorization:
            headers["Authorization"] = authorization
        return headers

    def header(self):
        return self.auth.header() if self.auth is not None else None

    def send(self, conn, method, message, authorization, path=None, *,
             prepared_call=False, version=...):
        """Begin one request, marking a rejected call preflight as unsent."""
        if message is not None and exceeds(message, wire_limit(self.parts)):
            raise Diagnostic("PAYLOAD_LIMIT")
        body = canonical(message) if message is not None else None
        try:
            self.validate_header(authorization, version)
        except Diagnostic as exc:
            if prepared_call:
                raise CallNotSent(exc) from None
            raise
        try:
            headers = self.headers(authorization, message)
            conn.request(method, path or self.answered, body, headers)
        except (socket.timeout, TimeoutError):
            raise Diagnostic("MCP_SEND_TIMEOUT") from None
        except (OSError, http.client.HTTPException):
            raise Diagnostic("MCP_TRANSPORT_LOST") from None

    def validate_header(self, authorization, version=...):
        validate = getattr(self.auth, "validate_header", None)
        if validate is not None:
            validate(authorization, version)

    def open(self, conn):
        """Read the status line and headers of the answer on `conn`."""
        exchange = Exchange(self, conn)
        try:
            exchange.response = conn.getresponse()
        except (socket.timeout, TimeoutError):
            raise Diagnostic("MCP_CALL_TIMEOUT") from None
        except (OSError, http.client.HTTPException):
            raise Diagnostic("MCP_TRANSPORT_LOST") from None
        return exchange

    def redirect(self, exchange):
        """Return the same-origin path of a permanent or temporary
        redirect that keeps the method, else raise."""
        response = exchange.response
        location = response.getheader("Location") or ""
        if response.status not in (307, 308) or not location:
            raise Diagnostic("MCP_REDIRECT_REFUSED", status=response.status)
        try:
            absolute = urlsplit(location)
            if ("#" in location or absolute.username is not None
                    or absolute.password is not None):
                raise ValueError()
            if absolute.scheme or absolute.netloc:
                if origin(location) != self.origin:
                    raise ValueError()
                path = target(absolute)
            else:
                path = location if location.startswith("/") else None
        except ValueError:
            raise Diagnostic("MCP_REDIRECT_REFUSED", status=response.status) from None
        if not path:
            raise Diagnostic("MCP_REDIRECT_REFUSED", status=response.status)
        # A query may select a project or restrict tools. Never follow a
        # redirect that can discard or replace those restrictions.
        if (self.parts.query and path != target(self.parts)
                or not self.parts.query and "?" in location):
            raise Diagnostic("MCP_REDIRECT_REFUSED", status=response.status)
        return path

    def post(self, message, *, authorization):
        """Send one message and return the open answer, following
        same-origin 307 and 308 redirects."""
        path = self.path
        deadline = self.until()
        for _ in range(REDIRECTS + 1):
            conn = self.connect(deadline)
            try:
                self.send(conn, "POST", message, authorization, path)
                exchange = self.open(conn)
            except BaseException:
                conn.close()
                raise
            status = exchange.response.status
            if status in (301, 302, 303, 307, 308):
                exchange.close()
                path = self.redirect(exchange)
                if exchange.response.status == 308:
                    self.path = path
                continue
            self.answered = path
            return exchange
        raise Diagnostic("MCP_REDIRECT_REFUSED")

    def check_status(self, exchange):
        response = exchange.response
        if response.status == 401:
            challenge = response.getheader("WWW-Authenticate") or ""
            exchange.close()
            raise Unauthorized(challenge)
        if (
            response.status == 400
            and self.modern
            and error_code(response) == HEADER_MISMATCH
        ):
            exchange.close()
            raise ModernRefusal("MCP_HTTP_ERROR", status=400)
        if response.status == 404 and self.session_id:
            exchange.close()
            raise Diagnostic("MCP_SESSION_EXPIRED")
        if response.status not in (200, 202, 204):
            exchange.close()
            raise Diagnostic("MCP_HTTP_ERROR", status=response.status)

    # JSON-RPC

    def message(self, method, params, id=None):
        if self.modern:
            params = {
                **params,
                "_meta": {
                    **params.get("_meta", {}),
                    VERSION_KEY: MODERN,
                    CAPABILITIES_KEY: {},
                },
            }
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if id is not None:
            message["id"] = id
        return message

    def refuse(self, request, deadline):
        """Answer a server request for sampling, elicitation or roots with
        an error. Best effort: the reply to our own request decides, and its
        `deadline` holds for this too."""
        try:
            conn = self.connect(min(deadline, self.until(5)))
            try:
                self.send(
                    conn,
                    "POST",
                    {
                        "jsonrpc": "2.0",
                        "id": request["id"],
                        "error": {"code": -32601, "message": "Method not found"},
                    },
                    self.call_header if self.call_header else self.header(),
                )
                self.open(conn)
            finally:
                conn.close()
        except Exception:
            pass

    def settle(self, exchange, id):
        """Read the answer to request `id`, handling what the server sends
        before it. Returns the result object."""
        try:
            self.check_status(exchange)
            interactions = 0
            for message in exchange.messages():
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise Diagnostic("MCP_INVALID_MESSAGE")
                if "method" in message and "id" in message:
                    interactions += 1
                    if interactions > INTERACTIONS:
                        raise Diagnostic("MCP_UNSUPPORTED_INTERACTION")
                    self.refuse(message, exchange.conn.deadline)
                    continue
                if "method" in message:
                    self.notification(message)
                    continue
                if message.get("id") != id:
                    continue
                if "error" in message or not isinstance(message.get("result"), dict):
                    raise Diagnostic("MCP_PROTOCOL_ERROR")
                result = message["result"]
                if self.modern and result.get("resultType", "complete") != "complete":
                    raise Diagnostic("MCP_UNSUPPORTED_INTERACTION")
                return result
            raise Diagnostic("MCP_TRANSPORT_LOST")
        finally:
            exchange.close()

    def notification(self, message):
        if message.get("method") == "notifications/tools/list_changed":
            self.tools = {}

    def request(self, method, params, *, retry=True):
        """One request outside a call: authorized, and refreshed once after
        a 401 when credentials allow it."""
        self.next_id += 1
        id = self.next_id
        message = self.message(method, params, id)
        versioned = getattr(self.auth, "header_with_version", None)
        if versioned is None:
            authorization, version = self.header(), None
        else:
            authorization, version = versioned()
        try:
            exchange = self.post(message, authorization=authorization)
            if method == "initialize":
                self.session_id = exchange.response.getheader("Mcp-Session-Id")
            return self.settle(exchange, id)
        except Unauthorized:
            if self.auth is None:
                raise
            if not retry:
                self.auth.required(version) if versioned else self.auth.required()
                raise Diagnostic("SIGN_IN_REQUIRED") from None
            refreshed = self.auth.refresh(version) if versioned else self.auth.refresh()
            if not refreshed:
                self.auth.required(version) if versioned else self.auth.required()
                raise Diagnostic("SIGN_IN_REQUIRED") from None
            return self.request(method, params, retry=False)

    def notify(self, method, params=None):
        exchange = self.post(
            self.message(method, params or {}), authorization=self.header()
        )
        try:
            self.check_status(exchange)
        finally:
            exchange.close()

    def negotiate(self):
        """Prefer the stateless revision; fall back to initialize."""
        self.modern = True
        try:
            result = self.request("server/discover", {})
            versions = result.get("supportedVersions")
            if isinstance(versions, list) and MODERN in versions:
                self.version = MODERN
                capabilities = result.get("capabilities")
                self.capabilities = capabilities if isinstance(capabilities, dict) else {}
                info = (result.get("_meta") or {}).get(SERVER_INFO_KEY)
                self.server_info = info if isinstance(info, dict) else {}
                return
        except Diagnostic as exc:
            # A server of an earlier revision refuses the request without a
            # session, or doesn't know the method. Anything else is final, as
            # is a refusal that only a current server gives.
            if isinstance(exc, ModernRefusal) or exc.data["code"] not in (
                "MCP_HTTP_ERROR",
                "MCP_PROTOCOL_ERROR",
                "MCP_INVALID_MESSAGE",
            ):
                self.modern = False
                raise
        self.modern = False
        result = self.request(
            "initialize",
            {
                "protocolVersion": LEGACY[0],
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        version = result.get("protocolVersion")
        capabilities = result.get("capabilities")
        if version not in LEGACY or not isinstance(capabilities, dict):
            raise Diagnostic("MCP_PROTOCOL_UNSUPPORTED")
        self.version = version
        self.capabilities = capabilities
        info = result.get("serverInfo")
        self.server_info = info if isinstance(info, dict) else {}
        self.notify("notifications/initialized")

    # Tools

    def enumerate(self):
        tools = {}
        names = set()
        size = 0
        cursors = set()
        cursor = None
        for _ in range(PAGES):
            result = self.request("tools/list", {"cursor": cursor} if cursor else {})
            page = result.get("tools")
            if not isinstance(page, list):
                raise Diagnostic("MCP_INVALID_TOOL_LIST")
            for item in page:
                try:
                    tool = check_tool(item)
                except Exception:
                    raise Diagnostic("MCP_INVALID_TOOL_LIST") from None
                if tool["name"] in names:
                    raise Diagnostic("MCP_INCONSISTENT_PAGINATION")
                names.add(tool["name"])
                size += len(canonical(tool))
                if size > LISTING_BYTES:
                    raise Diagnostic("MCP_TOOL_LIST_LIMIT")
                if self.modern:
                    try:
                        header_params(tool["inputSchema"])
                    except ValueError:
                        # The 2026-07-28 transport has clients leave it out.
                        logger.warning(
                            "Left out tool %s of %s: invalid x-mcp-header",
                            tool["name"],
                            self.parts.hostname,
                        )
                        continue
                tools[tool["name"]] = tool
            cursor = result.get("nextCursor")
            if not cursor:
                return tools
            if not isinstance(cursor, str) or cursor in cursors:
                raise Diagnostic("MCP_INCONSISTENT_PAGINATION")
            cursors.add(cursor)
        raise Diagnostic("MCP_TOOL_LIST_LIMIT")

    def list_tools(self):
        """Every page of the tool list, restarting once if pages repeat or
        disagree, because pagination has no consistency guarantee."""
        try:
            return self.enumerate()
        except Diagnostic as exc:
            if exc.data["code"] != "MCP_INCONSISTENT_PAGINATION":
                raise
            return self.enumerate()

    def subscribe(self):
        """Open a tool-list subscription when the server offers one. Without
        an acknowledgment that honors tool-list changes, the session
        re-lists before every call."""
        tools = self.capabilities.get("tools")
        if not self.modern or not isinstance(tools, dict) or not tools.get("listChanged"):
            return
        listener = Listener(self)
        listener.start()
        if listener.acknowledged.wait(min(ACKNOWLEDGE_SECONDS, self.timeout)) and (
            listener.honored
        ):
            self.listener = listener
        else:
            listener.close()

    def current(self):
        """Whether the last listing still holds: an acknowledged subscription
        is alive and reported no change since."""
        listener = self.listener
        return (
            bool(self.tools)
            and listener is not None
            and listener.alive
            and listener.changes == self.listed_changes
        )

    def prepare(self, expected, arguments=None):
        """Check the step's tools against the live list and the `arguments`
        of its call, by tool, against the live input schema, then get ready
        to send. Runs outside the workspace lock: it may list, check for a
        few seconds, refresh a token and open the connection the call will
        use."""
        if self.closed:
            raise Diagnostic("MCP_VERIFICATION_INVALIDATED")
        if not self.subscribed:
            self.subscribed = True
            self.subscribe()
        if not self.current():
            changes = self.listener.changes if self.listener else None
            self.tools = self.list_tools()
            self.listed_changes = changes
        for qualified, expected_hash in expected.items():
            name = qualified.partition(".")[2]
            tool = self.tools.get(name)
            if tool is None or fingerprint(tool) != expected_hash:
                raise Diagnostic("TOOL_CONTRACT_CHANGED", tool=qualified)
        self.expected = dict(expected)
        self.drop_call()
        # Before connecting, so the connection doesn't idle through a check.
        self.checked = {
            qualified: self.check_input(qualified, args)
            for qualified, args in (arguments or {}).items()
        }
        prepared_header = getattr(self.auth, "header_with_version", None)
        if prepared_header is None:
            self.call_header, self.call_version = self.header(), ...
        else:
            self.call_header, self.call_version = prepared_header()
        self.call = self.connect()

    def prepared_header(self):
        """The exact credential frozen for the prepared call."""
        if self.call is None or not self.call_header:
            raise Diagnostic("MCP_TOOL_NOT_VERIFIED")
        return self.call_header

    def drop_call(self):
        if self.call is not None:
            self.call.close()
            self.call = None

    def check_input(self, qualified, args):
        """Check `args` against the tool's live input schema. Returns their
        digest, by which `validate_call` knows them again."""
        schema = self.tools[qualified.partition(".")[2]]["inputSchema"]
        seconds = min(CHECK_SECONDS, self.deadline - time.monotonic())
        if seconds <= 0:
            raise Diagnostic("MCP_SESSION_DEADLINE")
        if (
            bounded_error(args, schema, schema_validator(schema), seconds)
            is not None
        ):
            raise Diagnostic("MCP_INVALID_ARGUMENT")
        if self.modern:
            # Refuses, before the send, a value that no header can carry.
            mirrored(schema, args)
        return digest(args)

    def validate_call(self, qualified, args):
        """Under the send lock: no network and no schema check, only that the
        listing still holds and `prepare` checked these arguments."""
        name = qualified.partition(".")[2]
        if (
            qualified not in self.expected
            or name not in self.tools
            or self.call is None
            or self.checked.get(qualified) != digest(args)
        ):
            raise Diagnostic("MCP_TOOL_NOT_VERIFIED")
        if self.listener is not None and not self.current():
            raise Diagnostic("MCP_VERIFICATION_INVALIDATED")
        if time.monotonic() >= self.deadline:
            raise Diagnostic("MCP_SESSION_DEADLINE")
        # The worker holds the workspace lock through the send. A disconnect
        # committed since prepare must invalidate even an already prepared header.
        self.validate_header(self.call_header, self.call_version)

    def send_call(self, qualified, args):
        """Begin sending on the prepared connection. A rejected header
        preflight is unsent; other send failures may leave the outcome unknown."""
        self.next_id += 1
        id = self.next_id
        conn, self.call = self.call, None
        message = self.message(
            "tools/call", {"name": qualified.partition(".")[2], "arguments": args}, id
        )
        # One deadline for sending the call and reading its reply.
        conn.deadline = self.until()
        try:
            self.send(conn, "POST", message, self.call_header, prepared_call=True,
                      version=self.call_version)
        except BaseException:
            conn.close()
            raise
        return conn, id

    def call_result(self, handle, qualified, contract=None):
        conn, id = handle
        try:
            exchange = self.open(conn)
        except BaseException:
            conn.close()
            raise
        if exchange.response.status in (301, 302, 303, 307, 308):
            # Following would send the call a second time.
            exchange.close()
            raise Diagnostic("MCP_REDIRECT_REFUSED")
        try:
            result = self.settle(exchange, id)
        except Unauthorized:
            raise Diagnostic("MCP_UNAUTHORIZED") from None
        return decode(result)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.drop_call()
        if self.listener is not None:
            self.listener.close()
        if self.session_id and not self.modern:
            try:
                conn = self.connect(self.until(min(self.timeout, 5)))
                try:
                    self.send(conn, "DELETE", None, self.header())
                    self.open(conn)
                finally:
                    conn.close()
            except Exception:
                pass


class Listener(threading.Thread):
    """A 2026-07-28 `subscriptions/listen` stream for tool-list changes."""

    def __init__(self, session):
        super().__init__(daemon=True)
        self.session = session
        self.acknowledged = threading.Event()
        self.honored = False
        self.alive = False
        self.changes = 0
        self.conn = None
        self.stopped = False
        session.next_id += 1
        self.id = session.next_id

    def run(self):
        session = self.session
        try:
            message = session.message(
                "subscriptions/listen",
                {"notifications": {"toolsListChanged": True}},
                self.id,
            )
            self.conn = session.connect()
            if self.stopped:  # `close` found no connection to end.
                return
            session.send(self.conn, "POST", message, session.header())
            # The stream stays open for as long as the session.
            self.conn.deadline = session.deadline
            exchange = session.open(self.conn)
            session.check_status(exchange)
            self.alive = True
            for item in exchange.messages():
                if self.stopped:
                    break
                if not isinstance(item, dict):
                    break
                params = item.get("params") if isinstance(item.get("params"), dict) else {}
                meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
                if meta.get(SUBSCRIPTION_KEY) != self.id and item.get("id") != self.id:
                    continue
                method = item.get("method")
                if method == "notifications/subscriptions/acknowledged":
                    honored = params.get("notifications")
                    self.honored = (
                        isinstance(honored, dict) and honored.get("toolsListChanged") is True
                    )
                    self.acknowledged.set()
                elif method == "notifications/tools/list_changed":
                    self.changes += 1
                elif "result" in item or "error" in item:
                    break
        except BaseException:
            pass
        finally:
            self.alive = False
            self.acknowledged.set()
            if self.conn is not None:
                self.conn.close()

    def close(self):
        self.stopped = True
        self.alive = False
        # Ends a read the thread is in, and the thread then closes.
        if self.conn is not None:
            self.conn.abort()


def parse_challenge(value):
    """The parameters of a Bearer WWW-Authenticate challenge."""
    if not isinstance(value, str) or not value.strip().lower().startswith("bearer"):
        return {}
    found = {}
    for key, quoted, bare in re.findall(
        r'([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))',
        value.strip()[6:],
    ):
        found[key.lower()] = quoted.replace('\\"', '"') if quoted else bare
    return found


def probe(url, *, timeout=DEFAULT_TIMEOUT):
    """Connect and list the tools without credentials. Returns `("oauth",
    challenge)` when the server answers either with `401`, else `("open",
    session)` with the session still open and its `tools` listed, or raises.
    A server may answer discovery and still require sign-in to list."""
    try:
        session = HTTPSession(url, None, timeout=timeout, lifetime=timeout * 4)
        try:
            session.tools = session.list_tools()
        except BaseException:
            session.close()
            raise
    except Unauthorized as exc:
        return "oauth", parse_challenge(exc.challenge)
    return "open", session


def fetch(method, url, *, server, form=None, body=None, headers=None, timeout=DEFAULT_TIMEOUT):
    """One request to an OAuth or metadata endpoint for the remote server at
    `server`, over within `timeout` seconds. Follows no redirect. Returns the
    status and the parsed JSON answer, or None for another content type."""
    parts = check_provider_url(url, server)
    conn = open_connection(parts, time.monotonic() + min(max(float(timeout), 1), 120))
    sent = {"Accept": "application/json", "User-Agent": USER_AGENT, **(headers or {})}
    data = None
    if form is not None:
        from urllib.parse import urlencode

        data = urlencode(form).encode()
        sent["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = canonical(body)
        sent["Content-Type"] = "application/json"
    try:
        conn.request(method, target(parts), data, sent)
        response = conn.getresponse()
        raw = response.read(MAX_BYTES + 1)
    except (OSError, http.client.HTTPException):
        raise Diagnostic("PROVIDER_UNAVAILABLE") from None
    finally:
        conn.close()
    if len(raw) > MAX_BYTES:
        raise Diagnostic("PAYLOAD_LIMIT")
    kind = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
    value = None
    if kind == "application/json" or kind.endswith("+json"):
        try:
            value = parse_json(raw) if raw else None
        except (ValueError, UnicodeError):
            value = None
    return response.status, value
