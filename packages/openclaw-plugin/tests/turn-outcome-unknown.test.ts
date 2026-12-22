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
import { STDERR_LOG_ITEMS, STDERR_PIPE_CAP, STDERR_TAIL_BYTES, StderrTail, describeStderr } from "../src/child-stderr";

const ENTRY = fileURLToPath(new URL("./fixtures/fake-agent-entry.mjs", import.meta.url));
const TURN_TIMEOUT_MS = (FLOOR_TTL_SECONDS - 60) * 1000;
// Ends in words shaped like an error name and system codes: shape is not enough.
const BODY = "the harbour lights go out at nine\nbring \"both\" ledgers, pin 4821, HarbourLedgerError ERR_HARBOUR_NINE EHARBOUR";
const TOKEN = "swordfish-token";

let dir: string;
let realEntry: string;
const realNode = process.execPath;
let stops: (() => Promise<void>)[] = [];

beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), "ekho-247-"));
  realEntry = process.argv[1]!;
  process.argv[1] = ENTRY;
  vi.stubEnv("FAKE_TURN_DIR", dir);
  vi.stubEnv("FAKE_TOKEN", TOKEN);
});

afterEach(async () => {
  await Promise.all(stops.map((stop) => stop()));
  stops = [];
  process.argv[1] = realEntry;
  process.execPath = realNode;
  for (const pid of lines("pids")) kill(Number(pid));
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  fs.rmSync(dir, { recursive: true, force: true });
  for (const pipe of filler.splice(0)) pipeSet().delete(pipe);
  await waitFor(() => openPipes() === 0); // process-wide: the next test starts from none
});

const lines = (file: string): string[] => {
  const p = path.join(dir, file);
  return fs.existsSync(p) ? fs.readFileSync(p, "utf8").trim().split("\n") : [];
};

const kill = (pid: number): void => {
  try { process.kill(pid, "SIGKILL"); } catch { /* already gone */ }
};
const pipeSet = (): Set<unknown> => ((globalThis as any)[Symbol.for("ekho-adapter.open-stderr")] ??= new Set());
const openPipes = (): number => pipeSet().size;
/** Stand-ins for `n` open pipes, so that a test needs only a few real children. */
const filler: object[] = [];
const fillPipes = (n: number): void => {
  for (let i = 0; i < n; i++) filler.push({});
  for (const pipe of filler) pipeSet().add(pipe);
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
  opts: { floor?: (polls: number) => boolean; batches?: string[][]; logThrowsOn?: RegExp; startLoop?: typeof startAutoReply } = {}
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
  const stop = (opts.startLoop ?? startAutoReply)({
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
  stops.push(stop);
  return {
    records, dispositions, logs, stop,
    ended: () => logs.find((l) => l.includes("turn finished")),
    /** One more message, on the next poll; resolves to the line its turn's end logs. */
    wake: async (id: string): Promise<string> => {
      const line = () => logs.find((l) => l.includes("turn finished") && l.includes(`[${id}]`));
      batches[polls] = [id];
      await waitFor(() => line() !== undefined);
      return line()!;
    },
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

  it("stops capturing while too many stderr pipes are open, and resumes when one closes", async () => {
    fillPipes(STDERR_PIPE_CAP - 2);
    const loop = start("survivor", { batches: [] });
    for (const id of ["held1", "held2"]) {
      expect(await loop.wake(id)).toMatch(/stderr: gateway restarting \(\d+ bytes\)$/);
    }
    expect(openPipes()).toBe(STDERR_PIPE_CAP);
    expect(await loop.wake("capped")).toMatch(/exit 1\).*stderr: not captured \(16 turns' stderr pipes were already open\)$/);
    await loop.settle();
    expect(lines("runs")).toHaveLength(3); // once each
    expect(outcome(loop.records).at(-1)).toEqual(["capped", "turn_outcome_unknown:exit_1", "turn"]);
    expect(openPipes()).toBe(STDERR_PIPE_CAP);

    kill(Number(lines("pids")[0]));
    await waitFor(() => openPipes() < STDERR_PIPE_CAP);
    expect(await loop.wake("resumed")).toMatch(/stderr: gateway restarting \(\d+ bytes\)$/);
  }, 20_000);

  it("turns that overlap cannot pass the cap; those over it still run once, without capture", async () => {
    fillPipes(STDERR_PIPE_CAP - 2);
    const loops = ["a", "b", "c", "d"].map((id) => start("gated", { batches: [[id]] }));
    await waitFor(() => lines("runs").length === 4);
    expect(lines("turns")).toEqual([]); // none has ended
    expect(openPipes()).toBe(STDERR_PIPE_CAP);

    fs.writeFileSync(path.join(dir, "go"), "");
    await waitFor(() => loops.every((l) => l.ended() !== undefined));
    for (const loop of loops) await loop.settle();
    const ends = loops.map((l) => l.ended()!);
    expect(ends.filter((l) => l.includes("stderr: gateway restarting"))).toHaveLength(2);
    expect(ends.filter((l) => l.includes("stderr: not captured"))).toHaveLength(2);
    expect(lines("runs").sort()).toEqual(["a", "b", "c", "d"].map((id) => JSON.stringify([id])));
    expect(lines("turns")).toHaveLength(4);
    await waitFor(() => openPipes() === STDERR_PIPE_CAP - 2);
  }, 20_000);

  it("a stopped loop's child that is still alive counts against the loop that follows", async () => {
    fillPipes(STDERR_PIPE_CAP - 1);
    const first = start("gated", { batches: [["old"]] });
    await waitFor(() => lines("runs").length === 1);
    await first.stop(); // gives up waiting for the turn
    expect(first.ended()).toBeUndefined();
    expect(openPipes()).toBe(STDERR_PIPE_CAP);

    const second = start("refused", { batches: [] });
    expect(await second.wake("new")).toContain("stderr: not captured");
    fs.writeFileSync(path.join(dir, "go"), "");
    await waitFor(() => first.ended() !== undefined && openPipes() < STDERR_PIPE_CAP);
    expect(await second.wake("later")).toContain("stderr: gateway restarting");
    expect(lines("runs")).toHaveLength(3);
  }, 20_000);

  it("a survivor outlives the drain and the loop: still counted after a reload, still able to write", async () => {
    fillPipes(STDERR_PIPE_CAP - 2);
    const first = start("survivor", { batches: [] });
    for (const id of ["held1", "held2"]) await first.wake(id);
    await first.stop();
    expect(openPipes()).toBe(STDERR_PIPE_CAP);

    // A plugin reload evaluates a second copy of the module in the same process.
    vi.resetModules();
    const reloaded = await import("../src/autoreply");
    expect(reloaded.startAutoReply).not.toBe(startAutoReply);
    const second = start("refused", { batches: [], startLoop: reloaded.startAutoReply });
    expect(await second.wake("after")).toContain("stderr: not captured");

    fs.writeFileSync(path.join(dir, "write"), "");
    await waitFor(() => lines("survivor").length === 2);
    expect(lines("survivor")).toEqual(["written", "written"]);
    await waitFor(() => openPipes() === STDERR_PIPE_CAP - 2);
  }, 20_000);

  it("counts a timed-out turn's pipe while its child lives, and frees it when the child goes", async () => {
    shortTurnTimeout();
    const children: ChildProcess[] = [];
    const refuse = vi.spyOn(ChildProcess.prototype, "kill").mockImplementation(function (this: ChildProcess) {
      children.push(this);
      return false;
    });
    try {
      const loop = start("hang");
      await waitFor(() => loop.logs.some((l) => l.includes("turn timed out")));
      expect(openPipes()).toBe(1);
      refuse.mockRestore();
      children[0]!.kill("SIGKILL");
      await waitFor(() => loop.ended() !== undefined && openPipes() === 0);
    } finally {
      refuse.mockRestore();
      for (const child of children) child.kill("SIGKILL");
    }
  });

  it("a clean exit frees its pipe", async () => {
    const loop = start("ok");
    await waitFor(() => loop.ended() !== undefined && openPipes() === 0);
  });

  it.each([
    ["reports an error", "no-such-node", /turn failed to start: .*ENOENT/],
    ["throws", "no\0node", /turn spawn threw: /]
  ])("a spawn that %s is a failed start: no unknown outcome, no pipe counted, capture unaffected", async (_how, name, logged) => {
    fillPipes(STDERR_PIPE_CAP - 1); // one slot: a leaked one would end capture
    process.execPath = path.join(dir, name);
    // m1 is held back; m2's turn covers it but never starts.
    const loop = start("refused", { batches: [["m1"], ["m2"]], floor: (polls) => polls > 1 });
    await waitFor(() => loop.records.length > 0);
    await loop.settle();
    expect(loop.logs.join("\n")).toMatch(logged);
    expect(outcome(loop.records)).toEqual([["m1", "deferred_retry_spawn_failed", "deferred"]]); // as before #247
    expect(lines("runs")).toEqual([]);
    expect(openPipes()).toBe(STDERR_PIPE_CAP - 1);
    process.execPath = realNode;
    expect(await loop.wake("next")).toContain("stderr: gateway restarting");
  });

  it("stop() during a covering turn: one record per message, one run", async () => {
    const loop = start("slow", { batches: [["m1"], ["m2"]], floor: (polls) => polls > 1 });
    await waitFor(() => lines("runs").length > 0);
    expect(lines("turns")).toEqual([]); // still running
    await loop.stop();
    expect(outcome(loop.records).map(([id, reason]) => `${id} ${reason}`).sort()).toEqual(
      ["m1", "m2"].map((id) => `${id} turn_outcome_unknown:exit_1`)
    );
    expect(lines("runs")).toHaveLength(1);
    expect(lines("turns")).toHaveLength(1);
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
