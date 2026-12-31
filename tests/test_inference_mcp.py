"""Synthetic inference contracts. No credentials or external requests are used."""

import io
import json
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest
from jsonschema import Draft202012Validator

from orcheo import inference_mcp as inf
from orcheo import cli, compatibility
from orcheo.catalog import Catalog
from orcheo.core import Diagnostic
from orcheo.mcp import StdioSession, build_digest, launch

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "image": {"type": ["string", "null"]},
    },
    "required": ["title", "image"],
    "additionalProperties": False,
}


def labels(*names):
    return [{"label": name, "description": "Description of " + name} for name in names]


def response(value, *, status="completed"):
    return {"status": status, "output": [
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]}
    ]}


class FakeAPI:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def post(self, endpoint, body):
        self.calls.append((endpoint, body))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


def engine(api, *, provider="decisions", fallback="none", fixture=False):
    return inf.Inference(api, provider=provider, model="decision-model",
                         responses_model="response-model", fallback=fallback, fixture=fixture)


def score_answers(values, start=0):
    return {"answers": [
        {"type": "score", "name": str(start + i), "score": value}
        for i, value in enumerate(values)
    ]}


def test_overlap_threshold_ties_and_limit():
    api = FakeAPI([score_answers([4, 3, 3, 1])])
    result = engine(api).call("classify", {
        "text": "synthetic event", "labels": labels("music", "art", "food", "business"),
        "threshold": 0.75, "minSelections": 1, "maxSelections": 2,
    })
    assert result == {
        "provider": "decisions",
        "selections": [{"label": "music", "score": 1}, {"label": "art", "score": .75}],
        "scores": [{"label": "music", "score": 1}, {"label": "art", "score": .75},
                   {"label": "food", "score": .75}, {"label": "business", "score": .25}],
    }
    endpoint, body = api.calls[0]
    assert endpoint == "decisions" and body["model"] == "decision-model"
    assert body["input"] == "synthetic event"
    assert [q["name"] for q in body["questions"]] == ["0", "1", "2", "3"]
    assert all(q["type"] == "score" and q["levels"] == inf.LEVELS for q in body["questions"])
    assert "Description of music" in body["questions"][0]["instructions"]


@pytest.mark.parametrize(("minimum", "expected"), [(0, []), (1, ["second"]), (2, ["second", "first"])])
def test_below_threshold_minimum_and_fallback(minimum, expected):
    api = FakeAPI([score_answers([0, 1])])
    result = engine(api).call("classify", {
        "text": "sample", "labels": labels("first", "second"),
        "threshold": 1, "minSelections": minimum, "maxSelections": 2,
    })
    assert [item["label"] for item in result["selections"]] == expected


def test_decisions_batch_order_and_default_five():
    names = [f"label-{i}" for i in range(35)]
    api = FakeAPI([score_answers([2] * 32), score_answers([2] * 3, 32)])
    result = engine(api).call("classify", {"text": "sample", "labels": labels(*names)})
    assert len(result["selections"]) == 5
    assert [s["label"] for s in result["scores"]] == names
    assert [len(body["questions"]) for _, body in api.calls] == [32, 3]


@pytest.mark.parametrize("arguments", [
    {"text": "x", "labels": []},
    {"text": "x", "labels": labels("same", "same")},
    {"text": "x", "labels": [{"label": "x"}]},
    {"text": "x", "labels": labels("x"), "minSelections": 2},
    {"text": "x", "labels": labels("x"), "minSelections": 1, "maxSelections": 0},
    {"text": "x", "labels": labels("x"), "minSelections": 1.5},
    {"text": "x", "labels": labels("x"), "threshold": 1.1},
])
def test_invalid_classification_never_calls_provider(arguments):
    api = FakeAPI([])
    with pytest.raises(inf.InferenceError, match="INVALID_ARGUMENTS"):
        engine(api).call("classify", arguments)
    assert not api.calls


def test_integral_float_selection_limits_are_normalized():
    api = FakeAPI([score_answers([4, 3])])
    result = engine(api).call("classify", {
        "text": "sample", "labels": labels("a", "b"),
        "minSelections": 1.0, "maxSelections": 2.0,
    })
    assert len(result["selections"]) == 2
    assert len(api.calls) == 1


def test_explicit_responses_fallback_matches_rubric_and_is_tool_free():
    api = FakeAPI([inf.InferenceError("PROVIDER_UNAVAILABLE"), response({"scores": [4, 2, 0]})])
    result = engine(api, fallback="responses").call("classify", {
        "text": "sample", "labels": labels("a", "b", "c"), "threshold": .5,
    })
    assert result["provider"] == "responses"
    assert [s["score"] for s in result["scores"]] == [1, .5, 0]
    assert [s["label"] for s in result["selections"]] == ["a", "b"]
    endpoint, body = api.calls[1]
    assert endpoint == "responses" and body["model"] == "response-model"
    assert body["tools"] == [] and body["store"] is False
    assert body["text"]["format"]["strict"] is True
    assert json.loads(body["input"][1]["content"])["labels"] == labels("a", "b", "c")


@pytest.mark.parametrize("code", [
    "PROVIDER_REFUSAL", "PROVIDER_REQUEST_FAILED", "PROVIDER_RESPONSE_INVALID",
])
def test_failures_do_not_fall_back(code):
    api = FakeAPI([inf.InferenceError(code)])
    with pytest.raises(inf.InferenceError, match=code):
        engine(api, fallback="responses").call("classify", {"text": "sample", "labels": labels("x")})
    assert len(api.calls) == 1


@pytest.mark.parametrize("bad", [
    {"answers": []}, {"answers": [{"type": "score", "name": "other", "score": 2}]},
    {"answers": [{"type": "score", "name": "0", "score": 5}]},
    {"answers": [{"type": "score", "name": "0", "score": True}]},
    {"answers": [{"type": "refusal", "name": "0"}]},
])
def test_invalid_decisions_and_refusal(bad):
    with pytest.raises(inf.InferenceError):
        engine(FakeAPI([bad])).call("classify", {"text": "sample", "labels": labels("x")})


@pytest.mark.parametrize("scores", [[], [5], [-1]])
def test_responses_provider_checks_count_and_range(scores):
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        engine(FakeAPI([response({"scores": scores})]), provider="responses").call(
            "classify", {"text": "sample", "labels": labels("x")})


def test_fractional_scores_are_normalized_in_both_providers():
    args = {"text": "sample", "labels": labels("x"), "threshold": .6}
    decisions = engine(FakeAPI([score_answers([2.5])])).call("classify", args)
    responses = engine(FakeAPI([response({"scores": [2.5]})]), provider="responses").call(
        "classify", args)
    assert decisions["selections"] == responses["selections"] == [{"label": "x", "score": .625}]


def test_extraction_preserves_source_url_and_disables_tools():
    url = "https://example.org/image.jpg?size=large"
    api = FakeAPI([response({"title": "Synthetic", "image": url})])
    result = engine(api).call("extract_structured_data", {
        "text": f"Synthetic {url}", "schema": SCHEMA,
    })
    assert result["data"]["image"] == url
    endpoint, body = api.calls[0]
    assert endpoint == "responses" and body["tools"] == [] and body["store"] is False
    assert body["text"]["format"]["schema"] == SCHEMA


@pytest.mark.parametrize("value", [
    "https://example.org/a_(b).png?size=large",
    "See https://example.org/a_(b).png?size=large.",
    "![image](https://example.org/a_(b).png?size=large)",
    "<https://example.org/a_(b).png?size=large>",
    {"nested": ["https://[::1]/image.png", "![x](https://example.org/other)"]},
])
def test_extraction_accepts_urls_in_source_including_embedded(value):
    source = ("Image [link](https://example.org/a_(b).png?size=large). "
              "Other <https://[::1]/image.png> and https://example.org/other, done.")
    inf.check_source_urls(value, source)


@pytest.mark.parametrize("value", [
    "https://invented.example/a.png",
    "![image](https://invented.example/a.png)",
    "Read https://example.org/original and https://invented.example/a.png.",
    {"nested": ["![image](https://invented.example/a.png)"]},
    {"https://invented.example/a.png": "value"},
    "https://example.org/original?changed=1",
    "https://example.org/orig",
])
def test_extraction_rejects_urls_absent_from_source(value):
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        inf.check_source_urls(value, "Original https://example.org/original.")


@pytest.mark.parametrize("url", [
    "https://example.org/image?name=O'Reilly",
    "https://example.org/O'Reilly/image.png",
])
@pytest.mark.parametrize("wrap", ["{}", "'{}'", '"{}"', "[image]({})", "<{}>", "`{}`"])
def test_extraction_preserves_apostrophes_in_urls(url, wrap):
    inf.check_source_urls({"image": url}, f"See {wrap.format(url)}.")
    inf.check_source_urls(wrap.format(url), url)


@pytest.mark.parametrize("value", [
    "https://example.org/image?name=O'Reilly",
    "![image](https://example.org/image?name=O'Reilly)",
    "'https://example.org/image?name=O'Reilly'",
    "https://example.org/image?name=O'",
])
def test_extraction_rejects_apostrophe_url_extensions(value):
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        inf.check_source_urls(value, "Original https://example.org/image?name=O.")


def test_extraction_rejects_changed_apostrophe_url():
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        inf.check_source_urls("https://example.org/image?name=O", "https://example.org/image?name=O'Reilly")


@pytest.mark.parametrize("punctuation", ["!", "?", ".", ";", ":", ",", "!?"])
@pytest.mark.parametrize("wrap", ["[image]({})", "[image]( {} )", "<{}>", '"{}"', "'{}'", "`{}`", "{}"])
def test_extraction_preserves_punctuation_at_explicit_url_boundaries(punctuation, wrap):
    base = "https://example.org/a.png?key=one"
    url = base + punctuation
    source = wrap.format(url)
    inf.check_source_urls({"image": url}, source)
    inf.check_source_urls({"image": source}, url)
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        inf.check_source_urls({"image": base}, source)
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        inf.check_source_urls({"image": source}, base)


def test_extraction_preserves_markdown_url_punctuation_before_title():
    url = "https://example.org/a_(b).png?key=one!"
    source = f'[image]( {url} "title")'
    inf.check_source_urls(url, source)
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        inf.check_source_urls(url[:-1], source)


def test_extraction_rejects_invented_markdown_url_without_fetching():
    api = FakeAPI([response({"title": "![image](https://invented.example/a.png)", "image": None})])
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        engine(api).call("extract_structured_data", {
            "text": "Original https://example.org/original.", "schema": SCHEMA,
        })
    assert [endpoint for endpoint, _ in api.calls] == ["responses"]


@pytest.mark.parametrize(("reply", "code"), [
    ({"status": "incomplete", "output": []}, "PROVIDER_RESPONSE_INCOMPLETE"),
    ({"status": "completed"}, "PROVIDER_RESPONSE_INVALID"),
    ({"status": "completed", "output": [{"type": "message", "content": [
        {"type": "refusal", "refusal": "PRIVATE_SOURCE"}]}]}, "PROVIDER_REFUSAL"),
    (response({"title": 7, "image": None}), "PROVIDER_RESPONSE_INVALID"),
    (response({"title": "Synthetic", "image": "https://invented.example/a"}), "PROVIDER_RESPONSE_INVALID"),
])
def test_extraction_invalid_responses_are_safe(reply, code):
    with pytest.raises(inf.InferenceError, match=code) as exc:
        engine(FakeAPI([reply])).call("extract_structured_data", {"text": "PRIVATE_SOURCE", "schema": SCHEMA})
    assert "PRIVATE_SOURCE" not in str(exc.value)


@pytest.mark.parametrize("schema", [
    {"type": "object"},
    {"type": "object", "properties": {}, "required": [], "additionalProperties": True},
    {"type": "object", "properties": {"x": {"$ref": "https://example.org/schema"}},
     "required": ["x"], "additionalProperties": False},
    {"type": "object", "properties": {"x": {"type": "string", "pattern": ".*"}},
     "required": ["x"], "additionalProperties": False},
    {"type": "object", "properties": {"x": {"type": "string"}},
     "required": [], "additionalProperties": False},
    {**SCHEMA, "anyOf": [SCHEMA]},
])
def test_unsupported_schema_rejected_before_provider(schema):
    api = FakeAPI([])
    with pytest.raises(inf.InferenceError, match="INVALID_SCHEMA"):
        engine(api).call("extract_structured_data", {"text": "sample", "schema": schema})
    assert not api.calls


def test_nested_anyof_is_supported():
    schema = {
        "type": "object", "properties": {"value": {"anyOf": [
            {"type": "string"}, {"type": "null"},
        ]}}, "required": ["value"], "additionalProperties": False,
    }
    api = FakeAPI([response({"value": None})])
    assert engine(api).call("extract_structured_data", {
        "text": "sample", "schema": schema,
    }) == {"data": {"value": None}}
    assert api.calls[0][1]["text"]["format"]["schema"] == schema


class MockOpener:
    def __init__(self, reply):
        self.reply = reply
        self.request = None

    def open(self, request, timeout):
        self.request = request
        if isinstance(self.reply, Exception):
            raise self.reply
        return io.BytesIO(self.reply)


def test_http_request_contract_and_sanitized_errors():
    api = inf.OpenAI("synthetic-key")
    opener = MockOpener(b'{"answers":[]}')
    api.opener = opener
    assert api.post("decisions", {"input": "PRIVATE_SOURCE"}) == {"answers": []}
    assert opener.request.full_url == "https://api.openai.com/v1/decisions"
    assert opener.request.get_header("Authorization") == "Bearer synthetic-key"
    assert json.loads(opener.request.data)["input"] == "PRIVATE_SOURCE"
    for failure, code in [
        (HTTPError("https://example.org", 404, "PRIVATE_SOURCE", {}, io.BytesIO(b"PRIVATE_SOURCE")),
         "PROVIDER_UNAVAILABLE"),
        (HTTPError("https://example.org", 429, "PRIVATE_SOURCE", {}, io.BytesIO(b"PRIVATE_SOURCE")),
         "PROVIDER_REQUEST_FAILED"),
        (URLError("PRIVATE_SOURCE"), "PROVIDER_REQUEST_FAILED"),
    ]:
        api.opener = MockOpener(failure)
        with pytest.raises(inf.InferenceError, match=code) as exc:
            api.post("decisions", {})
        assert "PRIVATE_SOURCE" not in str(exc.value)
        assert "synthetic-key" not in str(exc.value)


def test_stdio_fixture_and_manifest_contract():
    command = [sys.executable, "-I", "-m", "orcheo.inference_mcp", "--fixture"]
    session = StdioSession(command, {"PATH": "/usr/bin:/bin"}, timeout=20)
    try:
        manifest = inf.manifest()
        Catalog([manifest])
        expected = {"inference." + name: contract["upstreamFingerprint"]
                    for name, contract in manifest["tools"].items()}
        session.prepare(expected)
        contract = manifest["tools"]["classify"]
        args = {"text": "Music conference", "labels": labels("music", "business"),
                "minSelections": 1.0, "maxSelections": 2.0}
        request = session.begin_call("inference.classify", args)
        result = session.call_result(request, "inference.classify", contract, args=args)
        Draft202012Validator(contract["result"]).validate(result)
        assert result["selections"] == [{"label": "music", "score": 1}]
        contract = manifest["tools"]["extract_structured_data"]
        args = {"text": "sample", "schema": SCHEMA}
        request = session.begin_call("inference.extract_structured_data", args)
        result = session.call_result(request, "inference.extract_structured_data", contract, args=args)
        assert result == {"data": {"title": "", "image": ""}}
    finally:
        session.close()


def test_offline_profile_never_receives_network_or_credentials(tmp_path, monkeypatch):
    profile_file = Path(__file__).parents[1] / "deploy/inference-profile.example.toml"
    profile = tomllib.loads(profile_file.read_text())["profiles"]["inference"]
    profile.update({"artifacts": [str(profile_file)], "command": [sys.executable],
                    "offlineTestCommand": [sys.executable, "--fixture"]})
    monkeypatch.setattr("orcheo.mcp.os.uname", lambda: SimpleNamespace(sysname="Linux"))
    monkeypatch.setenv("SYNTHETIC_KEY", "synthetic-key")
    binding = {"package": "inference", "build": build_digest(profile), "_resolvedSecret": "synthetic-key"}
    command, env = launch(profile, binding, testing=True)
    assert "--share-net" not in command and "OPENAI_API_KEY" not in env
    assert command[-2:] == [sys.executable, "--fixture"]
    command, env = launch(profile, binding)
    assert "--share-net" in command and env["OPENAI_API_KEY"] == "synthetic-key"
    command, env = launch(profile, binding, testing=True, production_inspection=True)
    assert command[-1] == sys.executable
    assert "--share-net" not in command and "OPENAI_API_KEY" not in env


@pytest.mark.parametrize("production", ["matching", "drifted", "broken"])
def test_discovery_and_contract_check_verify_production_server(tmp_path, monkeypatch, production):
    profile_file = Path(__file__).parents[1] / "deploy/inference-profile.example.toml"
    profile = tomllib.loads(profile_file.read_text())["profiles"]["inference"]
    base = [sys.executable, "-I", "-m", "orcheo.inference_mcp"]
    command = base
    if production == "drifted":
        command = [sys.executable, "-I", "-c",
                   "from orcheo import inference_mcp as m; "
                   "m.TOOLS[0]['inputSchema']['title'] = 'different'; m.main()"]
    elif production == "broken":
        command = [sys.executable, "-I", "-c", "raise SystemExit(1)"]
    profile.update({"synthetic": True, "artifacts": [str(profile_file)],
                    "command": command, "offlineTestCommand": base + ["--fixture"]})
    config = tmp_path / "profiles.json"
    config.write_text(json.dumps({"profiles": {"inference": profile}}))
    monkeypatch.setenv("ORCHEO_PROFILES", str(config))
    binding = {"package": "inference", "profile": "inference", "build": build_digest(profile)}
    contract = inf.manifest()["tools"]["classify"]
    step = {"tool": "inference.classify", "pin": {"contractFingerprint": contract["upstreamFingerprint"]}}
    service = SimpleNamespace(profiles={"inference": profile})
    passed = compatibility.check_contract(service, binding, step, contract, synthetic=True)
    assert passed == (production == "matching")
    args = SimpleNamespace(command="servers", operation="discover", profile="inference", synthetic=True)
    if production == "matching":
        result, _, code = cli.command(args)
        assert code == 0 and {tool["name"] for tool in result["tools"]} == set(inf.BY_NAME)
    else:
        with pytest.raises(Diagnostic):
            cli.command(args)


def test_unexpected_provider_tool_output_is_rejected():
    reply = {"status": "completed", "output": [
        {"type": "function_call", "name": "unexpected"},
        {"type": "message", "content": [{"type": "output_text", "text": '{"title":"x","image":null}'}]},
    ]}
    with pytest.raises(inf.InferenceError, match="PROVIDER_RESPONSE_INVALID"):
        engine(FakeAPI([reply])).call("extract_structured_data", {"text": "sample", "schema": SCHEMA})


def test_mcp_never_echoes_unexpected_exceptions():
    class Broken:
        def call(self, name, args):
            raise RuntimeError("PRIVATE_SOURCE")

    reply = inf.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "classify", "arguments": {"text": "PRIVATE_SOURCE"}}}, Broken())
    assert reply["result"]["isError"]
    assert reply["result"]["content"][0]["text"] == "INFERENCE_INTERNAL_ERROR"
    assert "PRIVATE_SOURCE" not in json.dumps(reply)
