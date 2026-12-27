"""Published browser pins survive changes to product wording."""

from orcheo.core import digest, source_digest
from orcheo.catalog import Catalog
from orcheo.compiler import compile_locked, compile_source
from example_catalog import example_catalog


# Digest of browser 1.1.0 before the workflow terminology change.
LEGACY_DIGEST = "e621f9d2326c09dc98b45209ed9b70a57cdd8c78ed05ef8a1cc8cf0f66215aff"

SOURCE = '''from orcheo import END, START, Input, StateGraph, state, tool
run = tool("browser.run_script", version="1.1.0", connection="browser")
graph = StateGraph(inputs={"site": Input(str)})
graph.add_node("read", run(urls=[state.site], script="() => 1"))
graph.add_edge(START, "read")
graph.add_edge("read", END)
workflow = graph.compile(name="browser-example", output={"pages": state.read.pages})
'''


def test_example_browser_manifest_matches_bundled_pins():
    bundled = Catalog()
    example = example_catalog()
    bundled_manifest, _ = bundled.resolve("browser.run_script", "1.1.0")
    example_manifest, _ = example.resolve("browser.run_script", "1.1.0")
    assert example_manifest == bundled_manifest
    assert digest(example_manifest) == digest(bundled_manifest) == LEGACY_DIGEST
    assert compile_source(SOURCE, catalog=example).digest == compile_source(
        SOURCE, catalog=bundled
    ).digest


def test_existing_browser_pin_survives_workflow_wording():
    catalog = Catalog()
    manifest, contract = catalog.resolve("browser.run_script", "1.1.0")
    assert digest(manifest) == LEGACY_DIGEST
    assert "literal in the recipe;" in contract["summary"]
    pin = {
        "version": "1.1.0", "manifestDigest": LEGACY_DIGEST,
        "connection": "browser", "connectionId": "builtin_browser",
        "policyVersion": "2", "contractFingerprint": contract["upstreamFingerprint"],
    }
    compiled = compile_source(SOURCE, resolve_pin=lambda step, selector: pin)
    lock = {
        "version": 1, "kind": "published", "recipe": compiled.recipe,
        "sourceDigest": source_digest(SOURCE), "plan": compiled.plan,
        "planDigest": compiled.digest, "manifests": compiled.manifests,
    }
    # An edit forces compilation against the old lock rather than the fast path.
    edited = SOURCE.replace("() => 1", "() => 2")
    assert compile_locked(edited, "workflow.py", lock).plan["steps"]["read"]["pin"] == pin
    # Service resolution uses the current catalog when retaining a prior pin.
    retained = compile_source(edited, catalog=catalog, resolve_pin=lambda step, selector: pin)
    assert retained.plan["steps"]["read"]["pin"] == pin
    assert "literal in the workflow;" in catalog.show("browser.run_script")["summary"]
    assert catalog.search("browser workflow")[0]["summary"] == catalog.show("browser.run_script")["summary"]
    assert catalog.show("browser.run_script")["manifestDigest"] == LEGACY_DIGEST
