"""Immutable public tool manifests and catalog resolution."""

from importlib.resources import files
import re

from .core import Diagnostic, digest, parse_json, conflict


def display_summary(package, version, name, summary):
    # Keep the published manifest unchanged: its full content is pinned.
    if (package, version, name) == ("browser", "1.1.0", "run_script"):
        return summary.replace("literal in the recipe;", "literal in the workflow;")
    return summary


class Catalog:
    def __init__(self, manifests=None, recommended=None):
        if manifests is None:
            manifests = [
                parse_json(p.read_bytes())
                for p in files("orcheo").joinpath("manifests").iterdir()
                if p.name.endswith(".json") and not p.name.startswith(".")
            ]
        self.manifests = {}
        self.by_digest = {}
        self.hidden_builtin_packages = set()
        self.bindings = {}
        self.local_variants = {}
        self.remote_bindings = {}
        for manifest in manifests:
            self.add_variant(manifest)
        self.recommended = recommended or {}
        for package, version in self.manifests:
            self.recommended.setdefault(package, version)

    @classmethod
    def from_snapshot(cls, snapshot):
        catalog = cls(snapshot["manifests"], snapshot["recommended"])
        catalog.hidden_builtin_packages.update(snapshot.get("hiddenBuiltinPackages", ()))
        catalog.bindings.update(snapshot.get("bindings", {}))
        catalog.local_variants.update(snapshot.get("localVariants", {}))
        return catalog

    def resolve_selector(self, selector):
        """Resolve an offline selector using the same alias contract as the service."""
        tool = selector["tool"]
        package = tool.partition(".")[0]
        alias = selector.get("connection", package)
        binding = self.bindings.get(alias)
        if binding is None:
            return self.resolve(tool, selector.get("version"))
        if binding["package"] != package:
            raise Diagnostic("TOOL_NOT_PERMITTED")
        version = selector.get("version")
        if binding["kind"] == "builtin":
            version = version or binding["version"]
            return self.resolve(tool, version)
        if binding["kind"] == "remote":
            return self.resolve(tool, manifest_digest=binding.get("digest"))
        version = version or binding.get("version")
        selector_digest = self.local_variants.get(package, {}).get(version)
        return self.resolve(tool, version, selector_digest)

    def add_variant(self, manifest):
        """Keep historical manifests addressable by digest when versions collide."""
        key = (manifest["package"], manifest["version"])
        self.manifests.setdefault(key, manifest)
        self.by_digest[digest(manifest)] = manifest

    def register(self, manifest):
        key = (manifest["package"], manifest["version"])
        old = self.manifests.get(key)
        if old is not None and old != manifest:
            raise conflict("IMMUTABLE_PACKAGE")
        self.manifests[key] = manifest
        self.by_digest[digest(manifest)] = manifest

    def resolve(self, qualified, version=None, manifest_digest=None):
        package, _, name = qualified.partition(".")
        if manifest_digest:
            manifest = self.by_digest.get(manifest_digest)
            if version is None and manifest:
                version = manifest["version"]
        else:
            version = version or self.recommended.get(package)
            manifest = self.manifests.get((package, version))
        if manifest and (manifest["package"], manifest["version"]) != (package, version):
            manifest = None
        if not manifest or name not in manifest["tools"]:
            raise Diagnostic("UNKNOWN_TOOL", tool=qualified, packageVersion=version)
        return manifest, manifest["tools"][name]

    def show(self, qualified, version=None, manifest_digest=None):
        manifest, definition = self.resolve(qualified, version, manifest_digest)
        return {
            "tool": qualified,
            "version": manifest["version"],
            "manifestDigest": digest(manifest),
            **definition,
            "summary": display_summary(manifest["package"], manifest["version"],
                                       qualified.partition(".")[2], definition["summary"]),
        }

    def search(self, query, limit=20):
        terms = re.findall(r"[a-z0-9]+", query.casefold())
        matches = []
        # Keep the recommended contract first. The filesystem and inference
        # packages also expose historical local contracts by digest. Browser
        # discovery follows the current alias owner instead.
        candidates = [m for (p, v), m in sorted(self.manifests.items())
                      if self.recommended.get(p) == v
                      and (p not in self.hidden_builtin_packages or m.get("kind") == "remote")]
        seen = {digest(m) for m in candidates}
        for owner in self.bindings.values():
            if owner["kind"] != "local":
                continue
            key = self.local_variants.get(owner["package"], {}).get(owner.get("version"))
            if key and key not in seen:
                candidates.append(self.by_digest[key])
                seen.add(key)
        for key, manifest in sorted(self.by_digest.items()):
            if (key not in seen and manifest["package"] in ("filesystem", "inference")
                    and manifest["package"] not in self.hidden_builtin_packages
                    and manifest.get("kind") != "remote"):
                candidates.append(manifest)
                seen.add(key)
        for manifest in candidates:
            package, version = manifest["package"], manifest["version"]
            owner = self.bindings.get(package)
            if owner and owner["kind"] == "local":
                selected = self.local_variants.get(owner["package"], {}).get(owner.get("version"))
                if digest(manifest) != selected:
                    continue
            for name, tool in sorted(manifest["tools"].items()):
                qualified = f"{package}.{name}"
                summary = display_summary(package, version, name, tool["summary"])
                haystack = f"{qualified} {tool['summary']} {summary}".casefold()
                if all(term in haystack for term in terms):
                    match = {
                        "tool": qualified,
                        "version": version,
                        "manifestDigest": digest(manifest),
                        "summary": summary,
                        "effect": tool["effect"],
                    }
                    if manifest.get("kind") == "remote":
                        # Select it without a version: a lock pins the
                        # listing it was resolved from.
                        match["remote"] = True
                    for alias, binding in self.bindings.items():
                        if (binding["kind"] == "local" and binding["package"] == package
                                and self.local_variants.get(package, {}).get(binding.get("version")) == digest(manifest)
                                and alias != package):
                            match["connection"] = alias
                            break
                    matches.append(match)
        return matches[:limit]
