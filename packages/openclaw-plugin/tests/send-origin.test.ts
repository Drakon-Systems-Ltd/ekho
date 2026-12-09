import { describe, it, expect, beforeEach, vi } from "vitest";
import { EKHO_ORIGIN_STAMP } from "../src/autoreply";

/**
 * End-to-end wiring proof for #17: the metadata that actually reaches
 * client.sendMessage carries origin_session_id when — and only when — the host's
 * tool context supplied a session identity.
 *
 * The relay is never touched: connection.js is mocked, so ekho_send runs against
 * a fake client that records the wire payload. The host is stood in for by
 * tests/stubs/openclaw-plugin-entry.ts (aliased in vitest.config.ts) plus this
 * file's fake api.registerTool: the plugin registers factory tools as a
 * function of the toolContext (src/tool-entry.ts), which is the only place
 * sessionKey/sessionId exist.
 */

const sentPayloads: Array<Record<string, unknown>> = [];
// A fixture failure for the next sendMessage calls (null = succeed).
let sendFailure: Error | null = null;

vi.mock("../src/connection.js", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/connection.js")>();
  return {
    ...actual,
    // No fleetId => the best-effort signing block is skipped (as on an unsigned agent).
    ensureConnected: async () => ({
      client: {
        sendMessage: async (payload: Record<string, unknown>) => {
          sentPayloads.push(payload);
          if (sendFailure) throw sendFailure;
          return { message_id: "msg_1" };
        },
        uploadAttachment: async () => ({ id: "att_1" })
      },
      credentials: { agentId: "agent_self", secret: "s", relayBaseUrl: "http://relay.test", fleetId: "" }
    }),
    getEkhoIdentity: () => null
  };
});

type ToolLike = {
  name: string;
  description: string;
  parameters: unknown;
  execute: (toolCallId: string, params: unknown) => Promise<{ content: Array<{ text: string }>; details: unknown }>;
};

/**
 * Register the plugin against a fake host and hand back ekho_send's factory —
 * the same function object the gateway would call with its tool context.
 */
async function ekhoSendFactory(): Promise<(toolContext: unknown) => ToolLike> {
  const plugin = (await import("../src/index.js")).default;
  const registered: Array<{ tool: unknown; opts?: { name?: string } }> = [];
  plugin.register({
    pluginConfig: {}, // no relayBaseUrl => no startup connect
    logger: { info: () => {}, warn: () => {}, error: () => {}, debug: () => {} },
    registerTool: (tool: unknown, opts?: { name?: string }) => registered.push({ tool, opts })
  } as never);

  const entry = registered.find((r) => r.opts?.name === "ekho_send");
  expect(entry, "ekho_send was not registered").toBeTruthy();
  expect(typeof entry!.tool, "ekho_send must register as a factory to see the session").toBe("function");
  return entry!.tool as (toolContext: unknown) => ToolLike;
}

async function sendWith(toolContext: unknown) {
  const tool = (await ekhoSendFactory())(toolContext);
  const result = await tool.execute("call_1", { recipient_agent_id: "agent_b", message: "hi" });
  return { result, payload: sentPayloads.at(-1)! };
}

describe("ekho_send origin stamping (#17)", () => {
  beforeEach(() => {
    sentPayloads.length = 0;
  });

  it("stamps the host's sessionKey on the outbound send", async () => {
    const { payload } = await sendWith({ sessionKey: "sk_stable", sessionId: "uuid_ephemeral" });
    expect(payload.metadata).toEqual({
      ekho_origin: EKHO_ORIGIN_STAMP,
      origin_session_id: "sk_stable"
    });
  });

  it("falls back to sessionId when the host exposes only that", async () => {
    const { payload } = await sendWith({ sessionId: "uuid_ephemeral" });
    expect(payload.metadata).toEqual({
      ekho_origin: EKHO_ORIGIN_STAMP,
      origin_session_id: "uuid_ephemeral"
    });
  });

  it("omits origin_session_id when the host supplies no session identity", async () => {
    for (const ctx of [{}, undefined, { sessionKey: "", sessionId: "  " }]) {
      sentPayloads.length = 0;
      const { payload } = await sendWith(ctx);
      expect(payload.metadata).toEqual({ ekho_origin: EKHO_ORIGIN_STAMP });
    }
  });

  it("keeps the rest of the send unchanged by the factory move", async () => {
    const { result, payload } = await sendWith({ sessionKey: "sk_stable" });
    expect(payload.recipient).toEqual({ kind: "agent", id: "agent_b" });
    expect(payload.body).toEqual({ text: "hi" });
    expect(payload.message_type).toBe("direct");
    // A factory tool wraps its own result: same JSON text + details the host's
    // execute wrapper produced before the move.
    expect(JSON.parse(result.content[0].text)).toMatchObject({ sent: true, message_id: "msg_1" });
    expect(result.details).toMatchObject({ sent: true, message_id: "msg_1" });
  });

  it("registers the factory tool under the same name/description the host catalogued", async () => {
    const tool = (await ekhoSendFactory())({ sessionKey: "sk_stable" });
    expect(tool.name).toBe("ekho_send");
    expect(tool.description).toContain("Send a message to another agent in your fleet");
    expect(tool.parameters).toBeTruthy();
  });
});

describe("ekho_send leaves room classification to the relay (#243)", () => {
  beforeEach(() => {
    sentPayloads.length = 0;
    sendFailure = null;
  });

  it("sends a direct reply under any conversation id as an agent recipient, with no local refusal", async () => {
    const tool = (await ekhoSendFactory())({});
    await tool.execute("c", { recipient_agent_id: "agent_b", conversation_id: "room_looks_like_one", message: "hi" });
    expect(sentPayloads.at(-1)).toMatchObject({
      recipient: { kind: "agent", id: "agent_b" },
      conversation_id: "room_looks_like_one"
    });
  });

  it("still routes a legitimate room send to the group recipient", async () => {
    const tool = (await ekhoSendFactory())({});
    await tool.execute("c", { room_id: "room_fresh", message: "into the room" });
    expect(sentPayloads.at(-1)).toMatchObject({
      recipient: { kind: "group", id: "room_fresh" },
      conversation_id: "room_fresh"
    });
  });

  it("leaves DMs (agent recipient, plain or no conversation_id) unchanged", async () => {
    const tool = (await ekhoSendFactory())({});
    await tool.execute("c", { recipient_agent_id: "agent_b", conversation_id: "conv_dm", message: "hi" });
    expect(sentPayloads.at(-1)).toMatchObject({ recipient: { kind: "agent", id: "agent_b" }, conversation_id: "conv_dm" });
    await tool.execute("c", { recipient_agent_id: "agent_b", message: "hi" });
    expect(sentPayloads.at(-1)).toMatchObject({ recipient: { kind: "agent", id: "agent_b" } });
  });

  // The relay's exact text (relay db.ts), as the SDK client throws it.
  const mismatch = (cid: string) =>
    "Ekho request failed for /v1/messages: 400 " +
    JSON.stringify({
      error:
        `recipient/conversation mismatch: conversation ${cid} is a room \u2014 ` +
        'a "agent" recipient must use recipient.kind "group" (id = the room id) to post into it'
    });

  it("rewrites the relay's room mismatch into a room_id instruction and does not resend", async () => {
    sendFailure = new Error(mismatch("conv_r"));
    const tool = (await ekhoSendFactory())({});
    const err = await tool
      .execute("c", { recipient_agent_id: "agent_b", conversation_id: "conv_r", message: "hi" })
      .catch((e: Error) => e);
    expect(String(err.message)).toContain('resend with room_id="conv_r"');
    expect(err.message).toContain("a direct message cannot be sent into it");
    expect(err.message).toContain("If you are a member");
    expect(err.message).toContain("The message was not delivered.");
    expect(err.message).not.toContain("Nothing was sent");
    // Exactly one attempt reached the client; the audience was never widened.
    expect(sentPayloads).toHaveLength(1);
    expect(sentPayloads[0]).toMatchObject({ recipient: { kind: "agent", id: "agent_b" } });
  });

  it("does not rewrite an extension denial whose reason quotes the mismatch phrase", async () => {
    sendFailure = new Error(
      'Ekho request failed for /v1/messages: 403 {"error":"denied by extension: recipient/conversation mismatch in policy"}'
    );
    const tool = (await ekhoSendFactory())({});
    await expect(
      tool.execute("c", { recipient_agent_id: "agent_b", conversation_id: "conv_r", message: "hi" })
    ).rejects.toThrow(/denied by extension/);
    expect(sentPayloads).toHaveLength(1);
  });

  it("does not rewrite a mismatch that names a different conversation", async () => {
    sendFailure = new Error(mismatch("conv_other"));
    const tool = (await ekhoSendFactory())({});
    await expect(
      tool.execute("c", { recipient_agent_id: "agent_b", conversation_id: "conv_r", message: "hi" })
    ).rejects.toThrow(/conv_other/);
  });

  it("passes any other relay error through unchanged", async () => {
    sendFailure = new Error("Ekho request failed for /v1/messages: 400 recipient not found");
    const tool = (await ekhoSendFactory())({});
    await expect(
      tool.execute("c", { recipient_agent_id: "agent_b", conversation_id: "conv_dm", message: "hi" })
    ).rejects.toThrow(/recipient not found/);
  });
});
