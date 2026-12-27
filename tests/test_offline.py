import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fixture_assertions import assert_fixtures_pass, run_fixtures

from orcheo.catalog import Catalog
from orcheo.compiler import compile_source as _compile_source
from orcheo.core import Diagnostic, read_json
from example_catalog import example_catalog

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "project/examples/release.py"
SOURCE = EXAMPLE.read_text()
FIXTURES = {
    file.name: read_json(file) for file in EXAMPLE.with_name("fixtures").glob("*.json")
}


def compile_source(source, filename="recipe.py", catalog=None):
    return _compile_source(source, filename, catalog if catalog is not None else example_catalog())


def cli(*args):
    result = subprocess.run(
        [sys.executable, "-m", "orcheo.cli", *map(str, args), "--json"],
        capture_output=True,
        env={**os.environ, "ORCHEO_CATALOG": str(ROOT / "project/examples/github-catalog.json")},
        check=False,
    )
    return result.returncode, json.loads(result.stdout)


@pytest.mark.parametrize("filename", ["recipe.py", "my-workflow.py"])
def test_cli_diagnostics_preserve_the_supplied_filename(tmp_path, filename):
    path = tmp_path / filename
    path.write_text("workflow = (")
    code, response = cli("validate", path)
    assert code == 2
    [diagnostic] = response["diagnostics"]
    assert diagnostic["code"] == "SYNTAX_ERROR"
    assert diagnostic["source"]["file"] == str(path)


@pytest.mark.parametrize("attempt", range(10))
def test_documented_editing_exercise(tmp_path, attempt):
    assert (
        cli("nodes", "search", "release")[1]["data"][0]["tool"]
        == "github_oauth.get_latest_release"
    )
    assert cli("nodes", "show", "filesystem.write_file")[1]["data"]["effect"] == "write"
    path = tmp_path / "recipe.py"
    path.write_text(
        SOURCE.replace("content=state.fetch.body", "contents=state.fetch.body")
    )
    code, response = cli("validate", path)
    assert code == 2
    diagnostic = response["diagnostics"][0]
    assert diagnostic["code"] == "UNKNOWN_ARGUMENT" and diagnostic["step"] == "save"
    assert diagnostic["source"]["column"] == 62
    assert diagnostic["repairCommands"] == [
        ["orcheo", "nodes", "search", "filesystem.write_file", "--json"],
        ["orcheo", "nodes", "show", "filesystem.write_file", "--json"],
    ]
    path.write_text(SOURCE.replace("/exports/latest.md", "/exports/release.md"))
    code, response = cli("preview", path)
    assert code == 0
    assert (
        response["data"]["plan"]["steps"]["save"]["args"]["path"]
        == "/exports/release.md"
    )
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    for name in FIXTURES:
        text = (EXAMPLE.with_name("fixtures") / name).read_text()
        (fixtures / name).write_text(
            text.replace("/exports/latest.md", "/exports/release.md")
        )
    assert cli("test", path, "--fixture", fixtures)[0] == 0
    assert cli("test", path, "--fixture", EXAMPLE.with_name("fixtures"))[0] == 2
    path.write_text(path.read_text().replace('connection="docs"', 'connection="other"'))
    assert cli("test", path, "--fixture", fixtures)[0] == 2


def test_registration_order_and_comments_do_not_change_digest():
    lines = SOURCE.splitlines()
    indices = [
        index for index, line in enumerate(lines) if line.startswith("graph.add_node")
    ]
    lines[indices[0]], lines[indices[1]] = lines[indices[1]], lines[indices[0]]
    assert compile_source("\n".join(lines)).digest == compile_source(SOURCE).digest


@pytest.mark.parametrize(
    "source,code",
    [
        (
            SOURCE.replace("state.fetch.body", "state.save.body"),
            "UNAVAILABLE_STATE_VALUE",
        ),
        (
            SOURCE.replace('"fetch", "save"', '"save", "fetch"')
            .replace('START, "fetch"', 'START, "save"')
            .replace('"save", END', '"fetch", END'),
            "UNAVAILABLE_STATE_VALUE",
        ),
        (
            SOURCE.replace('"fetch", read_release', '"__start__", read_release'),
            "INVALID_IDENTIFIER",
        ),
        (
            SOURCE.replace('"owner": Input', '"branch:to:save": Input'),
            "INVALID_IDENTIFIER",
        ),
        (SOURCE.replace('"save", write_file', '"fetch", write_file'), "DUPLICATE_STEP"),
        (SOURCE.replace('"owner": Input', '"save": Input'), "DUPLICATE_STEP"),
        ("import os\n" + SOURCE, "UNSUPPORTED_SYNTAX"),
        (SOURCE + "\nprint('side effect')", "UNSUPPORTED_SYNTAX"),
        (
            SOURCE.replace('path="/exports/latest.md"', "path=state.repo"),
            "LITERAL_ARGUMENT_REQUIRED",
        ),
    ],
)
def test_compiler_rejects(source, code):
    with pytest.raises(Diagnostic) as err:
        compile_source(source)
    assert err.value.data["code"] == code


def test_all_example_fixtures():
    compiled = compile_source(SOURCE)
    result = asyncio.run(run_fixtures(compiled.plan, compiled.manifests, FIXTURES))
    assert_fixtures_pass(result, compiled.plan)
    assert [
        item["observedCalls"] for item in result if item["workflowOutcome"] == "failed"
    ] == [["fetch"]] * 4


def test_generic_third_package_and_type_preservation():
    manifest = {
        "package": "example",
        "version": "1",
        "tools": {
            "echo": {
                "effect": "read",
                "arguments": {
                    "type": "object",
                    "properties": {"value": {"type": "integer"}},
                    "required": ["value"],
                },
                "result": {"type": "integer"},
            }
        },
    }
    catalog = Catalog([manifest])
    source = """from orcheo import START, END, StateGraph, state, tool
echo = tool("example.echo")
g = StateGraph(inputs={"number": int})
g.add_node("run", echo(value=state.number))
g.add_edge(START, "run")
g.add_edge("run", END)
workflow = g.compile(name="echo", output=state.run)
"""
    compiled = compile_source(source, catalog=catalog)
    fixture = {
        "inputs": {"number": 7},
        "steps": {
            "run": {
                "expectTarget": {
                    "tool": "example.echo",
                    "version": "1",
                    "connection": "example",
                },
                "expectArgs": {"value": 7},
                "returns": 7,
            }
        },
        "expectCalls": ["run"],
        "expectOutputs": 7,
    }
    assert asyncio.run(
        run_fixtures(compiled.plan, compiled.manifests, {"echo": fixture})
    )[0]["ok"]


def test_unexpected_call_cannot_pass_as_workflow_failure():
    compiled = compile_source(SOURCE)
    fixture = dict(FIXTURES["missing-body.json"])
    fixture["steps"] = {}
    fixture["expectCalls"] = ["fetch"]
    fixture["expectFailure"] = {
        "code": "FIXTURE_ASSERTION",
        "step": "fetch",
        "path": "/steps/fetch/fixture",
    }
    result = asyncio.run(
        run_fixtures(compiled.plan, compiled.manifests, {"case": fixture})
    )[0]
    assert not result["ok"] and result["observedCalls"] == ["fetch"]


def test_generated_names_isolate_adapter_from_ir():
    compiled = compile_source(SOURCE)
    plan = compiled.plan
    plan["inputs"]["properties"]["branch:to:s2"] = plan["inputs"]["properties"].pop(
        "owner"
    )
    plan["inputs"]["required"] = ["branch:to:s2", "repo"]
    plan["steps"]["fetch"]["args"]["owner"] = {"$state": ["branch:to:s2"]}
    fixture = json.loads(json.dumps(FIXTURES["success.json"]))
    fixture["inputs"] = {"branch:to:s2": "acme", "repo": "widget"}
    assert asyncio.run(run_fixtures(plan, compiled.manifests, {"success": fixture}))[0][
        "ok"
    ]


@pytest.mark.parametrize("attempt", range(10))
def test_scripted_authoring_exercise(tmp_path, attempt):
    # Exercise the documented CLI sequence from a fresh working directory.
    assert cli("nodes", "search", "release")[0] == 0
    assert (
        cli("nodes", "search", "write_file")[1]["data"][0]["tool"]
        == "filesystem.write_file"
    )
    assert cli("nodes", "show", "github_oauth.get_latest_release")[0] == 0
    assert cli("nodes", "show", "filesystem.write_file")[0] == 0
    path = tmp_path / "workflow.py"
    path.write_text(SOURCE)
    output = cli("preview", path)[1]["data"]
    assert output["plan"] == compile_source(SOURCE).plan
    directory = tmp_path / "fixtures"
    directory.mkdir()
    for name in ("success.json", "missing-body.json"):
        (directory / name).write_text(json.dumps(FIXTURES[name]))
    result = cli("test", path, "--fixture", directory)
    assert result[0] == 0
    outcomes = {fixture["file"]: fixture for fixture in result[1]["data"]["fixtures"]}
    assert outcomes["success.json"]["observedCalls"] == ["fetch", "save"]
    assert outcomes["missing-body.json"]["observedCalls"] == ["fetch"]


def test_adapter_generated_node_names_ignore_ir_channel_names():
    compiled = compile_source(SOURCE)
    plan = compiled.plan
    names = {"fetch": "__start__", "save": "join:fetch:save"}
    plan["steps"] = {names[name]: value for name, value in plan["steps"].items()}
    plan["route"] = [names[name] for name in plan["route"]]
    plan["steps"][names["save"]]["args"]["content"] = {
        "$state": [names["fetch"], "body"]
    }
    plan["output"]["tag"] = {"$state": [names["fetch"], "tag_name"]}
    fixture = json.loads(json.dumps(FIXTURES["success.json"]))
    fixture["steps"] = {names[name]: value for name, value in fixture["steps"].items()}
    fixture["expectCalls"] = [names[name] for name in fixture["expectCalls"]]
    assert asyncio.run(run_fixtures(plan, compiled.manifests, {"success": fixture}))[0][
        "ok"
    ]


@pytest.mark.parametrize(
    "source,code,name,hint",
    [
        (
            SOURCE.replace(
                'graph.add_edge("fetch", "save")',
                'graph.add_conditional_edges("fetch", lambda s: "save")',
            ),
            "UNSUPPORTED_SYNTAX",
            None,
            "3 positional arguments",
        ),
        (
            SOURCE.replace("state, tool", "state as s, tool"),
            "UNSUPPORTED_IMPORT",
            "state",
            "without renaming",
        ),
        ("import os\n" + SOURCE, "UNSUPPORTED_SYNTAX", None, "can't import modules"),
        (
            SOURCE + "\nif True:\n    pass\n",
            "UNSUPPORTED_SYNTAX",
            None,
            "add_conditional_edges",
        ),
        (
            SOURCE
            + '\ngraph.add_node("late", write_file(path="/exports/x.md", content="x"))',
            "UNSUPPORTED_SYNTAX",
            None,
            "before workflow = graph.compile",
        ),
        (
            SOURCE.replace(
                'graph.add_edge(START, "fetch")', 'graph.add_edge(START, "save")'
            ),
            "UNREACHABLE_STEP",
            None,
            "Connect every step to START and END",
        ),
        (
            SOURCE.replace("Input(str, min_length=1)", "Input(str, minlength=1)", 1),
            "UNSUPPORTED_SYNTAX",
            "minlength",
            "Input(...) accepts the keywords",
        ),
        (
            SOURCE.replace('"/exports/latest.md"', 'f"/exports/{state.repo}.md"'),
            "UNSUPPORTED_SYNTAX",
            None,
            "literal JSON values",
        ),
        (
            SOURCE.replace("workflow = graph.compile", "workflow = graph.compile("),
            "SYNTAX_ERROR",
            None,
            "",
        ),
    ],
)
def test_unsupported_syntax_explains_the_dialect(source, code, name, hint):
    with pytest.raises(Diagnostic) as err:
        compile_source(source)
    data = err.value.data
    assert data["code"] == code
    assert hint in data["hint"] and data["hint"]
    assert data.get("name") == name


def test_the_cli_has_no_publishing_running_or_trigger_commands():
    for command in ("publish", "run", "runs", "recipes", "triggers"):
        result = subprocess.run(
            [sys.executable, "-m", "orcheo.cli", command, "--json"],
            capture_output=True,
            check=False,
        )
        response = json.loads(result.stdout)
        assert result.returncode != 0, (command, response)
        assert response["diagnostics"][0]["code"] == "INVALID_COMMAND"


def test_list_commands_parse_and_require_a_token():
    env_free = {
        key: value for key, value in os.environ.items() if key != "ORCHEO_TOKEN"
    }
    for args in (
        ["grants", "list"],
        ["audit", "list", "--action", "grant"],
    ):
        result = subprocess.run(
            [sys.executable, "-m", "orcheo.cli", *args, "--json"],
            capture_output=True,
            env=env_free,
            check=False,
        )
        response = json.loads(result.stdout)
        assert result.returncode == 3, (args, response)
        assert response["diagnostics"][0]["code"] == "CREDENTIAL_REQUIRED"


def test_database_must_use_utf8(monkeypatch, tmp_path):
    from orcheo import storage as storage_module

    class Info:
        def __init__(self, encoding):
            self.encoding = encoding

        def parameter_status(self, name):
            assert name == "server_encoding"
            return self.encoding

    class Connection:
        def __init__(self, encoding):
            self.info = Info(encoding)
            self.closed = False
            self.autocommit = False
            self.isolation_level = None
            self.executed = []

        def execute(self, statement):
            self.executed.append((statement, self.autocommit))

        def close(self):
            self.closed = True

    opened = []

    def connect(dsn, **options):
        opened.append(Connection(encoding))
        return opened[-1]

    monkeypatch.setattr(storage_module.psycopg, "connect", connect)
    store = storage_module.Storage("postgresql://unused", "default", tmp_path)
    encoding = "SQL_ASCII"
    with pytest.raises(Diagnostic) as err:
        store.connect()
    assert err.value.data["code"] == "DATABASE_ENCODING_UNSUPPORTED"
    assert err.value.data["found"] == "SQL_ASCII" and opened[-1].closed
    assert not opened[-1].executed
    encoding = "UTF8"
    assert store.connect() is opened[-1] and not opened[-1].closed
    assert opened[-1].executed == [(storage_module.SESSION_SETTINGS, True)]
    assert not opened[-1].autocommit


@pytest.mark.parametrize("separator", ["\x0c", "\x0c\n", "\r\n"])
def test_columns_count_only_the_lines_python_ends(separator):
    source = SOURCE.replace("content=state.fetch.body", "contents=state.fetch.body")
    # A blank line above the bad one, so that taking the wrong line shows.
    source = source.replace('graph.add_node("save"', '\ngraph.add_node("save"')
    with pytest.raises(Diagnostic) as plain:
        compile_source(source, "release.py", example_catalog())
    assert plain.value.data["source"]["column"] == 62
    # A separator before the first statement, then the recipe as it was.
    with pytest.raises(Diagnostic) as shifted:
        compile_source(separator + source, "release.py", example_catalog())
    expected = dict(plain.value.data["source"])
    expected["line"] += separator.count("\n")
    assert shifted.value.data["source"] == expected


def test_a_step_may_take_arguments_in_a_dictionary():
    mixed = SOURCE.replace(
        "content=state.fetch.body", '**{"content": state.fetch.body}'
    )
    assert mixed != SOURCE
    plan = compile_source(mixed, "release.py", example_catalog()).plan
    assert plan == compile_source(SOURCE, "release.py", example_catalog()).plan

    # A mistake is reported at the key that makes it.
    wrong = mixed.replace('"content"', '"contents"')
    with pytest.raises(Diagnostic) as error:
        compile_source(wrong, "release.py", example_catalog())
    assert error.value.data["code"] == "UNKNOWN_ARGUMENT"
    line = wrong.splitlines()[error.value.data["source"]["line"] - 1]
    assert error.value.data["source"]["column"] == line.index('"contents"') + 1


@pytest.mark.parametrize(
    "old,new,code,hint",
    [
        ("content=state.fetch.body", "**state.fetch", None, "written out in place"),
        ("content=state.fetch.body", "**values", None, "written out in place"),
        ("content=state.fetch.body", "**{**values}", None, "without **"),
        (
            "content=state.fetch.body",
            "**{state.repo: state.fetch.body}",
            "EXPECTED_LITERAL_STRING",
            None,
        ),
        (
            "content=state.fetch.body",
            '**{"content": "a", "content": "b"}',
            "DUPLICATE_KEY",
            None,
        ),
        ("content=state.fetch.body", r'**{"\ud800": "x"}', "INVALID_LITERAL", None),
        # Python's parser lets both of these name an argument twice.
        (
            "content=state.fetch.body",
            'content="a", **{"content": "b"}',
            None,
            "once",
        ),
        (
            "content=state.fetch.body",
            '**{"content": "a"}, **{"content": "b"}',
            None,
            "once",
        ),
        # Only a step's call takes a dictionary.
        ('version="1.0.0"', '**{"version": "1.0.0"}', None, "without **"),
        ("min_length=1", '**{"min_length": 1}', None, "without **"),
        ("inputs={", "**{'inputs': 1}, x={", None, "without **"),
        ('name="release-notes"', '**{"name": "release-notes"}', None, "without **"),
    ],
)
def test_other_uses_of_unpacking_are_refused(old, new, code, hint):
    assert old in SOURCE
    with pytest.raises(Diagnostic) as error:
        compile_source(SOURCE.replace(old, new, 1), "release.py", example_catalog())
    assert error.value.data["code"] == (code or "UNSUPPORTED_SYNTAX")
    if hint:
        assert hint in error.value.data["hint"]


def test_grants_apply_sends_only_what_it_was_given(monkeypatch):
    from orcheo import cli as command_line

    sent = []
    monkeypatch.setattr(
        command_line, "api", lambda method, path, body: sent.append(body) or {}
    )
    monkeypatch.setenv("NEW_TOKEN", "a-new-token")
    monkeypatch.setenv("EMPTY_TOKEN", "")
    monkeypatch.delenv("NEW_TOKNE", raising=False)

    def apply(*args):
        parsed = command_line.parser().parse_args(["grants", "apply", "editor", *args])
        command_line.command(parsed)
        return sent[-1]

    assert apply("--token-env", "NEW_TOKEN") == {
        "actor": "editor",
        "permissions": None,
        "credential": "a-new-token",
        "email": None,
    }
    assert apply("--no-permissions")["permissions"] == []
    assert apply("--permission", "read")["permissions"] == ["read"]
    before = len(sent)
    for variable in ("NEW_TOKNE", "EMPTY_TOKEN", ""):
        with pytest.raises(Diagnostic, match="CREDENTIAL_REQUIRED"):
            apply("--token-env", variable)
    with pytest.raises(Diagnostic, match="INVALID_COMMAND"):
        apply("--permission", "read", "--no-permissions")
    assert len(sent) == before
