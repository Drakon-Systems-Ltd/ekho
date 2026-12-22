// #247: a wake whose child ends badly leaves a trace and is never run again.
// Real child processes: the poll loop spawns tests/fixtures/fake-agent-entry.mjs
// where it would spawn the gateway's own entry script.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { startAutoReply, FLOOR_TTL_SECONDS } from "../src/autoreply";
import { STDERR_LOG_CHARS, STDERR_TAIL_BYTES, StderrTail, describeStderr } from "../src/child-stderr";

const ENTRY = fileURLToPath(new URL("./fixtures/fake-agent-entry.mjs", import.meta.url));
const TURN_TIMEOUT_MS = (FLOOR_TTL_SECONDS - 60) * 1000;
const BODY = "the harbour lights go out at nine\nbring \"both\" ledgers, pin 4821";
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

function start(mode: string, opts: { floor?: () => boolean } = {}) {
  vi.stubEnv("FAKE_TURN_MODE", mode);
  const records: any[] = [];
  const dispositions: string[] = [];
  const logs: string[] = [];
  let polls = 0;
  const log = (m: unknown) => void logs.push(String(m));
  const message = (id: string) => ({
    message_id: id,
    conversation_id: "c1",
    sender_agent_id: "peer1",
    sender_kind: "agent",
    message_type: "direct",
    body: { text: BODY }
  });
  stop = startAutoReply({
    client: {
      getInbox: async () =>
        polls++ === 0
          ? { messages: [message("m1"), message("m2")], operator_trusted: false, peer_autoreply: true, roster: [] }
          : { messages: [], peer_autoreply: true },
      ackMessages: async () => {},
      acquireFloor: async () => ({ granted: opts.floor?.() ?? true, holder_agent_id: "other" }),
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
    expect(loop.ended()).toMatch(/exit 1\) after \d+ms.*\[m1, m2\].*stderr: Error: gateway said no$/);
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
    const real = globalThis.setTimeout;
    vi.spyOn(globalThis, "setTimeout").mockImplementation(((fn: () => void, ms?: number, ...a: unknown[]) =>
      real(fn, ms === TURN_TIMEOUT_MS ? 1500 : ms, ...(a as []))) as typeof setTimeout);
    const loop = start("hang");
    await waitFor(() => loop.ended() !== undefined);
    await loop.settle();
    expect(outcome(loop.records).map(([, reason]) => reason)).toEqual(Array(2).fill("turn_outcome_unknown:timeout"));
    expect(loop.ended()).toContain("exit SIGTERM");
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
    expect(loop.ended()).toContain("0b8f2f0e-1c1d-4b52-9a55-0f3e5a6b7c8d"); // the rest is still useful
    for (const leak of ["harbour", "ledgers", "4821", "fleet message", TOKEN, "abc.def.ghi"]) {
      expect(all, leak).not.toContain(leak);
    }
  });

  it("a child that floods stderr is never blocked, and the log line stays bounded", async () => {
    const loop = start("noisy");
    await waitFor(() => loop.ended() !== undefined);
    expect(lines("turns")).toHaveLength(1); // it got past writing megabytes
    expect(loop.ended()).toContain("last word");
    expect(loop.ended()).not.toContain("head-secret");
    expect(loop.ended()!.length).toBeLessThan(STDERR_LOG_CHARS + 400);
  });
});

describe("#247 stderr extract", () => {
  const say = (text: string, prompt = "", bodies: string[] = [], env = {}) => {
    const tail = new StderrTail();
    tail.push(text);
    return describeStderr(tail, prompt, bodies, env);
  };

  it("holds a bounded tail and drops the line it cut", () => {
    const tail = new StderrTail();
    for (let i = 0; i < 50; i++) tail.push("y".repeat(STDERR_TAIL_BYTES));
    expect(tail.text()).toBe("");
    tail.push("yy\nend\n");
    expect(tail.text()).toBe("end\n");
  });

  it("bounds what it holds and what it logs when every line is short", () => {
    const tail = new StderrTail();
    for (let i = 0; i < 5000; i++) tail.push(`line ${i}\n`);
    expect(tail.text().length).toBeLessThanOrEqual(STDERR_TAIL_BYTES);
    const out = describeStderr(tail, "", [], {});
    expect(out.length).toBeLessThanOrEqual(STDERR_LOG_CHARS);
    expect(out).toMatch(/line 4999$/);
  });

  it("withholds a short body, a wrapped one and a JSON-escaped one", () => {
    expect(say("bad input 4821\nother", "", ["4821"])).toBe("[line withheld: repeats the prompt] | other");
    expect(say("the harb\nour ligh\nts\nother", "", [BODY])).not.toMatch(/harb|ligh/);
    expect(say(JSON.stringify("née à Orléans").replace(/[é à]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`), "", ["née à Orléans"]))
      .toBe("[line withheld: repeats the prompt]");
  });

  it("redacts credential shapes and strips terminal control codes", () => {
    const out = say(
      `\u001b[31mred\u001b[0m\n{"password": "a b c"}\nhttps://bob:pw@host/x\n--auth-token zzz\nkey sk-abcdefghijkl\nblob ${"aB3".repeat(12)}\nenv hunter-two`,
      "", [], { MY_SECRET: "hunter-two" }
    );
    expect(out).toContain("red |");
    for (const leak of ["\u001b", "a b c", "bob", "zzz", "sk-abc", "aB3", "hunter-two"]) expect(out, leak).not.toContain(leak);
  });
});
