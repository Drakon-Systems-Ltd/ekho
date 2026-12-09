import crypto from "node:crypto";
import fs from "node:fs";
import type { EkhoAgentClient } from "@drakon-systems/ekho-sdk";
import { Type } from "typebox";
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { defineToolEntry, jsonToolResult, type ToolPluginEntry } from "./tool-entry.js";
import {
  activateRuntime,
  connectedInboxContext,
  ensureConnected,
  listenerUp,
  getEkhoIdentity,
  noteObservedModel,
  noteModelCallEnded,
  seedConfigModelFromOpenClawConfig,
  rebindAutoReply,
  shutdown,
  type EkhoPluginConfig
} from "./connection.js";
import { registerModelCallHooks } from "./model-call-hooks.js";
import { boundedChildMessageIds, CHILD_MESSAGE_IDS_ENV, effectiveConversationBudget, getCachedInbox, normalizeTurnBudget } from "./autoreply.js";
import { buildSendMetadata, resolveOriginSessionId } from "./origin.js";
import { buildSignedSendFields } from "./verification.js";
import { inboxMessageView } from "./inbox-trust.js";
import { buildStatusField, logBuildIdentity } from "./build-info.js";

import {
  ATTACHMENT_MAX_BYTES,
  ATTACHMENT_MAX_PER_MESSAGE,
  attachmentLocalPath,
  attachmentsDownloadDir,
  readUploadFile,
  sanitizeFilename
} from "./attachments.js";

/** Attachment metadata as the relay surfaces it on an inbox message (never bytes). */
interface InboxAttachmentMeta {
  id: string;
  filename: string;
  mime: string;
  size_bytes: number;
}

/** What the agent sees per attachment after we download it to disk. */
interface LocalAttachment {
  id: string;
  filename: string;
  mime: string;
  size_bytes: number;
  local_path: string;
}

/**
 * For each inbox message, download its attachments to the scoped local dir and
 * return a parallel array (index-aligned to `messages`) of the local attachment
 * descriptors. Each download is wrapped in try/catch so a single failure (bad
 * id, oversize, network) drops just that attachment and never fails the whole
 * inbox read. Already-present files are not re-downloaded (id-keyed path).
 */
/** An advertised attachment that could not be fetched (#114). Never carries error text. */
export interface UnavailableAttachment {
  id: string;
  filename: string;
  reason: "download-failed" | "too-large";
}

export async function resolveLocalAttachments(
  messages: Array<Record<string, unknown>>,
  client: EkhoAgentClient,
  config?: { stateDir?: string },
  deliveredOnly = false
): Promise<{ attachments: LocalAttachment[][]; unavailable: UnavailableAttachment[][] }> {
  const dir = attachmentsDownloadDir(config);
  let dirReady = false;
  const ensureDir = () => {
    if (!dirReady) {
      fs.mkdirSync(dir, { recursive: true });
      dirReady = true;
    }
  };

  const unavailable: UnavailableAttachment[][] = messages.map(() => []);
  const attachments = await Promise.all(
    messages.map(async (m, mi) => {
      const metas = Array.isArray(m.attachments) ? (m.attachments as InboxAttachmentMeta[]) : [];
      const out: LocalAttachment[] = [];
      for (const meta of metas) {
        if (!meta || typeof meta.id !== "string") continue;
        // Size guard mirrors the upload cap — never write more than the cap to disk.
        if (typeof meta.size_bytes === "number" && meta.size_bytes > ATTACHMENT_MAX_BYTES) {
          unavailable[mi].push({ id: meta.id, filename: sanitizeFilename(typeof meta.filename === "string" ? meta.filename : meta.id), reason: "too-large" });
          continue;
        }
        const filename = sanitizeFilename(typeof meta.filename === "string" ? meta.filename : meta.id);
        const localPath = attachmentLocalPath(meta.id, filename, config);
        const miss = (reason: UnavailableAttachment["reason"]) => unavailable[mi].push({ id: meta.id, filename, reason });
        try {
          if (deliveredOnly || !fs.existsSync(localPath)) {
            const { bytes } = deliveredOnly
              ? await client.downloadDeliveredAttachment(String(m.message_id), meta.id)
              : await client.downloadAttachment(meta.id);
            if (bytes.length > ATTACHMENT_MAX_BYTES) { miss("too-large"); continue; } // defence: trust decoded length too
            ensureDir();
            fs.writeFileSync(localPath, bytes, { mode: 0o600 });
          }
          out.push({
            id: meta.id,
            filename,
            mime: typeof meta.mime === "string" ? meta.mime : "application/octet-stream",
            size_bytes: typeof meta.size_bytes === "number" ? meta.size_bytes : 0,
            local_path: localPath
          });
        } catch {
          // One bad attachment must not fail the inbox read, but it is reported
          // (reason only, no error text) instead of vanishing (#114).
          miss("download-failed");
        }
      }
      return out;
    })
  );
  return { attachments, unavailable };
}

const EKHO_SEND_DESCRIPTION =
  "Send a message to another agent in your fleet via the Ekho relay. Use this to delegate a task, ask a question, hand off work, or coordinate. Set recipient_agent_id to 'broadcast' to reach the whole fleet. To post into a topic room (see ekho_open_room), set room_id instead — the message goes to every room member.";

const EKHO_SEND_PARAMETERS = Type.Object({
  recipient_agent_id: Type.Optional(Type.String({ description: "Ekho agent_id of the recipient, or 'broadcast' for the whole fleet. Omit when sending to a room (use room_id)." })),
  room_id: Type.Optional(Type.String({ description: "Send to a topic room: its members all receive the message. Takes precedence over recipient_agent_id." })),
  message: Type.String({ description: "The message text to send." }),
  conversation_id: Type.Optional(Type.String({ description: "Existing conversation id to thread under (optional; ignored when room_id is set — the room is the conversation)." })),
  attachment_paths: Type.Optional(
    Type.Array(Type.String(), {
      description:
        "File(s) to attach, from the Ekho outbox directory only (plugin config outboxDir, else EKHO_OUTBOX_DIR, else ~/ekho-outbox): copy a file there first, then pass its path or its name relative to the outbox. Anything outside the outbox, hidden files and credential files are refused. Each is read, base64-encoded, and uploaded; must be an allowed type (images png/jpg/gif/webp, or pdf/txt/md/csv/json) under the 25 MiB size cap. Max 10 per message."
    })
  )
});

interface EkhoSendParams {
  recipient_agent_id?: string;
  room_id?: string;
  message: string;
  conversation_id?: string;
  attachment_paths?: string[];
}

/** True only for the relay's own room-mismatch answer to THIS send: a 400 whose
 *  error text starts with `recipient/conversation mismatch` and names the
 *  conversation id that was sent. The SDK client throws
 *  `Ekho request failed for <route>: <status> <body>`; anything else (an
 *  extension's 403 denial, another conversation's mismatch) is not a match. */
function isRoomMismatchError(err: unknown, conversationId: string): boolean {
  if (!(err instanceof Error)) return false;
  const m = /^Ekho request failed for \S+: (\d{3}) ([\s\S]*)$/.exec(err.message);
  if (!m || m[1] !== "400") return false;
  try {
    const text = (JSON.parse(m[2] as string) as { error?: unknown } | null)?.error;
    return (
      typeof text === "string" &&
      text.startsWith("recipient/conversation mismatch") &&
      text.includes(`conversation ${conversationId} `)
    );
  } catch {
    return false;
  }
}

/**
 * The ekho_send body. Lives outside the tool definition because ekho#17 needs the
 * factory form (below) to see the host's session identity; `originSessionId` is
 * whatever the host actually supplied, or undefined.
 */
async function executeEkhoSend(
  { recipient_agent_id, room_id, message, conversation_id, attachment_paths }: EkhoSendParams,
  config: EkhoPluginConfig,
  originSessionId?: string
) {
  const roomId = typeof room_id === "string" ? room_id.trim() : "";
  if (!roomId && !recipient_agent_id) {
    throw new Error("provide recipient_agent_id (an agent id or 'broadcast') or room_id");
  }
  const { client, credentials } = await ensureConnected(config);
  // A room send threads under the room id (the room IS the conversation);
  // otherwise use the supplied conversation id or mint a fresh one.
  const conversationId = roomId || conversation_id || `oc-${Date.now()}`;
  const stamp = `oc-${Date.now()}`;

  // Upload any attachments first; collect their server-issued ids to bind
  // into the (HMAC-signed) message body as body.attachments. Validate the
  // count + each file locally for a fast, clear error — the relay is still
  // authoritative and re-checks everything.
  const paths = Array.isArray(attachment_paths) ? attachment_paths : [];
  if (paths.length > ATTACHMENT_MAX_PER_MESSAGE) {
    throw new Error(`too many attachments (${paths.length}); max ${ATTACHMENT_MAX_PER_MESSAGE} per message`);
  }
  // Every path passes the outbox checks before anything is uploaded.
  const files = paths.map((p) => readUploadFile(p, config));
  const attachmentIds: string[] = [];
  for (const { bytes, mime, filename } of files) {
    const up = await client.uploadAttachment({ filename, mime, dataBase64: bytes.toString("base64") });
    attachmentIds.push(up.id);
  }

  const recipient =
    roomId
      ? { kind: "group", id: roomId }
      : recipient_agent_id === "broadcast"
      ? { kind: "broadcast" }
      : { kind: "agent", id: recipient_agent_id };
  const sendPayload: Record<string, unknown> = {
    recipient,
    message_type: "direct",
    // body.attachments rides inside the signed body — the relay binds it to
    // the message and validates ownership against this agent.
    body: { text: message, ...(attachmentIds.length ? { attachments: attachmentIds } : {}) },
    // Stamp every agent send so peers' auto-reply loops (and ours) can tell
    // a machine reply from a human/operator one and avoid echo ping-pong.
    // #17: carry the originating session too, when the host exposes one, so a
    // sibling session on this box can tell its own sends from another's.
    metadata: buildSendMetadata(originSessionId),
    conversation_id: conversationId,
    correlation_id: stamp
  };

  // Best-effort: sign the outbound message so recipients can verify it's us.
  try {
    const ident = getEkhoIdentity();
    if (ident && credentials.fleetId) {
      Object.assign(
        sendPayload,
        buildSignedSendFields({
          identity: ident,
          fleetId: credentials.fleetId,
          selfAgentId: credentials.agentId,
          recipient,
          conversationId,
          bodyText: message,
          nonce: crypto.randomBytes(16).toString("base64url"),
          sentAt: new Date().toISOString(),
          // v2 (#9): bind what the relay could otherwise relabel/swap.
          messageType: "direct",
          priority: "normal",
          attachments: attachmentIds
        })
      );
    }
  } catch {
    /* unsigned send is still valid (graceful) */
  }

  let result;
  try {
    result = await client.sendMessage(sendPayload as Parameters<typeof client.sendMessage>[0]);
  } catch (err) {
    // The relay, not this plugin, knows whether a conversation is a room. When
    // it rejects a direct send for that reason, say how to resend. Never resend
    // here: that would widen the audience from one peer to every room member
    // without the agent choosing it (#243).
    if (!roomId && conversationId && isRoomMismatchError(err, conversationId)) {
      throw new Error(
        `conversation_id "${conversationId}" is a room, and a direct message cannot be sent into it. ` +
          `If you are a member, resend with room_id="${conversationId}"; the message then goes to every member. ` +
          "The message was not delivered."
      );
    }
    throw err;
  }
  return {
    sent: true,
    message_id: result.message_id,
    conversation_id: conversationId,
    ...(roomId ? { room_id: roomId } : {}),
    attachments: attachmentIds
  };
}

/**
 * Ekho relay adapter for OpenClaw.
 *
 * Gives the agent two tools to coordinate with the rest of an Ekho fleet:
 *   - ekho_send:  message another agent or a topic room (delegate, ask, coordinate) + attach files
 *   - ekho_open_room: open a named topic room and continue a multi-step thread there
 *   - ekho_inbox: read pending messages from other agents (+ download attachments)
 *
 * On startup (and again lazily on first tool use) it enrolls (or loads saved
 * credentials) and starts a background heartbeat so the agent appears healthy
 * in the operator console without having to call a tool first. All identity
 * (relay URL, fleet, token) comes from per-agent config — nothing is hardcoded.
 */
// #152: one entry per register() on THIS module copy. A host lifecycle
// re-apply can register a new plugin instance on the same module copy and only
// then dispose the old one; the old instance's unload hooks must not stop the
// runtime the newer registration now owns.
let registrationEpoch = 0;
let currentRegistration: { epoch: number; api: OpenClawPluginApi } | null = null;
const staleUnloads = new Map<number, Promise<void>>();
const LISTENER_WARNING =
  "The heartbeat/listener is not running in this process; roster and messages are a stale cache, and sends may be refused if the relay quarantines the agent.";

// Annotated so the published dist/index.d.ts names the entry's type by
// reference to the host's own definePluginEntry, not as a shape copied from
// this package's ambient stand-in for the SDK.
const plugin: ToolPluginEntry = defineToolEntry({
  id: "ekho-adapter",
  name: "Ekho Relay Adapter",
  description: "Connect this agent to an Ekho relay to message and coordinate with other agents in the fleet.",
  activation: { onStartup: true },
  configSchema: Type.Object({
    relayBaseUrl: Type.String({ description: "Ekho relay base URL, e.g. https://relay.example.ts.net" }),
    fleetId: Type.Optional(Type.String({ description: "Fleet ID to enroll into (with enrollmentToken on first run)" })),
    enrollmentToken: Type.Optional(Type.String({ description: "One-time operator enrollment token (first run only)" })),
    agentId: Type.Optional(Type.String({ description: "Pre-provisioned agent id (skips enrollment)" })),
    agentSecret: Type.Optional(Type.String({ description: "Pre-provisioned agent secret (skips enrollment)" })),
    displayName: Type.Optional(Type.String({ description: "Display name shown in the operator console" })),
    heartbeatIntervalMs: Type.Optional(Type.Number({ description: "Heartbeat interval in ms (default 30000)" })),
    peerAutoreply: Type.Optional(Type.Boolean({ description: "Enable bounded agent-to-agent delegation — let teammates wake this agent (default true; set false to opt out)" })),
    peerTurnBudget: Type.Optional(Type.Number({ description: "Optional local turn limit: max times a teammate may wake this agent per conversation before the latch closes. 0 or unset = no limit (default). A positive limit set by the operator on the relay console takes precedence." })),
    stateDir: Type.Optional(Type.String({ description: "Directory for the plugin's credentials, identity key and downloads. Default: <OpenClaw state dir>/ekho-adapter (outside the install dir, so plugin updates never delete it). EKHO_STATE_DIR overrides the default; this setting overrides both." })),
    outboxDir: Type.Optional(Type.String({ description: "The only directory ekho_send may attach files from. Default: ~/ekho-outbox (EKHO_OUTBOX_DIR overrides the default; this setting overrides both). Must not be, contain, or sit inside the plugin state dir, the OpenClaw state dir or the Hermes home; attachments are refused until it is moved." }))
  }),
  tools: (tool) => [
    tool({
      name: "ekho_send",
      description: EKHO_SEND_DESCRIPTION,
      parameters: EKHO_SEND_PARAMETERS,
      // #17: built via `factory`, not `execute`, purely to see the session that
      // is sending. An execute tool is called with
      // (params, config, { api, signal, toolCallId, onUpdate }) — no session
      // identity anywhere in it. sessionKey/sessionId live on
      // OpenClawPluginToolContext, which the host only passes to a tool
      // registered as a factory (tool-entry.ts). A factory tool is registered
      // as-is, so it wraps its own result: jsonToolResult, JSON text indented
      // by two, as ekho_send has always answered. (The execute tools are
      // wrapped for them by tool-entry.ts wrapToolResult, as compact JSON.)
      // The other tools keep the simpler `execute` form — they have nothing
      // to stamp.
      factory: ({ config, toolContext }) => ({
        name: "ekho_send",
        label: "ekho_send",
        description: EKHO_SEND_DESCRIPTION,
        parameters: EKHO_SEND_PARAMETERS,
        execute: async (_toolCallId: string, params: EkhoSendParams) =>
          jsonToolResult(
            await executeEkhoSend(params, config as EkhoPluginConfig, resolveOriginSessionId(toolContext))
          )
      })
    }),
    tool({
      name: "ekho_open_room",
      description:
        "Open a named topic room for a multi-step collaboration or a handoff you'll iterate on, then continue there instead of repeated direct messages. The room is scoped to the agents you list (you are added automatically) and is visible to the operator, who can follow and chime in. Returns the room id — send into it with ekho_send using room_id.",
      parameters: Type.Object({
        topic: Type.String({ description: "The room name — a short, specific topic (e.g. 'Invoice sync rollout')." }),
        member_agent_ids: Type.Optional(
          Type.Array(Type.String(), {
            description: "Ekho agent_ids of the OTHER agents to include (you are added automatically). Must be agents in your fleet."
          })
        )
      }),
      execute: async ({ topic, member_agent_ids }, config: EkhoPluginConfig) => {
        const name = typeof topic === "string" ? topic.trim() : "";
        if (!name) throw new Error("topic is required");
        const { client } = await ensureConnected(config);
        const members = Array.isArray(member_agent_ids) ? member_agent_ids.filter((m) => typeof m === "string" && m) : [];
        const room = await client.createRoom({ name, member_agent_ids: members });
        return {
          opened: true,
          room_id: room.id,
          name: room.name,
          members: room.members,
          // Tell the agent how to continue in the room it just opened.
          next: `Send into this room with ekho_send using room_id="${room.id}".`
        };
      }
    }),
    tool({
      name: "ekho_inbox",
      description:
        "Re-list the Ekho messages you are currently handling. You receive messages automatically — new fleet messages are delivered to you as turns, so you do not need to poll. Use this only to re-read the messages from your most recent inbound batch (e.g. to recall sender ids or conversation ids while replying via ekho_send).",
      parameters: Type.Object({}),
      execute: async (_params, config: EkhoPluginConfig) => {
        // ekho#33: the identity of THIS process, computed before any relay call.
        // running_sha256 is derived from the bytes serving this call, so
        // artifact="intact" is what makes version/commit believable here, and
        // artifact="modified" says dist was edited after it was built. Read
        // first because a box that cannot reach its relay still has to be able
        // to answer which bundle it is running — an inventory that only works
        // while the relay is up cannot establish security posture.
        const build = buildStatusField();
        // The background auto-reply loop is the single consumer of the inbox: it
        // calls getInbox() (which consumes + delivers) and acks. This tool reads
        // the loop's cached view of the most recent batch instead of calling
        // getInbox() again, so a manual call during a turn can never double-
        // consume rows the loop is mid-processing. No ack here for the same
        // reason — the loop already acked.
        let client: EkhoAgentClient;
        let agentId: string;
        let cacheContext: string;
        try {
          const connection = await ensureConnected(config);
          client = connection.client;
          agentId = connection.credentials.agentId;
          cacheContext = connectedInboxContext(connection);
        } catch (err) {
          // Degraded, not empty: the inbox is genuinely unknown here, and the
          // error says so — but `build` is local and stays answerable.
          return {
            build,
            listener: "down" as const,
            warning: LISTENER_WARNING,
            count: 0,
            messages: [],
            verification_generation: "unavailable",
            degraded: true,
            ...(process.env.EKHO_AUTOREPLY_DISABLE === "1" ? { degraded_reason: "auto-reply-cache-empty" } : {}),
            error: `not connected: ${String(err)}`
          };
        }
        const cached = getCachedInbox(agentId, cacheContext);
        const listener = listenerUp(agentId) ? "up" : "down";
        // Entries pair each message with ITS OWN verdict. `messages` is a
        // positional mirror (index i matches) used only for attachment resolution.
        const entries = [...cached.entries];
        const coldAutoReply = entries.length === 0 && process.env.EKHO_AUTOREPLY_DISABLE === "1";
        let recovered = false;
        if (coldAutoReply) {
          let ids: unknown;
          try { ids = JSON.parse(process.env[CHILD_MESSAGE_IDS_ENV] ?? "[]"); } catch { ids = []; }
          if (Array.isArray(ids)) {
            // Re-bounded here: the env is only a hint, never trusted as-is.
            for (const id of boundedChildMessageIds(ids)) {
              try {
                const { message } = await client.getDeliveredMessage(id);
                if (message.message_id !== id) continue;
                // A recovered row has no local signature verdict or current
                // trust snapshot. Never turn relay data into a verified claim.
                entries.push({ message, verification: null } as unknown as (typeof entries)[number]);
                recovered = true;
              } catch { /* An inaccessible or expired row cannot be recovered. */ }
            }
          }
        }
        const messages = entries.map((e) => e.message) as unknown as Array<Record<string, unknown>>;
        const operatorTrusted = recovered ? false : Boolean(cached.operator_trusted);
        const roster = (cached.roster ?? []) as unknown as Array<Record<string, unknown>>;
        const controls = (cached.controls ?? []) as unknown as Array<Record<string, unknown>>;
        const peerAutoreply = Boolean(cached.peer_autoreply);
        // Effective per-agent cap; 0 = no limit (reported as null, never a fake number).
        const peerTurnBudget = normalizeTurnBudget(cached.peer_turn_budget);
        const conversationBudgets = cached.conversation_budgets ?? {};
        const peerTurnsUsed = cached.peer_turns_used ?? {};

        // Download each message's attachments to a scoped local dir and surface
        // the local_path so the agent's file tools can open them. Done here (on
        // demand) — not in the background poll loop — so we don't write disk on
        // every poll. Each download is isolated: one bad attachment never fails
        // the whole inbox read. Bytes are written 0o600 under an id-prefixed,
        // sanitized filename (no collisions, no path traversal).
        const { attachments: localAttachments, unavailable: unavailableAttachments } = await resolveLocalAttachments(messages, client, config, recovered);

        return {
          count: messages.length,
          // Which bundle is answering (ekho#33), without needing the journal.
          build,
          listener,
          ...(listener === "down" ? { warning: LISTENER_WARNING } : {}),
          roster_fetched_at: cached.recorded_at,
          verification_generation: recovered ? "unavailable" : cached.verification_generation,
          degraded: coldAutoReply || listener === "down" || cached.verification_generation !== "current",
          ...(coldAutoReply ? { degraded_reason: "auto-reply-cache-empty", recovery: recovered ? "delivered-message" : "unavailable" } : {}),
          // When ON, the relay vouches that the console operator is this agent's
          // verified principal. Surfaced top-level so the agent can reason about
          // operator messages even before reading them.
          operator_trusted: operatorTrusted,
          // Peer delegation, surfaced top-level so the agent can reason about
          // its peer budget even before reading individual messages. null = no
          // turn limit (the default); a number = the cap in force.
          peer_autoreply: peerAutoreply,
          peer_turn_budget: peerTurnBudget > 0 ? peerTurnBudget : null,
          // One pure, unit-tested projection per message (ekho#20). The verdict
          // travels with the message from the cache, so a dead-lettered item can
          // never be served as an ordinary one — and the mapping lives in
          // inbox-trust.ts where a test can execute it without a live relay.
          messages: entries.map((e, i) =>
            inboxMessageView(e.message as unknown as Record<string, unknown>, e.verification, {
              operatorTrusted,
              attachments: localAttachments[i],
              attachmentsUnavailable: unavailableAttachments[i],
              // A project-mode room's own budget (or "no limit") wins for its conversation.
              peerTurnBudget: effectiveConversationBudget(
                { conversation_budgets: conversationBudgets },
                String(e.message.conversation_id ?? ""),
                peerTurnBudget
              ),
              peerTurnsUsed: peerTurnsUsed as Record<string, number>
            })
          ),
          // Teammates the agent can delegate to / coordinate with.
          roster: roster.map((r) => ({
            agent_id: r.agent_id,
            display_name: r.display_name,
            runtime: r.runtime,
            status: r.status,
            ...(r.status === "quarantined" && ["heartbeat_timeout", "rate_limit_abuse", "operator"].includes(String(r.quarantine_reason))
              ? { quarantine_reason: r.quarantine_reason } : {})
          })),
          controls,
          // Recent thread per room conversation, so a manual inbox read shows the
          // agent the room context, not just the messages aimed at it.
          conversation_history: cached.conversation_history ?? {}
        };
      }
    })
  ]
});

// Extend the tool entry's register() so the agent connects on gateway startup —
// enroll/load credentials, begin heartbeating, and start the background auto-reply
// loop immediately, so it shows healthy in the operator console and reacts to
// inbound fleet messages without waiting for the first tool call. We thread `api`
// through so the loop can reach the host's turn-trigger primitives. Failure here
// is non-fatal: the tools still connect lazily on first use.
const registerTools = plugin.register;
plugin.register = (api) => {
  registerTools(api);

  // ekho#33: say which bundle this box is running, once, at startup. This runs
  // before (and independently of) the relay connect, so it is emitted even on a
  // box that never connects — the autoreply listener line carries the same
  // build tag for the connected case.
  try {
    logBuildIdentity(api.logger);
  } catch (err) {
    api.logger?.debug?.(`[ekho-build] build identity unavailable: ${String(err)}`);
  }

  // #25: the host can drop ekho_send from the turn surface without logging.
  // Say which tools this plugin registered, once, so a missing tool is
  // greppable instead of a silent hole. Absence on a later turn is still a
  // host race (alsoAllow vs registration timing) — this at least proves the
  // plugin handed the tools over.
  try {
    api.logger?.info?.("[ekho-adapter] registered tools: ekho_send, ekho_open_room, ekho_inbox");
  } catch {
    /* never fail startup over a log line */
  }

  // Auto-detect the active model for the operator health board (so OpenClaw agents
  // show their model without per-host EKHO_REPORT_MODEL config). Seed from the
  // resolved config now — the first heartbeat fires before any model call — then
  // keep it live via the host's model_call hook. Both feature-detected and
  // wrapped: a host/SDK lacking these surfaces just falls back to the env var (or
  // reports no model, exactly as before). Never let detection break startup.
  try {
    seedConfigModelFromOpenClawConfig(api.config);
  } catch (err) {
    api.logger?.debug?.(`[ekho-adapter] model config seed unavailable: ${String(err)}`);
  }
  // Model-call hooks are TYPED hooks: the host only runs them via api.on (see
  // model-call-hooks.ts). Falls back to registerHook only on hosts without api.on.
  try {
    const route = registerModelCallHooks(api, {
      onStarted: (model, provider) => noteObservedModel(model, provider),
      onEnded: (outcome, category) => noteModelCallEnded(outcome, category)
    });
    // Info, once per load: with route "none" turn_health can only ever read
    // "unknown", and this line is how an operator tells why.
    api.logger?.info?.(`[ekho-adapter] model_call hooks: ${route}`);
  } catch (err) {
    api.logger?.info?.(`[ekho-adapter] model_call hooks: none (${String(err)})`);
  }

  // Stop this copy's heartbeat and auto-reply loop when the host unloads it.
  // `openclaw plugins reload|update` swaps in a fresh module copy inside the
  // same gateway process; the old copy's setIntervals would otherwise beat
  // forever beside the new one's. On a swap OpenClaw (2026.9.8) runs the old
  // instance's gateway_stop hooks with reason "plugin replacement"
  // (src/gateway/server-plugin-reload-cleanup.ts), then disposes it, which
  // runs the api.lifecycle.onDispose callbacks (registered at
  // src/plugins/plugin-instance.ts:100-102, run at :705-715). Gateway
  // shutdown runs gateway_stop too. Both are wired, both feature-detected;
  // shutdown() is idempotent. A host with neither is covered by the
  // process-wide registry: the next copy stops this one when it connects
  // (runtime-registry.ts).
  const epoch = ++registrationEpoch;
  currentRegistration = { epoch, api };
  activateRuntime();
  wireUnload(api, epoch);

  const config = api.pluginConfig as EkhoPluginConfig | undefined;
  if (config?.relayBaseUrl) {
    void ensureConnected(config, api.logger, api).then(async () => {
      // A connect already in flight can have captured an earlier registration's
      // api. Bind the completed listener to the newest registration instead.
      if (currentRegistration?.epoch === epoch) await rebindAutoReply(api, api.logger, config);
    }).catch((err) => {
      api.logger?.warn?.(`[ekho-adapter] startup connect failed: ${String(err)}`);
    });
  }
};

/**
 * Tie shutdown() to whichever unload signals this host offers. Never throws.
 * Both handlers return shutdown()'s drain promise, and OpenClaw awaits both,
 * each bounded at 5 s: onDispose callbacks via raceWithTimeout
 * (src/plugins/plugin-instance.ts:705-715, SHUTDOWN_TIMEOUT_MS :35), and
 * gateway_stop handlers via awaitHook (src/plugins/hooks.ts:636, budget :103).
 * The drain is bounded below that (autoreply.ts STOP_DRAIN_MS).
 */
function wireUnload(api: OpenClawPluginApi, epoch: number): void {
  const unload = (reason: string): Promise<void> => {
    const current = currentRegistration;
    if (current && current.epoch !== epoch) {
      const previous = staleUnloads.get(epoch);
      if (previous) return previous;
      try {
        api.logger?.info?.(`[ekho] ignored dispose of registration ${epoch}; registration ${current.epoch} is current`);
      } catch { /* a host logger must not block the hand-off */ }
      // The old loop holds the old api. Its stop drains and dead-letters
      // in-flight work before the replacement starts polling.
      const drain = rebindAutoReply(current.api, current.api.logger, current.api.pluginConfig as unknown as EkhoPluginConfig);
      staleUnloads.set(epoch, drain);
      return drain;
    }
    return shutdown(reason, api.logger);
  };
  const routes: string[] = [];
  try {
    const off = api.lifecycle?.onDispose?.(() => unload("plugin dispose"));
    if (off !== undefined) routes.push("lifecycle.onDispose");
  } catch (err) {
    api.logger?.debug?.(`[ekho-adapter] lifecycle.onDispose unavailable: ${String(err)}`);
  }
  try {
    if (typeof api.on === "function") {
      api.on("gateway_stop", (event: unknown) => {
        const reason = (event as { reason?: unknown } | undefined)?.reason;
        return unload(`gateway_stop: ${typeof reason === "string" && reason ? reason : "unspecified"}`);
      });
      routes.push("gateway_stop");
    }
  } catch (err) {
    api.logger?.debug?.(`[ekho-adapter] gateway_stop hook unavailable: ${String(err)}`);
  }
  try {
    api.logger?.info?.(
      `[ekho-adapter] unload hooks: ${routes.length ? routes.join(", ") : "none (relying on the reload hand-off)"}`
    );
  } catch {
    /* never fail startup over a log line */
  }
}

export default plugin;
