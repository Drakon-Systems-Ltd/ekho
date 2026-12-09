import "./setup"; // sets a temp EKHO_DB_PATH before db.ts's singleton is created
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import fs from "node:fs";
import path from "node:path";
import { createTestRelay, type TestRelay } from "./setup";

/**
 * #111 sender-status contract (documentation slice, Refs #111).
 *
 * Pins the meaning of an ack and of a recipient report as the sender can read
 * it. T1 to T4 retain behaviour the relay already has; they are not proof of a
 * change. T5 is the red-first documentation test.
 *
 * Narrow wording: an ack request that returned 200 means every listed id that
 * is the caller's own delivery is now `acked`. `updated` counts rows this
 * request moved. It does not say which ids. It is not a per-id proof.
 */
describe("#111 ack and recipient-report sender-status contract", () => {
  let relay: TestRelay;
  type Agent = { agent_id: string; secret: string };

  beforeEach(async () => { relay = await createTestRelay(); });
  afterEach(() => { relay.cleanup(); });

  const at = () => new Date().toISOString();
  async function direct(from: Agent, to: Agent) {
    const sent = await relay.agentRequest(from.agent_id, from.secret, "POST", "/v1/messages", {
      recipient: { kind: "agent", id: to.agent_id }, message_type: "direct", body: { text: "hello" },
      conversation_id: `ack-contract-${Math.random()}`, correlation_id: `ack-contract-${Math.random()}`
    });
    expect(sent.status).toBe(200);
    return sent.body.message_id as string;
  }
  const fetchInbox = (a: Agent) => relay.agentRequest(a.agent_id, a.secret, "GET", "/v1/inbox");
  const ack = (a: Agent, ids: string[]) => relay.agentRequest(a.agent_id, a.secret, "POST", "/v1/acks", {
    acks: ids.map((message_id) => ({ message_id, status: "received", received_at: at() }))
  });
  const deadLetter = (a: Agent, id: string, reason = "withheld_by_recipient") =>
    relay.agentRequest(a.agent_id, a.secret, "POST", "/v1/delivery-phases", {
      phases: [{ message_id: id, phase: "dead_lettered", at: at(), reason }]
    });
  async function status(sender: Agent, id: string) {
    const res = await relay.agentRequest(sender.agent_id, sender.secret, "GET", `/v1/messages/${id}/status`);
    expect(res.status).toBe(200);
    return res.body.deliveries[0] as Record<string, unknown>;
  }

  it("T1: one ack carrying an own id, another agent's id and an unknown id answers 200 with updated 1", async () => {
    const sender = await relay.enrollAgent("ack-c-sender");
    const b = await relay.enrollAgent("ack-c-b");
    const other = await relay.enrollAgent("ack-c-other");
    const own = await direct(sender, b);
    const foreign = await direct(sender, other);
    await fetchInbox(b);
    await fetchInbox(other);

    const res = await ack(b, [own, foreign, "msg_unknown_id"]);
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ updated: 1 });
    expect((await status(sender, own)).status).toBe("acked");
    expect((await status(sender, foreign)).status).toBe("delivered");

    // The same agent cannot report on the two ids that were not its own.
    for (const id of [foreign, "msg_unknown_id"]) {
      expect((await deadLetter(b, id)).body).toEqual({ recorded: 0, refused: 1 });
    }
    expect(await status(sender, foreign)).toMatchObject({ adapter_dead_lettered_at: null, adapter_dead_letter_reason: null });
  });

  it("T2: a repeat ack of an acked id answers 200 with updated 0 and leaves the row unchanged", async () => {
    const sender = await relay.enrollAgent("ack-c2-sender");
    const b = await relay.enrollAgent("ack-c2-b");
    const id = await direct(sender, b);
    await fetchInbox(b);
    expect((await ack(b, [id])).body).toEqual({ updated: 1 });
    const first = await status(sender, id);
    const again = await ack(b, [id]);
    expect(again.status).toBe(200);
    expect(again.body).toEqual({ updated: 0 });
    expect(await status(sender, id)).toEqual(first);
  });

  it("T3: a recipient report on a fetched, not-acked delivery is recorded and the sender sees delivered with the reason", async () => {
    const sender = await relay.enrollAgent("ack-c3-sender");
    const b = await relay.enrollAgent("ack-c3-b");
    const id = await direct(sender, b);
    await fetchInbox(b);
    expect((await deadLetter(b, id)).body).toEqual({ recorded: 1, refused: 0 });
    const d = await status(sender, id);
    expect(d.status).toBe("delivered");
    expect(d.acked_at).toBeNull();
    expect(d.adapter_dead_letter_reason).toBe("withheld_by_recipient");
    expect(d.adapter_dead_lettered_at).not.toBeNull();
  });

  it("T4: an ack after a recipient report sets acked and leaves the reason and its time unchanged", async () => {
    const sender = await relay.enrollAgent("ack-c4-sender");
    const b = await relay.enrollAgent("ack-c4-b");
    const id = await direct(sender, b);
    await fetchInbox(b);
    await deadLetter(b, id);
    const before = await status(sender, id);
    expect((await ack(b, [id])).body).toEqual({ updated: 1 });
    const after = await status(sender, id);
    expect(after.status).toBe("acked");
    expect(after.adapter_dead_letter_reason).toBe(before.adapter_dead_letter_reason);
    expect(after.adapter_dead_lettered_at).toBe(before.adapter_dead_lettered_at);
  });

  it("T5: openapi.yaml states what `updated` and the recipient-reported fields mean", () => {
    const yaml = fs.readFileSync(path.join(__dirname, "..", "..", "..", "openapi.yaml"), "utf8").replace(/\s+/g, " ").toLowerCase();
    expect(yaml).toContain("a count of this caller's own delivery rows that this request moved to `acked`");
    expect(yaml).toContain("does not say which ids");
    expect(yaml).toContain("a 200 means every listed id that is the caller's own delivery is now `acked`");
    expect(yaml).toContain("recipient-reported, first write wins");
    expect(yaml).toContain("whether or not the delivery was acked");
    expect(yaml).toContain("absence does not prove a turn ran");
  });
});
