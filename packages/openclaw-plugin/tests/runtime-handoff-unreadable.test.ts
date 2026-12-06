// #198-C: the hand-off store COUNTS the values it cannot read, for the existing
// reload hand-off warning. Count only: no content, no id, no dead-letter record,
// no disposition. Synthetic fixtures only; a fake client and a fake hand-off, no
// network, no state dir, no live registry (the process-wide one is per test run).
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("node:child_process", async () => {
  const { EventEmitter } = await import("node:events");
  return {
    spawn: () => {
      const child = new EventEmitter() as EventEmitter & { kill: () => void };
      child.kill = () => {};
      setTimeout(() => child.emit("exit", 0), 0);
      return child;
    }
  };
});

import { DEFERRED_MESSAGES_PER_CONV, startAutoReply } from "../src/autoreply";
import {
  RELOAD_HANDOFF_CAP,
  claimAgentRuntime,
  depositReloadHandoff,
  nextRuntimeGeneration,
  reloadHandoffCount,
  takeReloadHandoff,
  type ReloadHandoffEntry
} from "../src/runtime-registry";

const KEY = Symbol.for("ekho-adapter.runtime");
const NOW = 1_800_000_000_000;
const SECRET = "SECRET-BODY-must-never-be-logged";

function entry(over: Partial<ReloadHandoffEntry> = {}): ReloadHandoffEntry {
  return {
    owner: "conn-a",
    agentId: "agent_x",
    fromGeneration: 1,
    reason: "deferred_loop_stopped",
    conversationId: "c",
    message: { message_id: "m", conversation_id: "c" },
    firstDeferredAtMs: NOW - 1_000,
    depositedAtMs: NOW,
    ...over,
    fromEpoch: over.fromEpoch ?? over.fromGeneration ?? 1
  };
}

function holders() {
  const older = nextRuntimeGeneration();
  const newer = nextRuntimeGeneration();
  claimAgentRuntime("agent_x", { generation: newer, stop: () => {} });
  return { older, newer };
}
afterEach(() => {
  delete (globalThis as Record<symbol, unknown>)[KEY];
});

const store = () => (globalThis as unknown as Record<symbol, { reloadHandoffs: Map<string, unknown[]> }>)[KEY].reloadHandoffs;
const throwing = (base: Record<string, unknown>, field: string): unknown => {
  const copy: Record<string, unknown> = { ...base };
  delete copy[field];
  Object.defineProperty(copy, field, { enumerable: true, get() { throw new Error(`poisoned ${field}`); } });
  return copy;
};

describe("registry: unreadable count", () => {
  it("U1: a take counts stored values that are not entries, and still hands out the valid one", () => {
    const { older, newer } = holders();
    depositReloadHandoff([entry({ fromGeneration: older })], NOW);
    store().get("agent_x")!.unshift(null, 7, { message: SECRET }, throwing(entry({ fromGeneration: older }), "owner"));
    const got = takeReloadHandoff("agent_x", "conn-a", newer, newer, NOW);
    expect(got.taken).toHaveLength(1);
    expect(got.unreadable).toBe(4);
    expect(got.dropped).toEqual([]);
    expect(JSON.stringify(got)).not.toContain(SECRET);
  });

  it("U2: a take that met nothing unreadable is the same object as before: no unreadable field", () => {
    const { older, newer } = holders();
    depositReloadHandoff([entry({ fromGeneration: older })], NOW);
    const got = takeReloadHandoff("agent_x", "conn-a", newer, newer, NOW);
    expect(got).toEqual({ taken: got.taken, dropped: [] });
    expect("unreadable" in got).toBe(false);
  });

  it("U3: a deposit counts unreadable deposited values and stored ones; readable ones are kept exactly as before", () => {
    const { older } = holders();
    depositReloadHandoff([entry({ fromGeneration: older })], NOW);
    store().get("agent_x")!.unshift("junk");
    const bad = [null, { owner: "" }, throwing(entry({ fromGeneration: older }), "agentId")] as unknown as ReloadHandoffEntry[];
    const second = entry({ fromGeneration: older, message: { message_id: "m2", conversation_id: "c" } });
    const dropped = depositReloadHandoff([...bad, second], NOW);
    expect(dropped).toEqual([]); // nothing was pushed out by the bounds
    expect(dropped.unreadable).toBe(4); // 3 deposited + 1 stored
    expect(Object.keys(dropped)).toEqual([]); // not enumerable: the list is still a plain empty array
    expect(reloadHandoffCount("agent_x")).toBe(2);
  });

  it("U4: a deposit with nothing unreadable returns a list with no unreadable field", () => {
    const { older } = holders();
    const dropped = depositReloadHandoff([entry({ fromGeneration: older })], NOW);
    expect(dropped).toEqual([]);
    expect("unreadable" in dropped).toBe(false);
  });

  it("U5: the bounds still report overflow exactly as before when unreadable values are present", () => {
    const { older } = holders();
    const many = Array.from({ length: RELOAD_HANDOFF_CAP + 1 }, (_, i) =>
      entry({ fromGeneration: older, depositedAtMs: NOW - 10_000 + i, message: { message_id: `m${i}`, conversation_id: "c" } })
    );
    const dropped = depositReloadHandoff([null as unknown as ReloadHandoffEntry, ...many], NOW);
    expect(dropped).toHaveLength(1);
    expect(dropped[0].why).toBe("overflow");
    expect((dropped[0].entry.message as { message_id: string }).message_id).toBe("m0");
    expect(dropped.unreadable).toBe(1);
    expect(reloadHandoffCount("agent_x")).toBe(RELOAD_HANDOFF_CAP);
  });

  it("U6: a stored value that is not a list contributes nothing (its size is unknown); the take does not throw", () => {
    const { older, newer } = holders();
    depositReloadHandoff([entry({ fromGeneration: older })], NOW); // creates the store
    store().set("agent_x", "not a list" as unknown as unknown[]);
    const got = takeReloadHandoff("agent_x", "conn-a", newer, newer, NOW);
    expect(got).toEqual({ taken: [], dropped: [] });
  });
});

function peer(i: number, conv: string): any {
  return { message_id: `m${i}`, conversation_id: conv, sender_agent_id: `peer${i}`, sender_kind: "agent", message_type: "direct", body: { text: SECRET } };
}
async function waitFor(pred: () => boolean, timeoutMs = 4000): Promise<void> {
  const started = performance.now();
  while (!pred()) {
    if (performance.now() - started > timeoutMs) throw new Error("timed out waiting for the tick");
    await new Promise((r) => setTimeout(r, 5));
  }
}
function heldClient(first: unknown[]) {
  let served = 0;
  return {
    getInbox: async () =>
      served++ === 0 ? { messages: first, operator_trusted: false, peer_autoreply: true, roster: [] } : { messages: [] },
    ackMessages: async () => {},
    acquireFloor: async () => ({ granted: false, holder_agent_id: "agent_holder" }),
    releaseFloor: async () => {},
    raiseNotice: async () => {}
  };
}
const aEntry = (message: any) => ({
  owner: "own", agentId: "self", fromGeneration: 1, fromEpoch: 1, reason: "deferred_loop_stopped",
  conversationId: message.conversation_id, message, firstDeferredAtMs: Date.now(), depositedAtMs: Date.now()
});

function run(handoff: Record<string, unknown>, first: unknown[] = []) {
  const warns: string[] = [];
  const seen: Array<[string, string]> = [];
  const records: Array<Record<string, unknown>> = [];
  const stop = startAutoReply({
    client: heldClient(first), api: {} as any, selfAgentId: "self", pollIntervalMs: 5, peerEnabled: true,
    log: { warn: (m: string) => warns.push(m), info: () => {}, debug: () => {}, error: () => {} } as any,
    onDeadLetter: (r: any) => { records.push(...r); return true; },
    onDisposition: (id: string, reason: string) => { seen.push([id, reason]); },
    reloadHandoff: handoff,
    cacheContext: () => "own.gen1"
  } as any);
  return { warns, seen, records, stop };
}
const takeOnce = (result: Record<string, unknown>) => {
  let given = false;
  return {
    deposit: () => undefined,
    take: () => (given ? { taken: [], dropped: [] } : ((given = true), result)),
    noteServed: () => {}, servedBy: () => undefined, servedForgotten: () => undefined
  };
};

describe("autoreply: the existing hand-off warning carries the count", () => {
  it("W1: a take that met unreadable values and dropped nothing warns with the count only; no record, no disposition", async () => {
    const { warns, seen, records, stop } = run(takeOnce({ taken: [], dropped: [], unreadable: 2 }));
    try {
      await waitFor(() => warns.some((w) => w.includes("unreadable")));
    } finally {
      await stop();
    }
    expect(warns.find((w) => w.includes("unreadable"))).toBe("[ekho-autoreply] reload hand-off discarded 2 unreadable entries");
    expect(seen).toEqual([]);
    expect(records.filter((r) => String(r.reason).startsWith("reload_"))).toEqual([]);
  });

  it("W2: with a bounds drop as well, the existing line keeps its text and gains the count; the drop is recorded as before", async () => {
    const mine = aEntry(peer(3, "c3"));
    const { warns, seen, stop } = run(takeOnce({ taken: [], dropped: [{ entry: mine, why: "overflow" }], unreadable: 1 }));
    try {
      await waitFor(() => warns.some((w) => w.includes("dropped")));
    } finally {
      await stop();
    }
    expect(warns.find((w) => w.includes("dropped"))).toBe(
      "[ekho-autoreply] reload hand-off dropped 1 unclaimed msg(s) at its bounds (m3:overflow); they will get no turn; 1 unreadable hand-off entry discarded"
    );
    expect(seen).toEqual([["m3", "handoff_unclaimed"]]);
  });

  it("W3: with no unreadable count the warning line is byte-for-byte the existing one", async () => {
    const mine = aEntry(peer(3, "c3"));
    const { warns, stop } = run(takeOnce({ taken: [], dropped: [{ entry: mine, why: "overflow" }] }));
    try {
      await waitFor(() => warns.some((w) => w.includes("dropped")));
    } finally {
      await stop();
    }
    expect(warns.find((w) => w.includes("dropped"))).toBe(
      "[ekho-autoreply] reload hand-off dropped 1 unclaimed msg(s) at its bounds (m3:overflow); they will get no turn"
    );
  });

  it("W4: a count that is not a positive whole number is ignored: no warning at all", async () => {
    for (const bad of [0, -3, 1.5, Number.NaN, "5", null, {}]) {
      let taken = 0;
      const base = takeOnce({ taken: [], dropped: [], unreadable: bad });
      const handoff = { ...base, take: (...a: unknown[]) => { taken++; return (base.take as any)(...a); } };
      const { warns, stop } = run(handoff);
      try {
        await waitFor(() => taken > 0); // the fixture was consumed, not merely elapsed time
        await new Promise((r) => setTimeout(r, 20)); // let the tick finish reporting
      } finally {
        await stop();
      }
      expect(warns.filter((w) => w.includes("hand-off")), String(bad)).toEqual([]);
    }
  });

  it("W5: stop() deposit that meets unreadable values warns with the count; nothing else is added", async () => {
    const msgs = Array.from({ length: DEFERRED_MESSAGES_PER_CONV + 1 }, (_, i) => peer(i, "c-same"));
    const list: any = [];
    Object.defineProperty(list, "unreadable", { value: 3, enumerable: false });
    const handoff = { ...takeOnce({ taken: [], dropped: [] }), deposit: () => list };
    const { warns, records, stop } = run(handoff, msgs);
    try {
      await waitFor(() => records.some((r) => r.reason === "deferred_overflow_per_conv"));
    } finally {
      await stop();
    }
    expect(warns).toContain("[ekho-autoreply] reload hand-off discarded 3 unreadable entries");
    expect(warns.join("\n")).not.toContain(SECRET);
  });
  it("W6: a take whose optional unreadable getter throws still reports its bounds drop; the tick does not fail", async () => {
    const mine = aEntry(peer(3, "c3"));
    const result: Record<string, unknown> = { taken: [], dropped: [{ entry: mine, why: "overflow" }] };
    Object.defineProperty(result, "unreadable", { enumerable: true, get() { throw new Error("poisoned unreadable"); } });
    const { warns, seen, stop } = run(takeOnce(result));
    try {
      await waitFor(() => warns.some((w) => w.includes("dropped")));
    } finally {
      await stop();
    }
    expect(warns.find((w) => w.includes("dropped"))).toBe(
      "[ekho-autoreply] reload hand-off dropped 1 unclaimed msg(s) at its bounds (m3:overflow); they will get no turn"
    );
    expect(seen).toEqual([["m3", "handoff_unclaimed"]]);
    expect(warns.filter((w) => w.includes("tick failed") || w.includes("poisoned"))).toEqual([]);
  });

  it("W7: a deposit result whose unreadable getter throws is still reported as a bounds drop, not a deposit failure", async () => {
    const msgs = Array.from({ length: DEFERRED_MESSAGES_PER_CONV + 1 }, (_, i) => peer(i, "c-same"));
    const list: any = [{ entry: aEntry(peer(9, "c9")), why: "overflow" }];
    Object.defineProperty(list, "unreadable", { enumerable: false, get() { throw new Error("poisoned unreadable"); } });
    const handoff = { ...takeOnce({ taken: [], dropped: [] }), deposit: () => list };
    const { warns, seen, records, stop } = run(handoff, msgs);
    try {
      await waitFor(() => records.some((r) => r.reason === "deferred_overflow_per_conv"));
    } finally {
      await stop();
    }
    expect(warns.some((w) => w.includes("dropped 1 unclaimed msg(s) at its bounds (m9:overflow)"))).toBe(true);
    expect(warns.filter((w) => w.includes("deposit failed") || w.includes("poisoned"))).toEqual([]);
    expect(seen).toContainEqual(["m9", "handoff_unclaimed"]);
  });
});
