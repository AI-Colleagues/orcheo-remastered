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
    script = b'    <script type="module" src="dev-reload.js"></script>\n'
    assets["index.html"] = asset(index.replace(b"  </head>", script + b"  </head>"), content_type)
    source = "const version = " + json.dumps(version) + """;
async function checkVersion() {
  try {
    const response = await fetch(new URL("./dev-version.json", import.meta.url), { cache: "no-store" });
    if (response.ok && (await response.json()).version !== version) {
      location.reload();
      return;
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
