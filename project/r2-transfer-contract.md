# R2 transfer contract investigation

Reviewed 2026-12-29 using public Cloudflare documentation and offline synthetic
checks. No Cloudflare account, live MCP endpoint, bucket or workflow was
accessed. This document proposes a bounded integration boundary. No R2 adapter
or connection is enabled by this investigation.

## Published evidence

| Source | What it establishes | What remains unverified |
| --- | --- | --- |
| [Cloudflare MCP servers](https://developers.cloudflare.com/agents/model-context-protocol/cloudflare/servers-for-cloudflare/) | The hosted API server uses Streamable HTTP at `https://mcp.cloudflare.com/mcp`. Default Code Mode provides `search` and `execute` with JavaScript code, alongside other tools. OAuth and bearer tokens are documented. | No live tool listing or account-specific permission test was performed. An `execute` grant cannot be treated as permission for one R2 operation. |
| [Cloudflare MCP README](https://github.com/cloudflare/mcp#disable-code-mode) | `?codemode=false` registers endpoint tools with path, query, headers and body groups. Code Mode normally truncates large results and supports a per-call truncation override. | The exact R2 tool name, generated input and output schema, annotations, binary body representation and behavior through the actual MCP transport are unverified. Disabling Code Mode alone does not restrict the tool set. |
| [Upload Object API](https://developers.cloudflare.com/api/r2/objects/methods/put/) | `PUT /accounts/{account_id}/r2/buckets/{bucket_name}/objects/{object_key}` takes an `application/octet-stream` binary body, with a 300 MB limit for this REST endpoint. Optional headers include content type and length. The documented response has `success` and a result with optional key, size (a string), ETag, storage class, upload time and version. | This HTTP schema does not establish how a generated MCP tool represents binary data or whether it forwards content type. It does not promise a SHA-256 checksum or a public URL. |
| [Upload objects](https://developers.cloudflare.com/r2/objects/upload-objects/) | Single PUT supports up to 5 GiB. Multipart has a 5 MiB minimum for each non-final part and supports up to 10,000 parts. Workers bindings support binary streams and HTTP metadata. | A Worker binding is a separate execution environment. Its capabilities do not imply that the hosted MCP accepts streams or multipart data. |
| [Public buckets](https://developers.cloudflare.com/r2/buckets/public-buckets/) | Buckets are private by default. Custom domains and development `r2.dev` access are independently enabled. Cloudflare recommends custom domains for production. | An upload response does not establish public access, domain ownership or a bucket-to-domain mapping. |
| [S3 API compatibility](https://developers.cloudflare.com/r2/api/s3/api/) | The S3-compatible endpoint is account-specific. The compatibility table distinguishes checksum algorithms and full-object versus composite checksums. | S3 credentials, signing, supported request features and checksum behavior need separate verification. ETags cannot be assumed to be SHA-256. |

## Transport and options

Orcheo's remote HTTP transport ordinarily limits a serialized request or
response to 2 MiB (`MAX_BYTES`). Exact Cloudflare endpoint mode
(`https://mcp.cloudflare.com/mcp?codemode=false`) permits a 10 MiB wire
envelope, including SSE framing. Other limits remain unchanged. In
particular, workflow arguments and results still have a 2 MiB application
limit and custom-node outputs have a 64 KiB limit. A verified byte source
and scoped runtime contract are still needed for a 5 MiB transfer.
The remote decoder returns structured content or text; non-text content
blocks are not decoded as bytes. A 5 MiB part alone expands to 6,990,508
base64 bytes before the JSON-RPC envelope. Splitting it into smaller R2
parts violates the documented minimum. A global increase would widen
payload exposure and resource consumption.

* Direct default Code Mode is too broad for a reviewed object write. Do not
  approve arbitrary JavaScript or rely on its read-only annotation.
* Endpoint mode could support a narrowly selected write if its actual schema,
  binary encoding, metadata and effect can be established and restricted.
  The endpoint query parameter must survive connection validation and
  dispatch. Review that transport separately under ORCH-137. The endpoint
  tool list alone does not enforce bucket or key restrictions.
* A separately hosted, narrowly scoped adapter could use the R2 S3 API or
  Workers binding for streaming and multipart transfers. This requires a
  separate trust and authorization design, credential handling, egress
  restrictions and durable reconciliation. No such adapter is implemented
  here. A presigned URL is a credential and must never appear in workflow
  outputs, logs or records.
* The general 5 GiB single PUT limit does not override the REST endpoint's
  300 MB limit. Choose limits for the actual transport used.
* For a small object, the synthetic contract below tests a proposed 1 MiB raw
  limit. A real integration still needs a bounded source of bytes. The
  existing remote decoder cannot turn an arbitrary binary MCP result into
  that source. Do not claim end-to-end transfer support until both source
  and destination contracts are proven.

## Proposed bounded boundary

The operator binds one account, bucket, allowed key prefix and optional
verified public custom origin to a connection. Tool inputs cannot select a
different account, origin or bucket. Reject traversal segments, empty
segments, backslashes, percent escapes, query or fragment delimiters,
control characters and keys over 1,024 UTF-8 bytes before sending. The
synthetic model allows spaces and Unicode and percent-encodes each segment
when constructing a URL. Never concatenate untrusted URLs. A public URL is
absent when no verified origin is configured. Constructing a URL does not
verify public availability.

The proposed request carries base64 data and its expected SHA-256. Validate
the decoded byte count, digest and full serialized request size before
dispatch. The reference model starts with trusted bytes and a trusted expected
digest. A deployed adapter must independently decode and validate the request
before upload, enforce the bound destination itself and set reviewed content
type metadata. The REST upload documents Content-Type, but does not establish
a custom-metadata field in the generated MCP tool. Verify any metadata
round trip separately. The source digest is a local integrity assertion and
is not evidence that R2 stored identical bytes. Require a supported
server-side checksum or an independently verified read-back for that claim.

A successful response must identify the expected key and byte size. Return
only bounded safe metadata and the configured public URL, where applicable.
Treat ETag as opaque. An error, timeout, malformed response or lost reply
after sending leaves the outcome unknown. Never automatically repeat the
write. Reconcile against the destination before a deliberate new submission.
The current generic worker settles a non-error MCP reply without validating
this R2 response shape. A future adapter or runtime gate must enforce the
response contract and report malformed or unsuccessful replies as unknown
after dispatch; these offline checks do not add that gate.
A preflight rejection sends nothing. Network operations stay outside workspace
transactions and the existing revision-specific write approval and dispatch
reservation remain mandatory.

## Verification and open decisions

Run `uv run --locked pytest -q tests/test_r2_contract.py` for the offline
reference checks. They exercise binary sizes, JSON overhead, digest mismatch,
destination rejection, URL encoding and single-dispatch uncertain outcomes.
They do not emulate Cloudflare or prove provider compatibility.

Before implementation, obtain an authorized synthetic account or disposable
bucket and inspect the actual endpoint-mode schema and annotations. Verify
binary handling, exact keys, content type, size and digest through a
separate read, permissions limited to the intended bucket, and failure
behavior after a sent write. Decide whether the 1 MiB cap covers the intended
source. If larger objects are required, review a streaming adapter and its
multipart cleanup and reconciliation contract. Verify the configured domain
mapping and public-access policy independently before returning public URLs.
No live verification or deployment is authorized by these offline checks.
