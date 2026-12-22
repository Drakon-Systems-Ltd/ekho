// #247: what a spawned turn's stderr may contribute to the gateway log. The
// child was given the prompt (message bodies included) and may print any of it
// back, so nothing reaches the log until lines that repeat it, and anything
// shaped like a credential, have been removed.

/** Most stderr kept per child, in bytes. Older output is dropped. */
export const STDERR_TAIL_BYTES = 8 * 1024;
/** Most stderr text put in one log line, in characters. */
export const STDERR_LOG_CHARS = 1_000;

// Letters and digits that must repeat, in order, before a line counts as an
// echo. Shorter for message bodies: the rest of the prompt is mostly our own
// wording, which ordinary error text can resemble.
const PROMPT_ECHO_CHARS = 16;
const BODY_ECHO_CHARS = 10;
const MIN_BODY_CHARS = 3;

const WITHHELD = "[line withheld: repeats the prompt]";
const REDACTED = "[redacted]";
const SECRET_WORD = "token|secret|passw(?:or)?d|passphrase|api[-_ ]?key|private[-_ ]?key|signing[-_ ]?key|authorization|credential|cookie";
const SECRET_ASSIGNMENT = new RegExp(`((?:${SECRET_WORD})\\w*["']?\\s*[:=]).*`, "i");
const SECRET_NAME = new RegExp(SECRET_WORD, "i");
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

/** Keeps the last STDERR_TAIL_BYTES of what it is given. */
export class StderrTail {
  private tail: Buffer = Buffer.alloc(0);
  private dropped = false;

  push(chunk: Buffer | string): void {
    const next = Buffer.concat([this.tail, typeof chunk === "string" ? Buffer.from(chunk) : chunk]);
    if (next.length > STDERR_TAIL_BYTES) this.dropped = true;
    // Copied, so a small tail never pins a large chunk.
    this.tail = Buffer.from(next.subarray(-STDERR_TAIL_BYTES));
  }

  /** The whole lines held. A line whose start was dropped goes with it: half a
   *  secret, or half an echo, would pass the checks below. */
  text(): string {
    const text = this.tail.toString("utf8");
    if (!this.dropped) return text;
    const firstBreak = text.indexOf("\n");
    return firstBreak < 0 ? "" : text.slice(firstBreak + 1);
  }
}

/** Letters and digits only, lower-cased, with JSON escapes undone: an echo is
 *  still recognised after quoting, wrapping, indenting or colouring. */
function comparable(text: string): string {
  return text
    .replace(/\\u([0-9a-f]{4})/gi, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)))
    .replace(/\\[nrt]/g, " ")
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, "");
}

/** Marks the lines sharing a run of `size` characters with `source`. Lines are
 *  compared joined together, so an echo wrapped into short lines still counts. */
function markEchoes(lines: string[], source: string, size: number, echoed: boolean[]): void {
  const owner: number[] = [];
  lines.forEach((line, i) => { for (let c = 0; c < line.length; c++) owner.push(i); });
  const joined = lines.join("");
  const at = new Map<string, number[]>();
  for (let i = 0; i + size <= joined.length; i++) {
    const run = joined.slice(i, i + size);
    const seen = at.get(run);
    if (seen) seen.push(i);
    else at.set(run, [i]);
  }
  for (let i = 0; at.size > 0 && i + size <= source.length; i++) {
    const run = source.slice(i, i + size);
    for (const start of at.get(run) ?? []) {
      for (let c = start; c < start + size; c++) echoed[owner[c]!] = true;
    }
    at.delete(run);
  }
}

function redactLine(line: string, secretValues: string[]): string {
  let out = line;
  for (const value of secretValues) out = out.replaceAll(value, REDACTED);
  return out
    .replace(SECRET_ASSIGNMENT, `$1 ${REDACTED}`)
    .replace(/(--[\w-]*(?:token|secret|password|key)[\w-]*)\s+\S+/gi, `$1 ${REDACTED}`)
    .replace(/\b(Bearer|Basic)\s+\S+/gi, `$1 ${REDACTED}`)
    .replace(/:\/\/[^\s/@]+@/g, `://${REDACTED}@`)
    .replace(/\b(?:sk|pk|rk|gh[a-z]|github_pat|xox[a-z]|AKIA)[-_]?[A-Za-z0-9_-]{8,}/g, REDACTED)
    // Any other long run with a digit in it. Run ids (UUIDs) stay readable.
    .replace(/[A-Za-z0-9+/=_-]{24,}/g, (run) => (/\d/.test(run) && !UUID.test(run) ? REDACTED : run));
}

/** One log-safe line from a child's stderr, or "" when it printed nothing. */
export function describeStderr(
  tail: StderrTail,
  prompt: string,
  bodies: readonly string[],
  env: NodeJS.ProcessEnv = process.env
): string {
  const lines = tail
    .text()
    .replace(/\u001b(?:\[[0-?]*[ -/]*[@-~]|\][^\u0007\u001b]*(?:\u0007|\u001b\\)?)/g, "")
    .split(/[\r\n\u2028\u2029]+/)
    .map((l) => l.replace(/\p{Cc}/gu, " ").trim())
    .filter((l) => l.length > 0);
  if (lines.length === 0) return "";

  const plain = lines.map(comparable);
  const echoed = lines.map(() => false);
  markEchoes(plain, comparable(prompt), PROMPT_ECHO_CHARS, echoed);
  for (const body of bodies) {
    const text = comparable(body);
    if (text.length >= MIN_BODY_CHARS) markEchoes(plain, text, Math.min(text.length, BODY_ECHO_CHARS), echoed);
  }

  const secretValues = Object.entries(env)
    .filter((e): e is [string, string] => SECRET_NAME.test(e[0]) && (e[1]?.length ?? 0) >= 6)
    .map(([, value]) => value);
  const shown = lines.map((line, i) => (echoed[i] ? WITHHELD : redactLine(line, secretValues)));
  return shown.filter((l, i) => l !== WITHHELD || shown[i - 1] !== WITHHELD).join(" | ").slice(-STDERR_LOG_CHARS);
}
