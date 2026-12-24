// Human explanations for stable diagnostic codes. The code itself is always
// shown as well, so operators can search the logs and documentation for it.

const RUNTIME_CHECK = "An administrator must pause execution and run a compatibility check (Workspace page or `orcheo runtime check`).";

const MESSAGES = {
  ABORTED: ["Request cancelled"],
  ACCESS_DENIED: ["Access denied", "The token isn't recognized, or its grant lacks the permission this action needs."],
  ACCESS_REVOKED: ["Access was revoked", "The actor that submitted the run lost execute access before this step was sent."],
  AGENT_NOT_FOUND: ["Agent not found", "It was already disconnected, or it isn't yours to disconnect."],
  AUDIT_EVENT_NOT_FOUND: ["Audit event not found", "The page anchor no longer exists. Reload the audit log."],
  COMPATIBILITY_CONTEXT_CHANGED: ["The workspace changed during the check", "Another change was committed while the check ran. Run the check again."],
  CONNECTION_UNAVAILABLE: ["A pinned connection is unavailable", "The connection this revision is bound to no longer exists in the workspace."],
  CONTRACT_EVIDENCE_REQUIRED: ["Contract evidence is missing", `No passing contract test is recorded for the active runtime and server build. ${RUNTIME_CHECK}`],
  CONTRACT_PACKAGE_MISMATCH: ["Tool contract mismatch", "The server's reviewed tool contract differs from the package version."],
  CREDENTIAL_IN_USE: ["Credential already in use", "Another actor's grant has this token or email address."],
  CREDENTIAL_UNAVAILABLE: ["Credential unavailable", "The connection's credential reference isn't configured in the worker's environment."],
  DELIVERY_FIELD_MISSING: ["A mapped field was missing", "The delivery lacked a field that an input is taken from."],
  DESTINATION_DENIED: ["Destination not permitted", "The connection policy doesn't allow writing to this destination."],
  DISPATCH_NOT_AUTHORIZED: ["Call not authorized", "The step wasn't part of the run's authorized write set, or it already ran."],
  DISPATCH_WITHHELD: ["Call withheld", "Orcheo stopped before sending this call, so it had no effect."],
  EMAIL_SIGN_IN_DISABLED: ["Email sign-in isn't set up", "The API has no mail server configured. Sign in with an API token instead."],
  FIRING_NOT_FOUND: ["Firing not found", "The page anchor no longer exists. Reload the firings."],
  FIXTURE_EVIDENCE_REQUIRED: ["Fixture evidence is missing", `The stored fixtures haven't passed with the active runtime and server builds. ${RUNTIME_CHECK}`],
  HISTORY_LOCK_TIMEOUT: ["The workspace is busy", "Another operation held the workspace lock too long. Try again shortly."],
  HISTORY_LOSS: ["History loss acknowledged", "An administrator acknowledged lost history. Any writes this run may have made must be reconciled manually."],
  HISTORY_NOT_LOST: ["History isn't lost", "Loss can be acknowledged only while paused with unverified history."],
  HISTORY_UNVERIFIED: ["Workspace history is unverified", "The database may have been restored from a backup. Execution is blocked and only administrators can inspect runs until the history is recovered or the loss is acknowledged on the host."],
  INVALID_ARGUMENT_VALUE: ["An argument failed its contract", "The value passed to the tool doesn't satisfy the tool's argument schema."],
  INVALID_CODE: ["That code isn't valid", "It may be mistyped, expired or already used, or too many wrong codes were tried. Request a new code."],
  INVALID_EMAIL: ["Enter a valid email address"],
  INVALID_INPUT: ["Invalid input", "Check the highlighted input against its constraints."],
  INVALID_NODE_RESULT: ["Unexpected tool result", "The tool returned a value outside its reviewed result contract."],
  INVALID_REQUEST: ["The server rejected the request as malformed"],
  INVALID_REQUEST_KEY: ["Invalid request key", "Request keys have the form <epoch>:<32 hex characters>."],
  INVALID_RESPONSE: ["Unexpected response", "The server's reply wasn't a valid Orcheo API envelope."],
  INVALID_SCHEDULE: ["Invalid schedule", "Use a five-field cron expression and an IANA timezone such as Europe/Amsterdam."],
  INVALID_TRIGGER: ["That change doesn't fit this trigger", "Schedules take cron settings and webhooks take webhook settings."],
  INVALID_WEBHOOK: ["Invalid webhook settings", "Check the highlighted setting: header names, JSON pointers and conditions."],
  INVALID_WRITE_APPROVAL: ["Invalid write approval"],
  INVALID_WRITE_SET: ["Invalid write set"],
  MCP_CALL_TIMEOUT: ["The MCP server didn't reply in time"],
  MCP_CONTRACT_DRIFT: ["The server's tool contract changed", "The MCP server's tool schema no longer matches the reviewed contract, so the call was blocked."],
  MCP_LAUNCH_FAILED: ["The MCP server couldn't start"],
  MCP_TOOL_ERROR: ["The tool reported an error"],
  MCP_TRANSPORT_LOST: ["Lost the connection to the MCP server"],
  MCP_VERIFICATION_INVALIDATED: ["Tool verification was invalidated", "The server announced a tool-list change, so later calls were blocked."],
  MISSED: ["Missed", "The service wasn't running, or was busy, when this firing was due. Missed firings aren't made up."],
  MISSING_STATE_VALUE: ["A referenced value was missing", "A step argument refers to a value that an earlier step didn't return."],
  NOT_FOUND: ["Not found"],
  OAUTH_REQUEST_NOT_FOUND: ["This connection request isn't available", "It expired, was already answered or never existed. Start connecting again from your agent."],
  OPERATIONAL_FAILURE: ["The server hit an internal error", "Check the API service logs on the host."],
  PAUSED_BY_CALLER: ["Paused by hand"],
  PAYLOAD_LIMIT: ["Payload too large"],
  ALIAS_IN_USE: ["That alias is taken", "Another connection already uses this alias. Choose another."],
  CREDENTIAL_KEY_REQUIRED: ["Remote sign-in isn't set up", "The host has no ORCHEO_CREDENTIAL_KEY, so it can't store sign-ins. An operator sets it in the workspace's environment file."],
  CREDENTIAL_KEY_MISMATCH: ["Stored sign-ins can't be read", "ORCHEO_CREDENTIAL_KEY isn't the key they were stored with. Restore the key, or sign in to the connection again."],
  HTTPS_REQUIRED: ["HTTPS is required", "Remote servers must use HTTPS. Plain HTTP is allowed only on this machine."],
  IMPACT_ACCEPTANCE_REQUIRED: ["This change blocks published revisions", "Preview it and accept its impact to apply it."],
  INVALID_ALIAS: ["That alias isn't valid", "Use lowercase letters, digits, - and _, starting with a letter."],
  INVALID_PACKAGE_NAME: ["That package name isn't valid", "Use lowercase letters, digits, - and _, starting with a letter, up to 40 characters."],
  INVALID_PROVIDER_URL: ["Sign-in address refused", "The server or its provider named an address that isn't valid, or one on Orcheo's own machine although the server isn't."],
  INVALID_TOKEN: ["That access token isn't valid", "Paste the token alone, without spaces or line breaks."],
  MCP_REDIRECT_REFUSED: ["The server redirected elsewhere", "Orcheo follows redirects only within the server's own origin. Use the server's final address."],
  MCP_TOOL_ERROR: ["The remote tool reported an error", "The server answered the call with an error result."],
  MCP_UNAUTHORIZED: ["The server refused the call", "A write was sent and then refused, so its outcome is unknown. Check the provider before retrying."],
  PACKAGE_NAME_IN_USE: ["That package name is taken", "A bundled, registered or remote package already uses it. Choose another."],
  PKCE_UNSUPPORTED: ["The provider can't sign in safely", "Its authorization server doesn't support PKCE with S256, which Orcheo requires."],
  PROVIDER_UNAVAILABLE: ["The provider didn't answer", "Its sign-in or token service couldn't be reached. Try again shortly."],
  REMOTE_REQUIRES_CONSOLE: ["Use the console for this", "Remote connections are added, signed in to and changed in the console, not by agents."],
  REMOTE_TOOL_VERSION: ["Remote tools have no version", "Select the tool without version=; the lock pins the server listing it was resolved from."],
  SIGN_IN_DENIED: ["Sign-in was declined", "The provider didn't grant access. Start the sign-in again to retry."],
  SIGN_IN_EXPIRED: ["This sign-in expired", "It was already finished, or more than ten minutes passed. Start it again from Connections."],
  SIGN_IN_FAILED: ["Sign-in failed", "The provider didn't issue tokens for the returned code. Start the sign-in again."],
  SIGN_IN_ISSUER_MISMATCH: ["The sign-in came back from the wrong provider", "The answer didn't name the authorization server that was asked. Start again."],
  SIGN_IN_NOT_OFFERED: ["This server offers no sign-in", "It doesn't publish OAuth metadata Orcheo can use. Remove it and add it with an access token."],
  SIGN_IN_REQUIRED: ["Sign-in required", "The connection's sign-in expired or was refused. Sign in again on the Connections page; the revision needs no change."],
  SIGN_IN_STATE_MISMATCH: ["This sign-in belongs to another session", "Finish it in the browser tab that started it, or start it again here."],
  TOKEN_REQUIRED: ["The server needs an access token", "It requires authorization but publishes no sign-in metadata. Add it with an access token."],
  TOOL_CONTRACT_CHANGED: ["The remote tool changed", "Its schema or read-only hint changed since the revision pinned it, so the call wasn't sent. Resolve the recipe with refreshed pins and publish."],
  PIN_CONFLICT: ["The revision's pins no longer match its connection", "The connection was disabled or its reviewed policy changed. Re-enable the connection or publish a revision against the current policy."],
  PREVIOUS_RUN_UNFINISHED: ["Previous run unfinished", "The schedule skipped this time because its last run was still queued or running."],
  QUEUE_FULL: ["Too many unfinished runs", "The webhook already has as many queued runs as its limit allows."],
  RATE_LIMITED: ["Too many attempts", "Wait a few minutes before trying again."],
  REPOSITORY_DENIED: ["Repository not permitted", "The connection policy doesn't include this repository."],
  REQUEST_EPOCH_LOST: ["The request key belongs to a lost history", "History was reset after an acknowledged loss. Reconcile any writes, then submit with a new key."],
  REQUEST_KEY_CONFLICT: ["Request key already used", "This key was used with a different payload. Review the run again to create a new key."],
  REQUEST_TIMEOUT: ["The request timed out", "The server didn't answer in time. The action may still have happened, so check before retrying."],
  REVISION_NOT_FOUND: ["Revision not found"],
  RUNTIME_CHANGED: ["The runtime or server builds changed", "The run stopped because its execution environment changed after it started."],
  RUNTIME_STATE_CHECK: ["Checked at run time", "The compiler can't prove this value is present, so the runtime checks it before the step's call. A missing or invalid value fails the step without calling the tool."],
  RUN_CANCELLED: ["The run was cancelled"],
  RUN_DEADLINE: ["The run exceeded its deadline"],
  RUN_NOT_FOUND: ["Run not found"],
  SCOPE_NOT_GRANTABLE: ["Those permissions can't be granted", "Choose only permissions that the agent requested and your grant includes."],
  SERVER_BUILD_MISMATCH: ["Server build mismatch", "The installed server artifacts don't match the approved build digest."],
  SERVER_PROFILE_UNAVAILABLE: ["Server profile unavailable", "The worker has no launch profile for this connection."],
  SERVICE_UNAVAILABLE: ["Can't reach the Orcheo API", "Check that the API service is running and reachable from this browser."],
  TOOL_NOT_PERMITTED: ["Tool not permitted", "The connection doesn't allow this tool."],
  TRIGGER_NOT_FOUND: ["Trigger not found", "It may have been deleted. Reload the triggers."],
  UNKNOWN_API_OPERATION: ["Operation not supported", "This API doesn't offer the operation. The installed service may be older than the console."],
  WEBHOOK_REQUIRES_CONSOLE: ["Webhooks are managed by people", "Create webhooks and rotate their secrets here or with the CLI. Agents never see a secret."],
  WORKER_CLEANUP_UNCONFIRMED: ["Worker cleanup unconfirmed", "Confirm that the previous worker and its tool processes have exited before continuing."],
  WORKER_INTERRUPTED: ["The worker was interrupted", "The worker stopped while this run was in progress."],
  WORKER_OPERATIONAL_FAILURE: ["The worker hit an internal error"],
  WORKER_SESSION_HELD: ["Another worker holds the workspace"],
  WORKER_SLOT_HELD: ["The worker is running", "Stop the worker service before running a compatibility check."],
  WORKSPACE_NOT_INITIALIZED: ["Workspace not initialized", "Initialize it on the host with `orcheo init`."],
  WORKSPACE_PAUSED: ["Execution is paused", "An administrator must resume execution before runs can be submitted or dispatched."],
  WORKSPACE_PAUSE_REQUIRED: ["Pause execution first", "Compatibility checks run only while execution is paused."],
  WRITE_APPROVAL_REQUIRED: ["Write approval doesn't match", "The approval must name this workspace, recipe, revision and plan digest."],
  WRITE_OUTCOME_UNKNOWN: ["Write outcome unknown", "The write may or may not have taken effect. Inspect the destination and reconcile it manually."],
  WRITE_SET_NOT_AUTHORIZED: ["Authorize every write step", "A run must authorize the revision's complete write set."],
};

export function describe(code) {
  const [title, hint] = MESSAGES[code] ?? [];
  if (title) return { title, hint };
  if (typeof code === "string" && code.startsWith("MCP_")) {
    return { title: "The MCP server failed", hint: "The server's reply didn't satisfy the protocol or contract checks." };
  }
  return { title: humanize(code), hint: undefined };
}

function humanize(code) {
  if (typeof code !== "string" || !code) return "Something went wrong";
  const text = code.toLowerCase().replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

// Labels for the actions recorded in the audit log.
export const AUDIT_ACTIONS = {
  "acknowledge-loss": "Acknowledged lost history",
  "connections-apply": "Applied connection changes",
  grant: "Changed a grant",
  "package-register": "Registered a package",
  pause: "Paused execution",
  resume: "Resumed execution",
  "runtime-check": "Ran a compatibility check",
  "server-approve": "Approved a server build",
};

export const PERMISSIONS = {
  read: "Inspect recipes, revisions, runs, the catalog and connections",
  publish: "Resolve and publish recipe revisions",
  execute: "Submit and cancel runs",
  administer: "Pause or resume execution, check compatibility, and change connections and grants",
};
