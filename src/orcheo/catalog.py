"""Immutable public tool manifests and catalog resolution."""

from importlib.resources import files
import re

from .core import Diagnostic, digest, parse_json, conflict


class Catalog:
    def __init__(self, manifests=None, recommended=None):
        if manifests is None:
            manifests = [
                parse_json(p.read_bytes())
                for p in files("orcheo").joinpath("manifests").iterdir()
                if p.name.endswith(".json") and not p.name.startswith(".")
            ]
        self.manifests = {}
        for manifest in manifests:
            self.register(manifest)
        self.recommended = recommended or {}
        # Keep the older GitHub manifest available to published locks.
        if ("github", "1.1.0") in self.manifests:
            self.recommended.setdefault("github", "1.1.0")
        for package, version in self.manifests:
            self.recommended.setdefault(package, version)

    def register(self, manifest):
        key = (manifest["package"], manifest["version"])
        old = self.manifests.get(key)
        if old is not None and old != manifest:
            raise conflict("IMMUTABLE_PACKAGE")
        self.manifests[key] = manifest

    def resolve(self, qualified, version=None):
        package, _, name = qualified.partition(".")
        version = version or self.recommended.get(package)
        manifest = self.manifests.get((package, version))
        if not manifest or name not in manifest["tools"]:
            raise Diagnostic("UNKNOWN_TOOL", tool=qualified, packageVersion=version)
        return manifest, manifest["tools"][name]

    def show(self, qualified, version=None):
        manifest, definition = self.resolve(qualified, version)
        return {
            "tool": qualified,
            "version": manifest["version"],
            "manifestDigest": digest(manifest),
            **definition,
        }

    def search(self, query, limit=20):
        terms = re.findall(r"[a-z0-9]+", query.casefold())
        matches = []
        for (package, version), manifest in sorted(self.manifests.items()):
            if self.recommended.get(package) != version:
                continue
            for name, tool in sorted(manifest["tools"].items()):
                qualified = f"{package}.{name}"
                haystack = f"{qualified} {tool['summary']}".casefold()
                if all(term in haystack for term in terms):
                    match = {
                        "tool": qualified,
                        "version": version,
                        "summary": tool["summary"],
                        "effect": tool["effect"],
                    }
                    if manifest.get("kind") == "remote":
                        # Select it without a version: a lock pins the
                        # listing it was resolved from.
                        match["remote"] = True
                    matches.append(match)
        return matches[:limit]
