"""Browser refresh support enabled only by the development launcher."""

import hashlib
import json
import secrets


def enable_browser_reload(assets):
    """Add a refresh script and a version endpoint to this API instance."""
    version = secrets.token_hex(16)

    def asset(data, content_type):
        tag = '"' + hashlib.sha256(data).hexdigest()[:32] + '"'
        return data, content_type, tag

    index, content_type, _ = assets["index.html"]
    script = f'    <script type="module" src="dev-reload.js?v={version}"></script>\n'.encode()
    assets["index.html"] = asset(index.replace(b"  </head>", script + b"  </head>"), content_type)
    source = """const version = new URL(import.meta.url).searchParams.get("v");
const marker = "__orcheo_dev";
async function checkVersion() {
  try {
    const response = await fetch(new URL("./dev-version.json", import.meta.url), { cache: "no-store" });
    if (response.ok) {
      const current = (await response.json()).version;
      const url = new URL(location.href);
      if (current !== version && url.searchParams.get(marker) !== current) {
        // Bust the document cache and reload at most once for this version.
        url.searchParams.set(marker, current);
        location.replace(url.href);
        return;
      }
      if (current === version && url.searchParams.has(marker)) {
        url.searchParams.delete(marker);
        history.replaceState(history.state, "", url.href);
      }
    }
  } catch {
    // The API may be restarting. Check again when it is available.
  }
  setTimeout(checkVersion, 1000);
}
setTimeout(checkVersion, 1000);
"""
    assets["dev-reload.js"] = asset(source.encode(), "text/javascript; charset=utf-8")
    assets["dev-version.json"] = asset(json.dumps({"version": version}).encode(), "application/json")
