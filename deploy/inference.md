# Project inference MCP server

Every workspace has a built-in `inference` server with two tools. Create an
OpenAI API key in **Workspace → Secrets**, then choose **Bind secret** on
the inference connection in **Connections**. No profile, separate installation
or connection file is required. The server uses Decisions with a Responses
fallback for unavailable endpoints or models. The server sends
the supplied text and category descriptions or extraction schema to OpenAI.
Review that data boundary before enabling a workflow. Private workflow
definitions and category lists stay with their operators.

## Tool contracts

`classify` accepts `text`, a list of `{label, description}` objects, and
optional `threshold`, `minSelections` and `maxSelections`. Labels must be
unique. The defaults are 0.5, 1 and 5 respectively. Set the minimum to 0
to allow no selection. Results contain `selections`, all ranked `scores` and
the `provider` used. Scores measure relevance on a 0 to 1 scale.

`extract_structured_data` accepts `text` and a JSON `schema` and returns
`{data: ...}`. The root must be an object without `anyOf`. Nested `anyOf` is
supported. Supported schema fields are
`type`, `properties`, `required`, `additionalProperties`, `items`,
`enum`, `anyOf`, `description` and `title`. Every object must require all
its properties and set `additionalProperties` to false. Use nullable types
for optional values. References and other schema keywords are rejected.
HTTP and HTTPS URLs anywhere in the returned JSON, including Markdown and
nested fields, must occur in the source text. The check retains balanced
brackets, internal apostrophes and trailing punctuation in standalone URLs and
explicitly delimited links. In unquoted prose it ignores trailing sentence
punctuation, which may be part of the URL.
A final apostrophe is treated as a closing quote when the URL immediately
follows a single quote. This lexical convention can be ambiguous for URLs
ending in punctuation or quotes. It compares URL text
without normalizing hosts, paths or query strings. Other schemes and linked
resource contents are outside this check. The server does not download or
rehost images.

The server accepts up to 100 labels and 100,000 characters of text per call.
Schemas are limited to 32 KiB and 16 levels of nesting. The server batches
Decisions questions in groups of 32. Select `--provider responses` to use
Responses for classification. With `--provider decisions --fallback responses`,
the server falls back when the Decisions endpoint or model is unavailable.
The default fallback is `none`. Use `--model` and `--responses-model` to
choose models available to your OpenAI project. Refusals, incomplete results,
rate limits and other errors are reported without provider response bodies.

The API references describe [Decisions](https://developers.openai.com/api/reference/resources/decisions/methods/create)
and [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs).

## Install and enroll a custom local profile

The following steps apply to an explicitly managed local profile, for example
when a deployment needs different model settings. The built-in connection
does not require these steps. Existing local connections remain usable under
their existing aliases. To switch, free the `inference` alias if necessary,
bind the workspace secret to the built-in connection, refresh and review the
workflow's policy pins, publish a replacement revision and re-point triggers.

On the Linux service host, install a reviewed checkout into a dedicated
environment using the lock file. The paths below match the example profile.

```sh
UV_PROJECT_ENVIRONMENT=/opt/orcheo/servers/inference/venv uv sync --locked --no-editable --no-dev --python /usr/bin/python3.12
/opt/orcheo/servers/inference/venv/bin/orcheo-inference-mcp --manifest > inference-manifest.json
```

Merge [the example profile](inference-profile.example.toml) into the file
named by `ORCHEO_PROFILES`. Adjust the paths, model options and artifact
list for the host. Include the actual profile file and the installed server
environment in the artifacts. Add loader paths such as `/lib64` where
required. The profile uses an offline test command for compatibility checks.
Discovery and compatibility also initialize and list the production command
without network access or credentials and require its tool fingerprints to match
the fixture command. Keep `--fixture` out of the production command.

Create a workspace secret on the Workspace page. For an existing reviewed
inference connection, open Connections, choose **Bind secret**, select the
secret and review the impact before applying. The profile passes it to the
server as OPENAI_API_KEY. See
[workspace-managed secrets](README.md#workspace-managed-local-connection-secrets).
The server sends data
to `https://api.openai.com`. Restrict outbound access according to the host's
network policy. Both tools require write approval in a workflow because
their arguments leave the host.

Restart the API and Beat after changing the profile file. With the workspace
environment loaded, discover the build and register the manifest.

```sh
orcheo servers discover inference --json
orcheo packages apply inference-manifest.json --recommend --json
orcheo connections new-id --json
```

For a new connection, use the returned build digest and tool fingerprints in a connection entry.
Replace the placeholders with the values from discovery and the new ID.

```toml
[[connections]]
id = "REVIEWED_NEW_ID"
alias = "inference"
package = "inference"
profile = "inference"
build = "REVIEWED_BUILD_DIGEST"
secretId = "WORKSPACE_SECRET_ID"
enabled = true
allowedTools = ["inference.classify", "inference.extract_structured_data"]
contracts = { "inference.classify" = "REVIEWED_FINGERPRINT", "inference.extract_structured_data" = "REVIEWED_FINGERPRINT" }
policy = {}
```

Review the dry run before applying the connection. To replace a binding later,
create a new secret and use **Bind secret** in Connections. Refresh and review
affected workflow policy pins before publishing new revisions. Rotation of the
same secret preserves its binding. Pause execution and run
the runtime check as described in [Curate server builds](README.md#curate-server-builds).
The profile's contract checks use synthetic data without network access.
They do not establish model quality. Evaluate representative authorized data
and tune the threshold before enabling private workflows. Review each
revision's outbound inputs and write approval before running it.

## Bind a private workflow

Use the reviewed connection alias `inference` for both tools. The following
synthetic example also uses a reviewed GitHub connection named `source`.
It fetches a release with a nonempty `body`, sends that intermediate value
to both inference tools, and returns only selections and an impact category.
The two inference steps run in sequence because both send data outside the host.
Keep the actual workflow and category definitions outside the repository in a
private location.

```python
from orcheo import END, START, Input, StateGraph, state, tool

read = tool("github_oauth.get_latest_release", connection="source")
classify = tool("inference.classify", connection="inference")
extract = tool("inference.extract_structured_data", connection="inference")

graph = StateGraph(inputs={"owner": Input(str, min_length=1), "repo": Input(str, min_length=1)})
graph.add_node("fetch", read(owner=state.owner, repo=state.repo))
graph.add_node("labels", classify(
    text=state.fetch.body,
    labels=[{"label": "fix", "description": "A correction to existing behavior"},
            {"label": "feature", "description": "New functionality"}],
    threshold=0.75, minSelections=0, maxSelections=2,
))
graph.add_node("impact", extract(
    text=state.fetch.body,
    schema={"type": "object", "properties": {
        "level": {"type": "string", "enum": ["breaking", "compatible", "unknown"]},
    }, "required": ["level"], "additionalProperties": False},
))
graph.add_edge(START, "fetch")
graph.add_edge("fetch", "labels")
graph.add_edge("labels", "impact")
graph.add_edge("impact", END)
workflow = graph.compile(name="release-insights", output={
    "selections": state.labels.selections, "impact": state.impact.data.level,
})
```

Use synthetic text in fixtures. For the example above, a passing fixture is:

```json
{
  "inputs": {"owner": "acme", "repo": "widget"},
  "steps": {
    "fetch": {
      "expectTarget": {"tool": "github_oauth.get_latest_release", "connection": "source"},
      "expectArgs": {"owner": "acme", "repo": "widget"},
      "returns": {"body": "Fixed a search error."}
    },
    "labels": {
      "expectTarget": {"tool": "inference.classify", "version": "1.0.0", "connection": "inference"},
      "expectArgs": {
        "text": "Fixed a search error.",
        "labels": [{"label": "fix", "description": "A correction to existing behavior"},
                   {"label": "feature", "description": "New functionality"}],
        "threshold": 0.75, "minSelections": 0, "maxSelections": 2
      },
      "returns": {"selections": [{"label": "fix", "score": 1}],
                  "scores": [{"label": "fix", "score": 1}, {"label": "feature", "score": 0}],
                  "provider": "decisions"}
    },
    "impact": {
      "expectTarget": {"tool": "inference.extract_structured_data", "version": "1.0.0", "connection": "inference"},
      "expectArgs": {"text": "Fixed a search error.", "schema": {
        "type": "object", "properties": {"level": {"type": "string", "enum": ["breaking", "compatible", "unknown"]}},
        "required": ["level"], "additionalProperties": false
      }},
      "returns": {"data": {"level": "compatible"}}
    }
  },
  "expectCalls": ["fetch", "labels", "impact"],
  "expectOutputs": {"selections": [{"label": "fix", "score": 1}], "impact": "compatible"}
}
```

An administrator enrolls and approves the connections and checks their allowed
tools. Authors can use the offline validation and fixture tools without a grant;
publishing requires `publish`, and inspecting the workspace catalog requires
`read`. In the console, check the workflow against the workspace catalog and
publish with passing fixtures. With MCP, use `resolve_workflow` with base `new`,
review the pins and plan digest, then use `publish_workflow` with its lock,
fixtures and `accept_plan_digest`. Keep source and fixtures in a private location.

With `read`, preview the published revision using only the owner and repo
inputs. Review the source connection, destination, categories, schema, and both
write steps with the user. With `execute`, after authorization, obtain a key with
`new_request_key` and call `submit_run` with the revision, inputs, preview's
`writeSet` as `writes`, its `approval`, and the key. Inspect the result with
`get_run` using `read` access. For an unknown outcome, reconcile before retrying.
Review derived fields for sensitive content as well; extraction can contain
personal data. Verify the private binding with authorized representative data
before enabling unattended use.

When changing models, provider options or the installed build, follow the
server build approval procedure and rerun compatibility checks. Keep source
text and credentials out of operator logs. Extracted fields can contain personal data. Orcheo persists workflow source
and encrypted run inputs and final outputs. Fetch raw source as an intermediate
tool result, pass it directly to inference and project only the required derived
fields into final outputs. Never supply raw source as a run input or literal in
the workflow, or return it as a final output. Review every upstream and output
mapping before enabling the private workflow. The inference server does not
log source text or include it in errors. Verification of the private binding
and representative authorized evaluation remain pending.
