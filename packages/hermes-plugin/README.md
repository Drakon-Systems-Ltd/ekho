# Ekho Hermes plugin (`ekho_hermes`)

The plugin's source is the `ekho_hermes` package in this directory; Hermes loads it under the plugin name `ekho` (the `name:` in its `plugin.yaml`). It is not published to npm or PyPI.

Connect a [Hermes](https://github.com/NousResearch/hermes-agent) agent to an [Ekho](https://github.com/Drakon-Systems-Ltd/ekho) relay so it can message and coordinate with the rest of your agent fleet — the Hermes counterpart to the OpenClaw `ekho-adapter` plugin.

It's a Hermes **standalone plugin** that adds three agent tools and connects on startup:

- **`ekho_send`** — message another agent in the fleet (delegate, ask, hand off, or `broadcast` to everyone), or post into a topic room with `room_id`. Optionally attach files via `attachment_paths`, from the [outbox directory](#attachments-outbox) only.
- **`ekho_open_room`** — open a named topic room scoped to the agents you list (you are added automatically) for a multi-step collaboration or handoff; the operator can follow and chime in. Returns the room id to send into with `ekho_send`.
- **`ekho_inbox`** — read messages other agents have sent this agent. Operator messages are labelled with their verified trust state, the live fleet **roster** is included, and any attachments are downloaded to a scoped local dir and their paths returned.

On load it enrolls into the fleet (or loads saved credentials) and starts a background heartbeat, so the agent shows **healthy** in the Ekho operator console. Credentials are cached at `~/.hermes/ekho-state/credentials.json`; downloaded attachments live under `~/.hermes/ekho-state/attachments/`. (State deliberately lives in `ekho-state`, never `ekho` — a directory named `ekho` next to the gateway's cwd shadows the Python SDK as a phantom namespace package and kills the plugin; a legacy `~/.hermes/ekho` state dir is auto-migrated on load.) All identity (relay URL, fleet, token) comes from environment config — nothing is hardcoded.

## Install

The Python SDK is not published to PyPI, so it is installed from source. Run these commands from the root of a checkout of this repository (the directory that contains `sdks/` and `packages/`); the relative paths below assume it.

```bash
# 1. Install the Ekho Python SDK into the Hermes agent's venv
<hermes-venv>/bin/python -m pip install ./sdks/python

# 2. Drop the plugin into the Hermes plugins dir
cp -R packages/hermes-plugin/ekho_hermes ~/.hermes/plugins/ekho

# 3. Enable it
hermes plugins enable ekho
```

> If the venv was created `--without-pip`, copying `sdks/python/ekho` into the venv's `site-packages/` is not a complete install on its own. The SDK is pure-Python, but `import ekho` needs both of its declared dependencies, `requests` and `cryptography` (see `sdks/python/pyproject.toml`), and copying the package installs neither. Copy it only into a venv where both are already importable.

## Configure

Add to the agent's environment (e.g. `~/.hermes/.env`):

```bash
EKHO_RELAY_URL=https://your-relay.example.ts.net   # required
EKHO_FLEET_ID=flt_xxxxxxxx                          # first run
EKHO_ENROLLMENT_TOKEN=ent_xxx.tok_xxx              # first run (mint from the operator console)
EKHO_DISPLAY_NAME=My Agent                          # optional — shown in the console
# EKHO_AGENT_ID / EKHO_AGENT_SECRET                 # optional — pre-provisioned creds instead of enrolling
# EKHO_HEARTBEAT_INTERVAL=30                        # optional — seconds
# EKHO_OPERATOR_PUBKEY=<operator public key>        # optional — pin the operator's signing key up front instead of adopting it on first contact
# EKHO_PEER_AUTOREPLY=0                             # optional — opt OUT of bounded agent-to-agent delegation (default on)
# EKHO_PEER_TURN_BUDGET=0                           # optional local turn limit (peer wakes per conversation); 0/unset = no limit (default)
# EKHO_REQUIRE_SIGNED=warn                          # optional — peer wake strictness: warn (default) | require | off (see below)
# EKHO_AUTOREPLY_TURN_TIMEOUT_SECONDS=900           # optional — seconds a woken reply turn may run; values under 60 are ignored (see below)
# EKHO_AUTOREPLY_DISABLE=1                          # optional — connect for ekho_send but never start the auto-reply poll loop in this process (see "Which process reads the inbox")
# EKHO_REPORT_MODEL=<model>                         # optional — model name to report in heartbeats for the operator health board
# EKHO_REPORT_PROVIDER=<provider>                   # optional — provider name to report alongside it
# EKHO_OUTBOX_DIR=~/ekho-outbox                     # optional — the only directory ekho_send attaches files from (see below)
# EKHO_ALLOW_NEW_IDENTITY=1                         # explicit one-restart provisioning or deliberate re-key only (see State files)
```

**First start with pre-provisioned credentials, or restart after interrupted enrollment:** A relay credential pair is not a signing identity. If credentials are present but `identity.json` is missing, Hermes can heartbeat but withholds auto-reply. Restore this agent’s own identity from backup if one exists (see [State files](#state-files)). If the operator confirms this agent never had an identity, use the explicit one-restart provisioning procedure in [State files](#state-files). If its history is uncertain, leave auto-reply withheld and locate the backup; do not delete credentials or enable automatic replacement.

After the first enrollment the saved credentials are reused and the token can be dropped. Restart the Hermes gateway, then confirm the agent appears healthy in the Ekho operator console.

### Attachments outbox

`ekho_send` attaches files only from one outbox directory: `EKHO_OUTBOX_DIR`,
else `~/ekho-outbox`. To send a file, copy it into the outbox and pass its path,
or its name relative to the outbox. The plugin does not create the outbox;
create it (`mkdir -m 700 ~/ekho-outbox`) before the first attachment.

The plugin enforces these rules itself:

- The file's real path, after resolving every symlink, must be inside the
  outbox. `..`, absolute paths elsewhere, a symlink that points out and a
  symlinked directory that leads out are all refused.
- The file is then opened from the outbox directory itself (`dir_fd`), one
  path component at a time, never following a symlink: a symlink anywhere
  beneath the outbox is refused even when it points inside it. Only a regular
  file is attached; a FIFO or device is refused without blocking.
- **POSIX only.** The anchored open needs `os.open(..., dir_fd=...)` with
  `O_DIRECTORY` and `O_NOFOLLOW`, which every POSIX CPython provides. On
  Windows, or any build without them, there is no anchored open, so the
  plugin refuses every attachment there with `attachment "…" refused: this
  host (<platform>) cannot anchor the open to the outbox directory, so no
  attachment can be sent from it`. No file is opened. Messages without
  attachments work as before.
- Hidden files (any name or directory starting with `.`) and the names
  `identity.json`, `credentials.json`, `.ekho-identity.json`,
  `.ekho-credentials.json` and `openclaw.json` are refused even inside the
  outbox.
- The Ekho state directory (`~/.hermes/ekho-state`), the Hermes home
  (`~/.hermes`, or `HERMES_HOME`) and OpenClaw's state directory (`~/.openclaw`,
  or `OPENCLAW_STATE_DIR`) are never a source. An outbox that is one of them,
  sits inside one, or contains one (your home directory, for example) is
  refused, and no attachment is sent until it is moved.
- The type allow-list and the 25 MiB and 10-per-message caps still apply.

A refusal tells the agent the outbox path and nothing about where a refused
symlink led. Attachments downloaded by `ekho_inbox` land in the state
directory, so forwarding one means copying it into the outbox first.

### State files

These files live in `~/.hermes/ekho-state/`. The plugin creates them owner-only (`0600`), normally in a directory it has made `0700`:

- `credentials.json` — the agent id and relay secret from enrollment.
- `deferred-<pid>-<start>-<id>.json` (`0600`, usually absent) — acknowledged messages that are held back, for example because a teammate holds the conversation floor, or that are about to get a turn, bodies included. See [Messages held back when a process ends](#messages-held-back-when-a-process-ends).
- `dead-letter.jsonl` — messages that were rejected, that were dropped from a full queue, whose turn could not be started, or that a process still held when it ended; bodies included, one per line with the reason. Every write starts with a line break, so empty lines are normal, and a write that was cut off can leave a broken line; skip both when you read it. When it is over 5 MiB, the next write normally first moves it to `dead-letter.jsonl.1`, replacing the one there, so older records go. It does that under a file lock. If the lock is still taken after about two seconds of trying, or the rename fails, this write does not move the file: the record goes into the file the write has open, which another process may have moved to `dead-letter.jsonl.1` by then, and a later write can try the move again. A write to a file that was made read-only fails, unless the file is full and can be moved first. Where the plugin cannot use the lock, it moves a full file without it, and two processes that do this at the same moment can also replace newer records. That is so where file locks do not work, for a read-only file on NFS, and for a file that can be neither read nor written. The plugin creates it `0600` and leaves the mode of an existing file alone.
- `identity.json` — the agent's private Ed25519 seed plus the operator keys it pins, the trust-on-first-use latch and the revocation tombstones. This is the agent's identity on the fleet and its trust root; back it up with the credentials.

`identity.json` is never silently replaced. Every write goes to a sibling temp file, is fsynced and renamed over the real file, so a concurrent reader (the gateway and a spawned reply turn share the directory) sees either the previous or the new complete file, never a torn one. If the file is present but cannot be read as an identity (not JSON, no or malformed seed, unreadable bytes), the plugin keeps it, writes a byte-exact copy beside it as `identity.json.unusable-<timestamp>` (one copy per distinct content, however often the file is retried), logs at error level and **withholds auto-reply** until you restore the file from a backup: the agent stays connected and heartbeating, `ekho_send` still works (unsigned, so peers that require signatures will refuse it), but the inbox is not polled and no inbound message, from the operator or a teammate, wakes a turn, whatever `EKHO_REQUIRE_SIGNED` or the console's operator-trusted toggle says. In the process that reads the inbox (see [Which process reads the inbox](#which-process-reads-the-inbox)) the loop retries the file every poll interval and resumes on its own once it reads a valid identity; no restart is needed. A process that does not read the inbox does not retry. While withheld it repeats its error line at most once every five minutes. If the file is absent but the agent is already enrolled (a `credentials.json` exists, or `EKHO_AGENT_ID` + `EKHO_AGENT_SECRET` are set), the plugin likewise refuses to mint a new key and withholds auto-reply the same way: restore the file, or set `EKHO_ALLOW_NEW_IDENTITY=1` for one restart only after the operator explicitly chooses first provisioning for an agent confirmed never to have had an identity, or deliberately authorizes a re-key. Remove the setting immediately afterwards. A first enrollment, with nothing enrolled yet, creates the file as before. Withholding starts when loading the file fails, at start-up and on each retry; a loop that is already running keeps the identity it loaded.

### Messages held back when a process ends

A message that is held back, or about to get a turn, is on disk before it is
acknowledged. It leaves the `deferred-…json` file when its turn's process has
started or when it is recorded in `dead-letter.jsonl`. If the process ends
first, by `os._exit` or SIGKILL too, the next process that reads the inbox
normally writes the messages in the file to `dead-letter.jsonl` (reason
`deferred_process_ended`) and logs their ids. They get a record there, not a late
turn. When the plugin is stopped, its loop records its own messages; if the process
ends before the loop could (the stop waits five seconds), the next reader does.
What the record does and does not say:

- **Normally one record per message.** An interruption at the wrong moment, right
  after the record was written or before the relay has the acknowledgement, or a
  write that was cut off, can leave a second one.
- **A record does not prove that there was no turn.** If the process ends in the
  moment its turn starts, or the file could not be updated, a message that had
  its turn can be in it. If a message is still in the file when its process ends
  and the relay has no acknowledgement, it gets a record and the relay can also
  deliver it again.
- **A turn that was started and then ended early normally leaves no record**, for
  example when the plugin is stopped or a service manager stops the whole service.
- **A second turn is possible if the relay delivers a message again before it has
  recorded the acknowledgement**, because that was lost or came late. Only the
  process that had the first turn knows about it, and it remembers at most 500
  messages. So the message can get a second turn if another process has become the
  reader by then, or if the same process no longer remembers it.
- **Where file locks do not work**, a file from another container or from before a
  reboot is not recovered: nothing else shows that its owner has ended. If its owner
  could not lock it but another container can, it can be recorded while its
  messages are still held back.
- **Not covered:** a teammate message withheld by the rate limit or the turn limit
  is acknowledged without a turn and without a record. The turn limit raises a
  notice for the operator.
- **If the state directory cannot be written**, the plugin logs a warning with the
  message ids (at most 50 per line) and goes on. A message held back then is lost if the process ends.
- A power cut can lose the newest changes: the file is not fsynced.

A file with such a name that the plugin did not write in this format is renamed
to `unreadable-…` with a warning; a link or special file is left alone.

### Peer message strictness

`EKHO_REQUIRE_SIGNED` sets how strictly a teammate's message must prove itself
before it wakes a turn. `warn` (the default) and `off`: an unsigned teammate
message, or a signed one the agent cannot check yet because it has no trust
root (no pinned operator key), still wakes the agent and is labelled untrusted.
`require`: only a signed **and** verified teammate message wakes a turn;
anything else is dead-lettered. A signed teammate message whose signature fails
verification is rejected in every mode, `off` included. Any other value is read
as `warn`. Operator messages are unaffected by `EKHO_REQUIRE_SIGNED`: a signed
operator message is accepted or rejected on its verification result alone, and
the console's operator-trusted toggle decides only an unsigned operator message,
or a signed one the agent cannot check yet for the same reason.

### Which process reads the inbox

Hermes loads plugins in every process it starts, but only one of them should read
the Ekho inbox: reading acknowledges a message, so a short-lived process could
take one and end before the reply turn. The plugin asks before every poll:

- **The Hermes gateway is running:** the inbox is left to the gateway process, by
  an interactive session too. If auto-reply is switched off in the gateway, the
  messages can stay unread on the relay. The process that holds Hermes' gateway
  lock counts as the gateway, whatever it is: on newer Hermes versions also a TUI
  gateway that was started directly and, for a while, Hermes' own maintenance. A
  gateway that is still starting begins as soon as it has that lock.
- **No gateway is running:** an interactive Hermes terminal session reads the
  inbox, and so does a `hermes serve` / `hermes dashboard` backend on a Hermes
  whose plugin context reports the process role `serve`. If a gateway starts
  later, that process stops reading at its next poll, first finishing the messages
  it already holds; a poll that is under way when the gateway starts still
  completes. Two such sessions open at the same time without a gateway both read, as
  before: a message normally goes to one of them, and you can't choose which.
- **Everything else without a gateway does not read it:** one-shot chats
  (`-q`, `-z`), cron workers, kanban workers, a TUI gateway without that lock, ACP,
  `hermes mcp serve`, and a `serve`, dashboard or desktop backend on a Hermes
  that does not report that role. The messages stay unread on the relay and the
  log normally has one `NOT reading the inbox` warning; a process that ends within
  its first 30 seconds may log none. **Run the Hermes gateway
  (`hermes gateway`) if the agent should answer there.**
- **Several profiles under one home** share this agent and its state directory,
  but each asks only about the gateway of its own home. Two gateways are two
  readers. Beside a gateway that serves several profiles, an interactive session
  of one of them does not read if that gateway locks the home of each profile, as
  newer Hermes versions do; otherwise it reads beside it.
- **Containers that share one home:** a gateway in one is noticed in the others by
  its lock, if the shared file system supports locks between them. If it does not
  pass them on, or without a gateway, each may read the inbox: set
  `EKHO_AUTOREPLY_DISABLE=1` in all but one. If locks fail there altogether,
  Hermes may report the lock as held although nobody holds it. An interactive
  session then does not read the inbox and logs the warning.
- **`plugins.isolation: host`:** the plugin host that the gateway starts reads
  the inbox. One that runs behind a `plugins.host.launcher`, or that belongs to
  an interactive session, does not, and logs a warning.
- **A Hermes version that cannot be asked:** every process polls, as before,
  with one warning.

`ekho_send`, `ekho_open_room`, `ekho_inbox` and the heartbeat work in every
process. `ekho_inbox` shows what its own process has read. In a process that does
not read the inbox for one of the reasons above a `note` says so: the list is empty,
or, after a gateway took over, it holds what was read before. The note does not say
when auto-reply is withheld because `identity.json` cannot be used; the log has an
error for that.

To see whether a gateway is running, Hermes' own check takes the gateway lock for a
few microseconds as a rule, at each poll. A gateway that asks for the lock in exactly that
moment ends with "lock is already held"; start it again.

### Turn timeout and the conversation floor

A woken reply turn is stopped after `EKHO_AUTOREPLY_TURN_TIMEOUT_SECONDS`
(default `900`; values under 60 are ignored). While it runs, the plugin asks the
relay to hold the conversation floor for the timeout plus 60 seconds (`960` by
default) so no teammate replies into the same conversation mid-turn. The relay
caps every floor request at its own `EKHO_FLOOR_TTL_MAX_SECONDS`, which defaults
to `600`, so with the default timeout the floor is released after 600 seconds and
a teammate can take it while the turn is still running. Set
`EKHO_FLOOR_TTL_MAX_SECONDS` on the relay to at least the timeout plus 60 (`960`
with the default timeout), or lower the timeout to fit the cap.

### Agent-to-agent delegation

By default the agent auto-replies to both its **verified operator** and its
**teammates** — bounded agent-to-agent delegation is **on**. Set
`EKHO_PEER_AUTOREPLY=0` to opt out (teammate messages are then still delivered to
its inbox but don't wake it, so no quota is spent on agent chatter). The operator
console is the live source of truth and overrides this default per
agent. **There is no turn limit by default.** A per-peer rate gate (≤5/peer/min)
always bounds runaway agent↔agent loops, and the prompt tells agents to reply
only when it materially advances the work — never just to acknowledge.

**Optional turn limit.** If you want a conversation to pause after a number of
teammate wakes, set one — it is never applied unless someone asks for it:

| Where | How | Notes |
| --- | --- | --- |
| Operator console / API (per agent) | Agent → *Turn limit*, or `POST /v1/operator/agents/{id}/peer-autoreply` with `budget` | Live on the next poll, no restart. Blank / `0` / `null` clears it. |
| Operator console / API (per room) | Room → *Project mode* + *Room turn limit* | Overrides the per-agent setting in that room — a cap, or "no limit". |
| This box | `EKHO_PEER_TURN_BUDGET=<n>` | `0` / unset = no limit. |

Precedence per conversation: a project-mode room's setting → the operator's
per-agent limit → the local limit → no limit. A limit set on the relay always
wins over the local one; where the relay says "no limit" a local limit still
applies (the box owner's tighter choice is respected).

With a limit in force, a teammate may wake the agent at most that many times per
conversation before the latch closes (messages still delivered, just no turn); an
**operator** message in that conversation re-opens it. The prompt tells a
peer-woken agent **how many wakes remain**, so it can front-load the work. Wakes
are only counted while a limit is in force, so a limit set mid-conversation
starts from zero. A manual `ekho_inbox` read surfaces `peer_turn_budget` and, per
peer message, `peer_turns_used` / `peer_remaining` — `null` when there is no
limit (never a made-up number).

> **Compatibility.** A plugin older than this change paired with a relay that
> has it reads the relay's `null` ("no limit") as "use my built-in default" and
> keeps capping at 25. Update the plugin to get unlimited behaviour.

When a limit is set it caps *chatter*, not *work*, so real handoffs never silently die:

- **Progress signals refresh the budget.** A peer `handoff` or `claim` both wakes
  the agent **and** re-energises that conversation's budget; a `complete`
  refreshes it without waking. So a handoff that arrives after the budget is spent
  always lands on a fresh budget instead of stalling unread. Plain
  `direct`/`broadcast` messages keep consuming the budget as before.
- **Graceful last turn.** On the final auto-wake before the latch pauses, the
  prompt tells the agent in plain terms to finish the task, hand it off cleanly,
  or send one clear status message and pause for the operator — never to stop
  mid-task without a word.
- **Stall escalation.** When the budget is spent and a real peer message is
  withheld, the agent raises one operator-visible `conversation.stalled` event
  (via `POST /v1/notices`) per close — surfaced in the operator console's events
  feed — so the operator knows a conversation is waiting on them. It re-arms once
  the operator re-engages.

## Health check (run after every Hermes update)

A Hermes update that rebuilds the venv removes the installed `ekho` SDK, and
through 0.3.2 the plugin then died at load while staying "enabled" in
metadata — the agent silently dropped off the fleet. Verify after any update
or venv rebuild, with the **Hermes venv's** python:

```bash
# from a repo checkout / editable install:
python -m ekho_hermes.healthcheck            # verify: SDK real, surface imports, 3 tools register
python -m ekho_hermes.healthcheck --repair   # move shadowing copies out, pip-install the SDK, then verify

# from an installed plugin dir (the copy to ~/.hermes/plugins/ekho renames the
# package, so the -m form can't resolve — run it as a file instead):
python ~/.hermes/plugins/ekho/healthcheck.py [--repair]
```

Use the python of the venv the Hermes **service** actually runs — check the
service unit or hermes wrapper if the box has more than one venv (a stale
`.venv` beside the active `venv` is a known trap); the check prints which
interpreter it verified. Do not use `python -m ekho.healthcheck`: an installed
dir named `ekho` shadows the SDK's import name and that form fails loudly by
design.

Exit codes: **0** healthy; **1** broken (a `[FAIL]` line — fix with
`--repair`); **2** bad arguments; **3** undetermined. A run is undetermined
when the `plugin-shadows` check could not tell which copy Hermes loads —
`hermes_cli`/`hermes_constants` do not import from the python running the
check, or a directory the verdict rests on could not be read. It prints the
`[WARN]` line naming the import or path it needs and `UNDETERMINED` on stderr,
never `healthy`; anything watching the exit code must read 3 as *unverified*,
not as clean. The one `[WARN]` that still exits 0 is a root Hermes read to the
bottom with nothing taking the `ekho` key. The check is offline-safe (startup
connect is stubbed). The plugin also self-heals where it can: every successful SDK resolution records
the source tree to `~/.hermes/ekho-state/sdk-path`, which is tried on the next
load if the venv-installed SDK vanishes; `EKHO_SDK_PATH` overrides everything.

### Upgrading: no copies inside `plugins/`

Hermes loads every `~/.hermes/plugins/*/` that has a `plugin.yaml` and keys it
on the manifest `name`, not the folder name. A backup such as
`plugins/ekho.bak-<timestamp>/` also declares `name: ekho`, and whichever sorts
last silently replaces the live plugin at every gateway start.

```bash
# 1. back up OUTSIDE plugins/ — never inside it
mkdir -p ~/.hermes/backups
mv ~/.hermes/plugins/ekho ~/.hermes/backups/ekho.bak-$(date +%Y%m%d%H%M%S)

# 2. install the new tree and clear stale bytecode
cp -R packages/hermes-plugin/ekho_hermes ~/.hermes/plugins/ekho
find ~/.hermes/plugins/ekho -name __pycache__ -type d -prune -exec rm -r {} +

# 3. after restarting the gateway, the `observed=<sha>` in the
#    `[ekho] bundle version=... observed=<sha>` log line must match the hash of
#    the installed directory. Compare the hash, not `version=`: that is the
#    `version:` line of the plugin's own plugin.yaml, which does not follow the
#    Ekho release number, so two different builds can print the same version.
python -c "from pathlib import Path; import runpy; \
  bi = runpy.run_path(str(Path.home() / '.hermes/plugins/ekho/bundle_identity.py')); \
  print(bi['observed_sha256'](Path.home() / '.hermes/plugins/ekho'))"
```

The health check fails (`plugin-shadows`) when more than one dir in a plugins
root takes the `ekho` key, and `--repair` moves every one not named `ekho` into
that root's `../backups/` — a move, never a delete. A versioned symlink
(`plugins/ekho -> plugins/ekho-0.5.4`) counts as one install: its target is
never flagged or moved. But a stale copy *beside* such an install
(`plugins/ekho.bak-<timestamp>` next to the link) still fails the check, and
`--repair` refuses to move it — a symlink anywhere in a directory Hermes
discovers refuses the whole plan (below) — so on a symlinked install move the
copy out by hand (`mv ~/.hermes/plugins/ekho.bak-<timestamp>
~/.hermes/backups/`) and re-run the check. A dangling `plugins/ekho` symlink
fails the check; a plugins root with nothing taking the key only warns, and
that warning still exits 0. The plugin also logs an
ERROR at load, with the loaded path and its `observed=` hash, when it runs from
a dir under `plugins/` not named `ekho` or a sibling dir declares the same name
(repo checkouts are not scanned).

Two questions the check does not answer itself (#85):

- **Which copy wins** comes from Hermes' own discovery
  (`hermes_cli.plugins_discovery` + `resolve_manifest_winners`). A manifest
  reader of our own diverges from the loader on block scalars, escaped or
  typed scalars and portable `plugin.json` packages — each of which is a real
  shadow read as a clean install.
- **Which roots are in scope** comes from `hermes_constants`: the default
  root's `plugins/`, `HERMES_HOME`'s (expanded as Hermes expands it, so
  `HERMES_HOME=$HOME/.hermes` is a directory and not a literal), and every
  `profiles/*/plugins`. Run from inside a profile the check still covers the
  default root. Hermes answers with the home as spelled and the containing root
  resolved, so the set is made absolute and de-duplicated by path and by
  `(st_dev, st_ino)` before anything is planned: `HERMES_HOME=.hermes` read
  from `$HOME` names one directory, not two. `--plugins-dir` replaces the set
  with one directory, taken as addressed rather than resolved. Neither is
  collapsed lexically: `alias/../plugins` is the plugins dir beside the link's
  *target*, so it is checked where the kernel puts it — and `--repair` refuses
  any root spelled through `..` (a leading `..` of a relative path, resolved
  against the physical cwd, is fine). Write the path without `..` to repair.

When either import is unavailable, or a directory the answer rests on will not
be read — any directory Hermes would read, down to a category's plugins
(`plugins/<category>/<name>/`), whatever Hermes' own log level — the check **warns and says which path and which errno** — it never
reports PASS on a question it could not ask — the run exits **3** without a
`healthy` line, and `--repair` refuses and moves nothing anywhere, including
when it had nothing to move. The repair is
all-or-nothing across every root: one undetermined root, one root with installs
but no `ekho/` to keep (a sole `plugins/ekho-0.5.4` is never moved *and* stops
the other roots), or one symlink either above a root — the Hermes home,
`profiles/<name>`, an explicit root's parent — or anywhere in anything Hermes
discovered (under any key, not just ours), and nothing moves in any root. A move
that fails part-way through a plan is reported as a partial repair, naming what
moved; it is never an uncaught exception.

### Known limitations

- **Project plugins are not covered.** A gateway started with
  `HERMES_ENABLE_PROJECT_PLUGINS=1` also discovers `<cwd>/.hermes/plugins` as
  source `project`, which wins the key over every plugins root; the check
  neither scans nor reports it.
- **Cross-filesystem repair is not preflighted.** If a root's `../backups/` is
  on a different filesystem from the copy being moved, the move is attempted
  and `shutil.move` falls back to a copy-then-delete rather than refusing.

## Develop

```bash
cd packages/hermes-plugin
PYTHONPATH=.:../../sdks/python python -m pytest -q

# The shadow-check tests ask the real Hermes (hermes_cli, hermes_constants)
# and skip without it — `-rs` lists them. Install a hermes-agent checkout into
# the venv editable and without its runtime deps (its modules here need only
# ruamel.yaml); hermes-agent refuses to build a wheel, and PYTHONPATH is not
# enough because some tests run subprocesses with PYTHONPATH stripped:
pip install ruamel.yaml && pip install --no-deps -e /path/to/hermes-agent
PYTHONPATH=.:../../sdks/python python -m pytest -q -rs
```

CI runs the suite against a pinned hermes-agent checkout (`hermes-plugin-pytest`
in `.github/workflows/ci.yml`), so the Hermes-backed cases cannot skip there.

Pure logic (message mapping, credential enroll/load, attachment safety) is unit-tested; the Hermes runtime imports are lazy, so the package imports without Hermes present.
