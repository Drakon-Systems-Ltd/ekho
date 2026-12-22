// #247: a wake whose child ends badly leaves a trace and is never run again.
// Real child processes: the poll loop spawns tests/fixtures/fake-agent-entry.mjs
// where it would spawn the gateway's own entry script.

import { ChildProcess } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { startAutoReply, FLOOR_TTL_SECONDS } from "../src/autoreply";
import { STDERR_LOG_ITEMS, STDERR_TAIL_BYTES, StderrTail, describeStderr } from "../src/child-stderr";

const ENTRY = fileURLToPath(new URL("./fixtures/fake-agent-entry.mjs", import.meta.url));
const TURN_TIMEOUT_MS = (FLOOR_TTL_SECONDS - 60) * 1000;
// Ends in words shaped like an error name and system codes: shape is not enough.
const BODY = "the harbour lights go out at nine\nbring \"both\" ledgers, pin 4821, HarbourLedgerError ERR_HARBOUR_NINE EHARBOUR";
const TOKEN = "swordfish-token";

let dir: string;
let realEntry: string;
let stop: (() => Promise<void>) | undefined;

beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), "ekho-247-"));
  realEntry = process.argv[1]!;
  process.argv[1] = ENTRY;
  vi.stubEnv("FAKE_TURN_DIR", dir);
  vi.stubEnv("FAKE_TOKEN", TOKEN);
});

afterEach(async () => {
  await stop?.();
  stop = undefined;
  process.argv[1] = realEntry;
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  fs.rmSync(dir, { recursive: true, force: true });
});

const lines = (file: string): string[] => {
  const p = path.join(dir, file);
  return fs.existsSync(p) ? fs.readFileSync(p, "utf8").trim().split("\n") : [];
};

async function waitFor(pred: () => boolean, timeoutMs = 10_000): Promise<void> {
  const started = performance.now();
  while (!pred()) {
    if (performance.now() - started > timeoutMs) throw new Error("timed out waiting");
    await new Promise((r) => setTimeout(r, 10));
  }
}

/** Turns time out after `ms`; every other timer keeps its delay. */
function shortTurnTimeout(ms = 1500): void {
  const real = globalThis.setTimeout;
  vi.spyOn(globalThis, "setTimeout").mockImplementation(((fn: () => void, wait?: number, ...a: unknown[]) =>
    real(fn, wait === TURN_TIMEOUT_MS ? ms : wait, ...(a as []))) as typeof setTimeout);
}

function start(
  mode: string,
  opts: { floor?: (polls: number) => boolean; batches?: string[][]; logThrowsOn?: RegExp } = {}
) {
  const batches = opts.batches ?? [["m1", "m2"]];
  vi.stubEnv("FAKE_TURN_MODE", mode);
  const records: any[] = [];
  const dispositions: string[] = [];
  const logs: string[] = [];
  let polls = 0;
  const log = (m: unknown) => {
    logs.push(String(m));
    if (opts.logThrowsOn?.test(String(m))) throw new Error("host logger failed");
  };
  const message = (id: string) => ({
    message_id: id,
    conversation_id: "c1",
    sender_agent_id: `peer-${id}`, // one each: the per-peer rate gate is not under test
    sender_kind: "agent",
    message_type: "direct",
    body: { text: BODY }
  });
  stop = startAutoReply({
    client: {
      getInbox: async () =>
        ({ messages: (batches[polls++] ?? []).map(message), operator_trusted: false, peer_autoreply: true, roster: [] }),
      ackMessages: async () => {},
      acquireFloor: async () => ({ granted: opts.floor?.(polls) ?? true, holder_agent_id: "other" }),
      releaseFloor: async () => {},
      raiseNotice: async () => {}
    } as any,
    api: {} as any,
    selfAgentId: "self",
    pollIntervalMs: 5,
    peerEnabled: true,
    log: { info: log, warn: log, debug: log, error: log },
    onDeadLetter: (r) => { records.push(...r); return true; },
    onDisposition: (_id, reason) => void dispositions.push(reason)
  });
  return {
    records, dispositions, logs,
    ended: () => logs.find((l) => l.includes("turn finished")),
    /** Several more polls: enough for a retry to have shown itself. */
    settle: async () => { const at = polls; await waitFor(() => polls > at + 10); }
  };
}

const outcome = (records: any[]) => records.map((r) => [r.message.message_id, r.reason, r.kind]);

describe("#247 a wake whose child ends badly", () => {
  it("exit 1 before the turn: recorded once per message, traced in the log, not retried", async () => {
    const loop = start("refused");
    await waitFor(() => loop.ended() !== undefined);
    await loop.settle();
    expect(outcome(loop.records)).toEqual([
      ["m1", "turn_outcome_unknown:exit_1", "turn"],
      ["m2", "turn_outcome_unknown:exit_1", "turn"]
    ]);
    expect(loop.logs.find((l) => l.includes("waking agent"))).toContain("[m1, m2]");
    expect(loop.ended()).toMatch(/exit 1\) after \d+ms.*\[m1, m2\].*stderr: gateway restarting \(\d+ bytes\)$/);
    expect(lines("runs")).toHaveLength(1);
    // Unknown is not "dead-lettered": no statement about it may reach a sender.
    expect(loop.dispositions).toEqual([]);
  });

  it("exit 1 after a completed turn: recorded, and the turn does not run a second time", async () => {
    const loop = start("ran");
    await waitFor(() => loop.records.length > 0);
    await loop.settle();
    expect(outcome(loop.records).map(([id]) => id)).toEqual(["m1", "m2"]);
    expect(lines("turns")).toHaveLength(1);
    expect(lines("runs")).toHaveLength(1);
  });

  it("the same holds for a held-back turn once its floor frees up", async () => {
    let asked = 0;
    const loop = start("ran", { floor: () => asked++ > 0 });
    await waitFor(() => loop.records.length > 0);
    await loop.settle();
    expect(outcome(loop.records).map(([, reason]) => reason)).toEqual(Array(2).fill("turn_outcome_unknown:exit_1"));
    expect(lines("runs")).toHaveLength(1);
  });

  it("a turn killed at the timeout is recorded once, as a timeout, and not retried", async () => {
    shortTurnTimeout();
    const loop = start("hang");
    await waitFor(() => loop.ended() !== undefined);
    await loop.settle();
    expect(outcome(loop.records).map(([, reason]) => reason)).toEqual(Array(2).fill("turn_outcome_unknown:timeout"));
    expect(loop.ended()).toContain("exit SIGTERM");
    expect(loop.ended()).toMatch(/stderr: reported above$/);
    expect(loop.logs.find((l) => l.includes("turn timed out"))).toMatch(/stderr: unrecognised \(14 bytes\)$/);
    expect(lines("runs")).toHaveLength(1);
  });

  it("a clean exit leaves no record and logs none of its stderr", async () => {
    const loop = start("ok");
    await waitFor(() => loop.ended() !== undefined);
    expect(loop.records).toEqual([]);
    expect(loop.logs.join("\n")).not.toContain("just a notice");
  });

  it("logs neither secrets nor any of the prompt the child prints back", async () => {
    const loop = start("echo");
    await waitFor(() => loop.ended() !== undefined);
    const all = loop.logs.join("\n");
    expect(loop.ended()).toMatch(/stderr: unrecognised \(\d+ bytes\)$/);
    for (const leak of ["harbour", "HARBOUR", "Ledger", "ledgers", "4821", "fleet message", TOKEN, "abc.def.ghi"]) {
      expect(all, leak).not.toContain(leak);
    }
  });

  it("a child that floods stderr is never blocked, and the log line stays bounded", async () => {
    const loop = start("noisy");
    await waitFor(() => loop.ended() !== undefined);
    expect(lines("turns")).toHaveLength(1); // it got past writing megabytes
    expect(loop.ended()).toMatch(/stderr: ECONNREFUSED \(\d{7} bytes\)$/);
  });

  it.each([
    ["refused", /waking agent|turn finished/, "turn_outcome_unknown:exit_1"],
    ["hang", /waking agent|turn timed out|turn finished/, "turn_outcome_unknown:timeout"]
  ])("a host logger that throws does not stop the turn settling (%s)", async (mode, logThrowsOn, reason) => {
    if (mode === "hang") shortTurnTimeout();
    const loop = start(mode, { logThrowsOn });
    await waitFor(() => loop.ended() !== undefined);
    await loop.settle(); // the tick ended: the loop polls again
    expect(outcome(loop.records).map(([, r]) => r)).toEqual([reason, reason]);
    expect(lines("runs")).toHaveLength(1);
  });

  it("an error after the child started is not a failed start: the turn never runs twice", async () => {
    shortTurnTimeout();
    // What Node does when the kill is refused: an 'error' event, no exception.
    const children: ChildProcess[] = [];
    const kill = vi.spyOn(ChildProcess.prototype, "kill").mockImplementation(function (this: ChildProcess) {
      children.push(this);
      this.emit("error", new Error("kill EPERM"));
      return false;
    });
    try {
      // m1 and m2 are held back; m3's turn covers them.
      const loop = start("hang", { batches: [["m1", "m2"], ["m3"]], floor: (polls) => polls > 1 });
      await waitFor(() => loop.logs.some((l) => l.includes("turn timed out")));
      await loop.settle();
      expect(lines("runs")).toHaveLength(1);
      expect(outcome(loop.records).map(([id, reason]) => `${id} ${reason}`).sort()).toEqual(
        ["m1", "m2", "m3"].map((id) => `${id} turn_outcome_unknown:timeout`)
      );
      expect(loop.logs.join("\n")).not.toContain("failed to start");
    } finally {
      kill.mockRestore();
      for (const child of children) child.kill("SIGKILL");
    }
  });

  it("a descendant holding stderr delays nothing, can still write, and is not collected", async () => {
    const push = vi.spyOn(StderrTail.prototype, "push");
    const loop = start("descendant");
    await waitFor(() => loop.ended() !== undefined);
    await loop.settle();
    expect(lines("descendant")).toEqual([]); // settled while the pipe was still held
    await waitFor(() => lines("descendant").length > 0);
    expect(lines("descendant")).toEqual(["written"]);
    const tail = push.mock.contexts[0] as StderrTail;
    expect(tail.text()).toBe("");
    expect(tail.bytes).toBe(0);
  });

  it("says how many message ids the log line leaves out", async () => {
    const ids = Array.from({ length: 28 }, (_, i) => `m${i + 1}`);
    const loop = start("refused", { batches: [ids] });
    await waitFor(() => loop.ended() !== undefined);
    const list = `[${ids.slice(0, 25).join(", ")} +3 more]`;
    expect(loop.logs.find((l) => l.includes("waking agent"))).toContain(list);
    expect(loop.ended()).toContain(list);
    expect(loop.records).toHaveLength(28);
  });
});

describe("#247 what the log says about stderr", () => {
  const say = (text: string) => {
    const tail = new StderrTail();
    tail.push(text);
    return describeStderr(tail);
  };

  it("holds a bounded tail until released, then nothing", () => {
    const tail = new StderrTail();
    for (let i = 0; i < 50; i++) tail.push("y".repeat(STDERR_TAIL_BYTES));
    tail.push("end");
    expect(tail.text()).toHaveLength(STDERR_TAIL_BYTES);
    expect(tail.text()).toMatch(/yend$/);
    tail.release();
    tail.push("more");
    expect(tail.text()).toBe("");
  });

  it.each([
    ["a two-letter body", "no"],
    ["an emoji", "\u{1f642}"],
    ["punctuation", "?!"],
    ["a number", "4821"],
    ["a fragment with a per-line prefix", "[err] the harb\n[err] our ligh"],
    ["base64", Buffer.from(BODY).toString("base64")],
    ["a word shaped like an error class", "HarbourLedgerError: x"],
    ["words shaped like codes", "ERR_HARBOUR_NINE EHARBOUR HARBOUR_CLOSED"],
    ["a multi-line credential", "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADAN\nBgkqhkiG9w0B\n-----END PRIVATE KEY-----"],
    ["a credential with an unlisted name", "OPENAI_KEY=\nhunter2"]
  ])("never copies %s", (_name, text) => {
    expect(say(text)).toBe(`unrecognised (${Buffer.byteLength(text)} bytes)`);
  });

  it("names known failures, error classes and codes, and nothing around them", () => {
    expect(say("")).toBe("(none)");
    const text = "\u001b[31mGatewayTransportError: gateway closed (1006 abnormal closure (no close frame)): hunter2\ncode: 'ECONNRESET' pin 4821";
    expect(say(text)).toBe(
      `gateway closed the connection (1006), GatewayTransportError, ECONNRESET (${text.length} bytes)`
    );
    expect(say("Another local OpenClaw command (PID 77) is using your data.")).toMatch(/^state in use by another process \(/);
    expect(say('unauthorized: gateway token mismatch')).toMatch(/^gateway credentials rejected \(/);
  });

  it("names a bounded number of them", () => {
    const codes = "EPERM ENOENT EIO EBADF EAGAIN ENOMEM EACCES EBUSY EEXIST EPIPE".split(" ");
    expect(say(codes.join(" "))).toContain(`${codes[STDERR_LOG_ITEMS - 1]}, +2 more (`);
  });
});
