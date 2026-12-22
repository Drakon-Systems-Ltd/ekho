// #247: what a spawned turn's stderr may contribute to the gateway log. The
// child was given the prompt (message bodies included) and holds the gateway's
// environment, so it may print either back. None of its text is ever copied:
// the log gets only strings written in this file (plus the platform's own errno
// names), chosen by what the output contains.

import os from "node:os";
import type { Readable } from "node:stream";

/** Most stderr kept per child, in bytes. Older output is dropped. */
export const STDERR_TAIL_BYTES = 8 * 1024;
/** Most recognised items named in one log line. */
export const STDERR_LOG_ITEMS = 8;

/** Most turns' stderr pipes open at once in this process, running turns included. */
export const STDERR_PIPE_CAP = 16;
const OPEN_STDERR_KEY = Symbol.for("ekho-adapter.open-stderr");

// Something a turn left running can keep its stderr open long after the turn.
// The pipe cannot be closed from this side without breaking that process's
// writes, so the number of them is limited instead. On globalThis so that every
// loop, and every copy of the plugin a reload leaves in the process, counts the
// same pipes.
function openPipes(): Set<Readable> {
  const g = globalThis as typeof globalThis & { [OPEN_STDERR_KEY]?: Set<Readable> };
  let open = g[OPEN_STDERR_KEY];
  if (!(open instanceof Set)) g[OPEN_STDERR_KEY] = open = new Set();
  return open;
}

/** Whether the next turn's stderr may be a pipe. The cap holds only if the
 *  spawn and countStderr follow with no await in between. */
export function mayCaptureStderr(): boolean {
  return openPipes().size < STDERR_PIPE_CAP;
}

/** Count a just-spawned child's stderr pipe until it closes. The pipe of a child
 *  that failed to start closes too; a spawn that throws leaves none to count. */
export function countStderr(pipe: Readable | null | undefined): void {
  if (!pipe) return;
  const open = openPipes();
  open.add(pipe);
  pipe.once("close", () => open.delete(pipe));
}

/** Keeps the last STDERR_TAIL_BYTES of what it is given, until released. */
export class StderrTail {
  private tail: Buffer = Buffer.alloc(0);
  /** Every byte seen before the release, kept or not. */
  bytes = 0;
  released = false;

  push(chunk: Buffer | string): void {
    if (this.released) return;
    const data = typeof chunk === "string" ? Buffer.from(chunk) : chunk;
    this.bytes += data.length;
    // Copied, so a small tail never pins a large chunk.
    this.tail = Buffer.from(Buffer.concat([this.tail, data]).subarray(-STDERR_TAIL_BYTES));
  }

  /** Free the tail and ignore everything from here on. */
  release(): void {
    this.released = true;
    this.tail = Buffer.alloc(0);
  }

  text(): string {
    return this.tail.toString("utf8");
  }
}

// Failure messages of the OpenClaw CLI (checked against 2026.12.17), lower-cased,
// each with the label logged for it. Plain substrings: no pattern to backtrack.
const MESSAGES: ReadonlyArray<readonly [needle: string, label: string]> = [
  ["already in flight", "run already in flight"],
  ["reply run already active", "session busy"],
  ["admission is blocked", "session busy"],
  ["is using your data", "state in use by another process"],
  ["database is locked", "database locked"],
  ["gateway refused the connection", "gateway refused the connection"],
  ["gateway not reachable", "gateway unreachable"],
  ["couldn't connect to openclaw", "gateway unreachable"],
  ["gateway not connected", "gateway not connected"],
  ["gateway connect failed", "gateway connect failed"],
  ["gateway closed (1000", "gateway closed the connection (1000)"],
  ["gateway closed (1006", "gateway closed the connection (1006)"],
  ["gateway closed (1008", "gateway closed the connection (1008)"],
  ["gateway closed (1012", "gateway closed the connection (1012)"],
  ["gateway closed (", "gateway closed the connection"],
  ["connection closed during handshake", "gateway closed the connection"],
  ["lost the connection to openclaw", "gateway connection lost"],
  ["your request may have completed", "request was already sent"],
  ["may still be running this turn", "turn may still be running"],
  ["did not return a response", "gateway gave no response"],
  ["gateway is restarting", "gateway restarting"],
  ["gateway is shutting down", "gateway shutting down"],
  ["gateway is temporarily", "gateway unavailable"],
  ["unavailable during gateway", "gateway unavailable"],
  ["gateway timeout after", "gateway timeout"],
  ["gateway request timeout", "gateway timeout"],
  ["gateway connect challenge timeout", "gateway timeout"],
  ["handshake has timed out", "gateway timeout"],
  ["openclaw took too long to respond", "gateway timeout"],
  ["gateway request aborted", "request aborted"],
  ["agent run aborted", "run aborted"],
  ["agent run superseded", "run superseded"],
  ["llm request timed out", "model request timed out"],
  ["llm request failed", "model request failed"],
  ["lost the connection to the ai service", "model connection lost"],
  ["temporarily overloaded", "model overloaded"],
  ["is overloaded right now", "model overloaded"],
  ["is rate limiting", "rate limited"],
  ["rate limit exceeded", "rate limited"],
  ["can't accept more requests", "rate limited"],
  ["reported a billing problem", "billing problem"],
  ["returned a billing error", "billing problem"],
  ["context overflow", "context overflow"],
  ["no api key found", "model credentials missing"],
  ["couldn't sign in", "model sign-in failed"],
  ["this model was not found", "model not found"],
  ["unauthorized: gateway", "gateway credentials rejected"],
  ["device token mismatch", "gateway credentials rejected"],
  ["requires credentials before opening", "gateway credentials missing"],
  ["pairing required", "pairing required"],
  ["upgrade pending approval", "pairing required"],
  ["unknown agent id", "unknown agent"],
  ["multiple agents are configured", "agent not selected"],
  ["heap out of memory", "out of memory"],
  ["unexpected runtime error", "unexpected runtime error"]
];

// Whole words logged as themselves. A fixed list, not a shape: a word that only
// looks like an error name or code may have come out of a message.
const WORDS: ReadonlySet<string> = new Set([
  // Error classes
  ..."AbortError AggregateError RangeError ReferenceError SyntaxError TimeoutError TypeError".split(" "),
  ..."GatewayTransportError GatewayDrainingError GatewayClientRequestError GatewayClientRequestTimeoutError".split(" "),
  ..."GatewayProtocolRequestError GatewayProtocolRequestTimeoutError GatewayCredentialsRequiredError".split(" "),
  ..."GatewayExplicitAuthRequiredError GatewaySecretRefUnavailableError GatewayStoredDeviceAuthUnavailableError".split(" "),
  ..."GatewayStateOwnerContentionError LocalStateOwnerError StateDatabaseAccessError".split(" "),
  ..."StateDatabaseMaintenanceScopeError AgentSelectionRequiredError UnknownGatewayAgentError".split(" "),
  ..."AgentRunTerminalOutcomeError CommandLaneTaskTimeoutError ReplyRunFollowupAdmissionBlockedError".split(" "),
  ..."ReplyRunLifecycleAdmissionBlockedError ReplyRunSuccessorAdmissionBlockedError FailoverError".split(" "),
  ..."MissingProviderAuthError ProviderAuthError OAuthRefreshFailureError InvalidConfigurationError ExpectedCliError".split(" "),
  // System codes
  ...Object.keys(os.constants.errno),
  ..."ENOTFOUND EAI_AGAIN MODULE_NOT_FOUND ERR_MODULE_NOT_FOUND ERR_DLOPEN_FAILED ERR_REQUIRE_ESM".split(" "),
  ..."ERR_PACKAGE_PATH_NOT_EXPORTED ERR_INVALID_ARG_TYPE ERR_INVALID_ARG_VALUE ERR_INVALID_STATE ERR_INVALID_URL".split(" "),
  ..."ERR_OUT_OF_RANGE ERR_SOCKET_CLOSED ERR_SOCKET_CONNECTION_TIMEOUT ERR_STREAM_PREMATURE_CLOSE".split(" "),
  ..."ERR_TLS_CERT_ALTNAME_INVALID ERR_UNHANDLED_REJECTION ERR_WORKER_OUT_OF_MEMORY ERR_SQLITE_ERROR".split(" "),
  ..."SQLITE_BUSY SQLITE_LOCKED SQLITE_FULL SQLITE_CORRUPT SQLITE_READONLY".split(" "),
  // Gateway and CLI codes
  ..."NOT_LINKED NOT_PAIRED AGENT_TIMEOUT INVALID_REQUEST FORBIDDEN UNAVAILABLE CONFIG_READ_FAILED".split(" "),
  ..."UNKNOWN_AGENT_ID MISSING_SCOPE AUTH_REQUIRED AUTH_UNAUTHORIZED AUTH_TOKEN_MISSING AUTH_TOKEN_MISMATCH".split(" "),
  ..."AUTH_TOKEN_NOT_CONFIGURED AUTH_PASSWORD_MISSING AUTH_PASSWORD_MISMATCH AUTH_DEVICE_TOKEN_MISMATCH".split(" "),
  ..."AUTH_SCOPE_MISMATCH AUTH_RATE_LIMITED PAIRING_REQUIRED PAIRING_REJECTED PAIRING_EXPIRED".split(" "),
  ..."PROTOCOL_MISMATCH CLIENT_VERSION_MISMATCH OPERATOR_ACCESS_DENIED DEVICE_IDENTITY_REQUIRED".split(" "),
  ..."OPENCLAW_RESTART_ABORT OPENCLAW_DIRECT_ABORT AGENT_RUN_SUPERSEDED_ABORT".split(" ")
]);

/** What the log may say about a child's stderr. Never contains the child's text.
 *  A hint, not a classification: a child that prints a message back can set off
 *  a label the message happens to contain. */
export function describeStderr(tail: StderrTail): string {
  if (tail.bytes === 0) return "(none)";
  // Colour codes would otherwise join on to the word after them.
  const text = tail.text().replace(/\u001b\[[0-9;]*m/g, " ");
  const lower = text.toLowerCase();
  const found = new Set<string>();
  for (const [needle, label] of MESSAGES) {
    // The specific close codes come first and make the general label redundant.
    if (lower.includes(needle) && ![...found].some((f) => f.startsWith(label))) found.add(label);
  }
  for (const word of text.match(/\w+/g) ?? []) if (WORDS.has(word)) found.add(word);
  if (found.size === 0) return `unrecognised (${tail.bytes} bytes)`;
  const shown = [...found].slice(0, STDERR_LOG_ITEMS);
  const more = found.size - shown.length;
  return `${shown.join(", ")}${more > 0 ? `, +${more} more` : ""} (${tail.bytes} bytes)`;
}
