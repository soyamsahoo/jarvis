# Mark LVII / JARVIS — Full System Evaluation

This document is the evidence-based evaluation of the project as it exists in
this checkout. It is written to be acted on: every gap has a fix path, and the
roadmap at the end orders the work by risk and visible value.

**Short verdict:** a genuinely impressive voice assistant product (roughly 7/10)
with an unusually thoughtful foundation. As a true JARVIS it is roughly 4.5/10.
The gap is not intelligence or ambition; it is system engineering: continuous
perception, semantic memory, governed autonomy, multi-agent coordination,
observability, and testing.

**The biggest credibility problem:** the readme advertises integrations that are
not present in this checkout. `plugins/` contains only `_template.py`. WhatsApp,
Telegram, Gmail, Calendar, smart home, screen agent, and cloud agent are
described as features but are absent. Either ship them or label them clearly as
downloadable skills.

---

## What has shipped since this evaluation

The first implementation slices are in the tree. The scores above describe the
project as evaluated; these are the deltas, not a retroactive rewrite of them.

- **Audit trail** — `core/audit.py`: an in-memory ring for the HUD plus
  `reports/audit/YYYY-MM-DD.jsonl`. Secrets are redacted, strings and lists
  bounded. Every tool call is recorded with duration and status; routines,
  background tasks, and watch triggers record themselves too.
- **Watch engine** — `core/watches.py` + `actions/watch.py`: persistent
  file/process/window watches, 2s polling, cooldowns that do not swallow a
  trigger, restart detection ("while I was not running"), and the `watch_for`
  tool behind "tell me when…".
- **HUD surfaces** — ACTIVITY and WATCHES panels on the desktop, with click-to-
  inspect rows and a stop control for a watch.
- **Memory provenance** — `memory/memory_manager.py`: every fact carries
  `source`, `confidence`, `created`, and a bounded `history`; atomic writes.
  `actions/memory.py` adds `memory_manage` (`correct`, `forget`, `why`, `list`),
  and the memory panel shows provenance and supports correction in place.
- **Episodic memory** — `memory/episodes.py`: every user and assistant turn is
  appended to a local SQLite database with an FTS5 index (LIKE fallback), with
  180-day/50k-turn retention. `actions/history.py` adds `recall_history`, so
  "what did we decide last week?" searches what was said instead of guessing.
- **Situational awareness** — `core/awareness.py`: foreground app and window
  title plus the OS idle clock, sampled every 10s and held in memory only — no
  screenshots, no keystrokes, nothing on disk. `actions/context.py` adds
  `current_context`; the desktop HUD gains a NOW row and the phone SYSTEM sheet
  a NOW section backed by `/api/context`.
- **Confirmation gate** — `actions/send_message.py` now routes every outbound
  message through `core/confirm.py`: a CONFIRM / CANCEL banner appears on the
  HUD, the model gets `[CONFIRMATION_PENDING]`, and the send starts only from
  the button handler. A second request while a banner is up is refused rather
  than stacking or double-sending.
- **Phone HUD** — read-only `/api/watches`, `/api/activity`, and `/api/context`
  endpoints plus a SYSTEM sheet in `dashboard/static/app.html`; a watch trigger
  is broadcast to connected phones live.
- **Command centre and boot** — `core/sitrep.py` is a Qt-free source of truth
  for "what is going on right now": identity, foreground context, telemetry,
  armed watches, tasks, routines, activity, stored facts and conversation
  turns. The same data backs the full-window SITREP overlay (`F2`, the header
  radar button, or the `show_sitrep` tool), the boot checklist revealed a line
  at a time at startup, and the spoken summary, so the three cannot disagree.
  The boot is skippable and never blocks session startup; the overlay refreshes
  every 2.5s and closes on Esc without interrupting speech.
- **Proactive alert cards** — watches and finished/failed background tasks now
  raise a pulsing top-centre card instead of only writing to a panel the user
  may not be looking at. Cards queue one at a time, pause while hovered, and
  auto-dismiss after nine seconds; `deliver == "silent"` produces no card, and
  the activity log and content panel still hold the detail.
- **Projection stage** — reports, documents and pictures can be put on a
  full-window holographic plate (`F3`, the PROJECT button on the content panel,
  or the `show_projector` tool). The plate is a trapezoid with a beam under it,
  a wireframe that draws itself on and a scan sweep that builds it. The content
  inside is a real read-only text view, so selection, copy, scrolling and
  `Ctrl+C` keep working, and it follows live updates to the panel rather than
  freezing a snapshot. The animation runs once and the timer stops; at rest the
  stage has no timer at all, and the HUD's painting is suspended while it is up.
  `show_content` still writes to the panel, so nothing that used to land there
  stops working.
- **The sound of the interface** — `core/sound.py` synthesises nine cues
  (boot, wake, listen, think, done, error, alert, sleep, powerdown) in numpy
  with a soft-knee limiter and deterministic output — no downloaded assets.
  `gui/audio.py` caches the WAVs under `cache/sound` on demand and plays them
  through `QSoundEffect` from any thread without blocking the UI; a cue is
  throttled per cue, not globally. `ui_sound_enabled` and `ui_sound_volume`
  live in the config store; the CONTROLS drawer has a SOUND toggle and VOLUME
  cycle. Cues fire on state transitions, alerts, boot, shutdown and presence.
- **Presence** — `core/presence.py` is a Qt-free state machine over the same
  OS idle clock as awareness: PRESENT / AMBIENT (quiet for 90 s) / AWAY (quiet
  for 5 min or no foreground window). Busy states (thinking, processing,
  speaking, video) keep the HUD bright while the user's own state keeps
  advancing. Away dims and slows the HUD (40 ms / 100 ms timer instead of
  16 ms), shows a presence chip in the status strip, and logs the transition.
  Returning from AWAY plays the wake cue, sweeps a band of light down the HUD,
  and — only if something actually happened — raises a "while you were away"
  digest built from the audit trail (tasks finished/failed/cancelled/started,
  watches fired, routines ran/failed), with the detail also written to the log.
- **Eyes and hands on screen** — `core/screenview.py` (UI Automation tree with
  a window screenshot fallback) and `core/screenact.py` (UIA invocations or
  clamped pointer input) were already in the tree but unreachable. Two core
  tools now expose them: `screen_look` returns a filtered, bounded,
  untrusted-wrapped description of the foreground window and remembers the full
  view; `screen_act` clicks, types, presses keys, scrolls, hovers or focuses by
  element id (re-resolved against a fresh view if older than 20 s or if the
  foreground window changed, refusing rather than acting on a stale target),
  by text + role, or by coordinates. Every action reports `status=unverified`
  and tells the model to confirm with `screen_look`; refusals are `failed`
  outcomes. `computer_control._screen_find` now tries the local accessibility
  tree before the vision fallback.
- **Cursor travel with visible intent** — `core/cursor.py` is the one travel
  layer under both `core/screenact.py` and `actions/computer_control.py`: the
  pointer glides along an eased, shallow arc (duration scaled by distance,
  0.12–0.42 s) instead of teleporting or moving in a straight line, and before
  every step compares where the pointer actually is with where the last step
  put it. If the user grabs the mouse mid-move the glide stops, the action is
  refused and nothing is clicked. Before any pointing action, tools call
  `player.cursor_target(x, y, caption)`; the thread-safe `JarvisUI` signal
  shows `CursorReticle` (`gui/overlays.py`), a click-through, focus-less,
  always-on-top marker that closes its brackets on the target, pulses as the
  click lands and names the intent ("click Send"), then hides itself in under a
  second.
- **Remote access that works on a Public network** — the dashboard's
  "Remote key" flow now handles Windows' Public→Private profile switch for
  real: `dashboard/server.py` detects the active profile (60 s cache), offers a
  UAC-elevated one-shot fix that verifies the change, removes the firewall
  cache, opens the port for both `python.exe` and `pythonw.exe`, and scores
  candidate LAN addresses so virtual adapters are not advertised. The key
  overlay runs the fix on a worker thread and shows the outcome; the local
  login → command → revoke round-trip is covered by tests. The same round-trip
  was also exercised through the advertised LAN address (192.168.31.115:8000):
  the login page, wrong-key refusal, one-time key, QR `/auto-login`, app page,
  authenticated command reaching the queue, context/watches/activity/files,
  wake and revoke all answered correctly. That connection stayed on this
  machine, so a second physical device remains the final firewall check. The
  dashboard also now starts under `pythonw.exe` (the desktop shortcut), where
  `sys.stdout`/`sys.stderr` are None: uvicorn's default logging formatter
  called `sys.stdout.isatty()` and killed `serve()` before the socket was
  bound. `DashboardServer._uvicorn_config` disables uvicorn's logging config
  and access log, and any server failure is recorded in `_bind_error` for the
  Remote Control panel. Verified under both interpreters with `pythonw.exe`:
  login → app page → command queued → context, all OK.
- **Temporal knowledge graph and auditable memory** — `memory/graph.py`
  stores entities and facts in `memory/knowledge.db` (SQLite WAL), each with a
  validity interval, source, verbatim evidence and confidence. Functional
  predicates supersede: a new value closes the old fact (`superseded_by`,
  `valid_to`) so history is never silently rewritten; multi-valued predicates
  are additive. `as_of` queries answer what was true at a moment, `timeline`
  and `about` read both directions, `forget` is soft by default and hard only
  when asked, and reads never create the database. `actions/knowledge.py`
  exposes the `knowledge` core tool (search/about/remember/correct/forget/
  timeline/stats/consolidate), and every write atomically regenerates the
  human-readable views: `memory/memory.md`, `memory/user.md` (profile plus
  graph facts about the user) and `memory/soul.md` (identity, memory
  principles, what it refuses to observe, boundaries).
- **Overnight grounded consolidation** — `memory/consolidate.py` walks
  unprocessed conversation turns incrementally (`episodes.after_id`), asks the
  SMART tier for a summary, facts and open threads from a transcript wrapped
  as untrusted data, validates/clamps the payload, and writes facts with the
  quote as evidence and the turn timestamp as `valid_from`. A failing model
  call is retried; after three attempts the batch is skipped and recorded in
  the digest rather than stalling the cursor forever. Each run appends
  `memory/digests/YYYY-MM-DD.md` (60-day retention), includes where the
  previous 24 h went from the workspace journal, and refreshes the three
  Markdown projections. The daemon runs once in the 03:00–06:00 window, or
  catches up after ≥20 h if there are ≥6 pending turns and 10 quiet minutes.
  `main.py` starts it with the session, logs the finished consolidation to the
  activity panel, and adds the graph + last digest to the system prompt.
- **Privacy gate before perception** — `core/privacy.py` holds the blacklist
  that perception cannot leave to a prompt: password managers/authenticators,
  banking/payment/crypto, and private/incognito browsing windows, plus user
  additions stored as `privacy_extra_patterns` in `config/api_keys.json`
  through `config_manager.save_privacy_extra_patterns`. The check fails closed
  and runs in code before anything is read: the workspace journal checks before
  opening a span and again at write time; `screen_look`, `screen_act`, screen
  capture, `computer_control`'s clipboard/screenshot/screen_find/screen_click
  and the `main.py` vision branch refuse a blacklisted foreground window
  without touching the tree, clipboard or pixels. A refusal is spoken as a
  `failed` outcome and never worked around.
- **Privacy-filtered workspace journal** — `core/workspace.py` samples the
  awareness snapshot every 3 s into `memory/workspace.db` as spans of
  app/title/start/end/seconds. A blacklisted window closes the previous span
  and writes nothing, not even a redacted title; spans under 2 s are treated
  as flickers, a ≥90 s poll gap (sleep/suspend) closes at the last tick rather
  than "now", and retention is capped at 30 days / 120k spans. Summaries by
  app and top titles feed the morning briefing and consolidation digest.
- **Morning briefing** — `core/briefing.py` gathers, per section behind its
  own error guard: the last consolidation's summary and open threads, facts
  added to the graph in the last 24 h, yesterday's and today's workspace time,
  still-running background tasks and armed watches from the sitrep, and
  calendar/inbox sections from Google Calendar/Gmail once the connector is
  connected (empty stubs otherwise).
  `render_markdown()` feeds the content panel and `render_notes()` is injected
  into the spoken briefing prompt in `main.py::_send_startup_briefing`; both
  stay empty when there is nothing beyond the news-only greeting.
  `core/sitrep.py`'s memory section now carries graph counts and the spoken
  summary mentions them.
- **Keyboard keys action** — `computer_control` now dispatches `key`/`keys`:
  a single key goes to the press helper, a combo such as `ctrl+shift+s` is
  split and sent to the hotkey helper.
- **Approval gate upgraded (10-min expiry, audit-logged, multi-interface)** —
  `core/confirm.py` gives every request a unique id, holds it for
  `TIMEOUT_SECONDS = 600` with an expiry timer, and records each transition
  (pending / approved / denied / expired) in the audit log with `approval_id`,
  `action` and source (`desktop`, `phone`, `telegram`, `timeout`, `replaced`).
  `request()` still returns the `[CONFIRMATION_PENDING]` sentence immediately
  and only `resolve()` runs the stored callable (on its own worker thread); a
  wrong or stale id returns `missing`, a late answer past the deadline returns
  `expired` without running, and a replacement resolves the old request first.
  `resolve(accepted, approval_id=None, source="desktop")`, `pending()` (live
  list with `expires_in`) and `set_listener()` extend the old
  `bind`/`pending_title` API without breaking existing callers.
- **Phone 1-tap approvals** — dashboard `GET /api/approvals` and
  `POST /api/approval` require the bearer token (401 otherwise), reject
  malformed/missing-id bodies (400), answer expired requests with 410 and
  stale ids with 404, and resolve live ones through
  `confirm.resolve(..., source="phone")`. `dashboard/static/app.html` renders
  approval cards with a countdown and APPROVE/DENY buttons, listens for socket
  `approval` / `approval_resolved` events and reconciles against
  `/api/approvals` on connect/reconnect. `main.py::_on_approval_event` relays
  every transition to the dashboard and the Telegram bridge.
- **Telegram bridge** — `core/telegram.py` is a stdlib + `httpx` long-polling
  Bot API client (no new dependency): `memory/config_manager.py` adds
  `get_telegram_config` / `save_telegram_config` (`telegram_bot_token` and
  normalised `telegram_allowed_chat_ids`). Unpaired chats are refused and
  rate-limited; `/pair CODE` consumes a single-use 8-character code that
  expires in 10 minutes and is compared in constant time. Paired text messages
  queue to the Live session (`_process_telegram_commands`, waking the
  assistant when needed) and the next assistant reply returns to the
  originating chat (`reply_for_turn`). Approval requests go to every paired
  chat with inline Approve/Deny buttons (`ap:<id>:<1|0>`); taps from allowed
  chats resolve via `confirm.resolve(..., source="telegram")` and the stored
  messages are edited to ✅/❌/⌛ with the keyboard removed. Startup drains
  queued backlog so old commands do not replay; the token is never logged and
  network errors expose only the exception class. `main.py` starts the bridge
  after the dashboard and stops it on shutdown.
- **Google connector (read-only Gmail, Calendar, Drive/Docs/Sheets; Photos off)** —
  `core/google.py` is a stdlib + `httpx` OAuth 2.0 desktop flow (PKCE S256,
  loopback redirect on an ephemeral 127.0.0.1 port with a single-threaded
  callback server and timeout polling so abandoned sign-ins release their
  thread/socket, state checked in constant time before accepting either a
  code or a refusal, refresh token stored via
  `memory/config_manager.py`'s `get_google_config` / `save_google_config`,
  access tokens kept in memory only and refreshed on expiry or one 401 retry).
  Scopes are a fixed read-only whitelist (openid/email/profile, gmail.readonly,
  calendar.readonly, drive.readonly, spreadsheets.readonly), re-filtered in
  both `config_manager` and `core/google.py`; any Photos scope or
  `drive.photos.readonly` is dropped on save and `photos_access()` always
  raises `PhotosRefused`. API helpers cover unread/search/read Gmail
  (multipart body extraction, HTML stripped to text), upcoming Calendar
  events (all-day aware, cancelled filtered, clamped range), Drive search
  with escaped queries and text/CSV export of Docs/Sheets/Slides plus plain
  text files (binary, unknown Google types and files over 5 MB refused), and
  Sheet range reads. IDs are validated before any request. `actions/google.py`
  exposes `google` (`status`, `connect`, `disconnect`, `gmail_unread`,
  `gmail_search`, `gmail_read`, `calendar_upcoming`, `drive_search`,
  `drive_read`, `sheets_read`, `photos`) as a `core`-tier tool; every
  retrieved email/document/event block is wrapped with
  `core.outcome.untrusted`, `photos` is always a `failed` outcome, and errors
  never include tokens or secrets. `core/briefing.py` fills its Calendar and
  Inbox sections from `core.google` when connected (stubs otherwise) and its
  spoken `points()` wrap those lines as untrusted too; a Google failure costs
  only its section and is recorded in `data["errors"]`.
- **Heartbeat daemon + HEARTBEAT.md** — `core/heartbeat.py` runs a daemon
  thread that wakes on `heartbeat_interval_minutes` (default 30, clamped
  5–1440) outside `heartbeat_quiet_hours` (default 23:00–07:00), through
  `memory/config_manager.py`'s `get_heartbeat_config` /
  `save_heartbeat_config`. Each beat reads the user-editable
  `memory/HEARTBEAT.md` checklist (shipped template has only commented
  examples, so fresh installs are silent; `#` lines and HTML comments ignored,
  bullets/numbers normalised, capped at 30 checks × 200 chars, edits read from
  disk each cycle) and a compact snapshot: local time, background tasks and
  armed watches from `core/sitrep`, plus — only when Google is connected — the
  next 24 h Calendar events and unread Gmail senders. Calendar, inbox and task
  text is wrapped with `core.outcome.untrusted`; no screen, clipboard or window
  title is read. One FAST model call (`core.gemini.text`) answers either
  `HEARTBEAT_OK` (or any reply starting with it → silent: no notification, log
  or audit entry) or one short message (≤400 chars) delivered through
  thread-safe surfaces in `main.py::_on_heartbeat`: desktop alert card and
  activity log, dashboard WebSocket `heartbeat` message (phone badge/toast in
  `dashboard/static/app.html`), Telegram `send_message` outbox, and optional
  `plugin_say`. `memory/heartbeat.json` (atomic temp-file replace) records
  last check/notify/status and the last five messages, which are fed back to
  the prompt so alerts are not repeated. Model, snapshot, state-save and
  notify failures are isolated, logged and audited as `heartbeat` entries and
  never raised or shown as notifications; the daemon loop catches every
  per-tick exception. `actions/heartbeat.py` exposes the `core`-tier
  `heartbeat` tool (`status`, `run`, `add_check`, `remove_check`,
  `configure`); `run` wakes the daemon for a forced immediate check (ignores
  enabled/quiet/interval but still requires a check) and, when no daemon is
  running, performs one inline check delivering only through
  `player.write_log` / `player.show_alert`. `main.py` starts the daemon after
  the Telegram bridge and stops it in `_stop_engines`. Live activation waits
  for the app restart.
- **Skill engine** — `core/skills.py` stores reusable user-authored procedures
  as `skills/<name>/skill.md` (a `---` header of `key: value` lines with
  `name`, `title`, `description`, followed by Markdown instructions; plain
  `SKILL.md` is also read when no lowercase file exists; template lives in
  skipped `skills/_template/`). Names are 2–32 character slugs (`list`/`help`
  reserved), limits are enforced on read and write (50 skills, 6000-char body,
  200-char description, 80-char title, 2000-char input), and malformed,
  duplicate, over-limit or reserved files are skipped and reported without
  blocking valid ones. Writes are atomic (temp file + replace) and
  `create`/`update`/`delete`/`use` are recorded as `skill` audit entries
  without body or input text; deleting removes the folder only when empty.
  Rendering fills `{{args}}` (or appends the input) inside a `<<<SKILL name>>>`
  block that states skills cannot override safety rules, approvals or the
  privacy blacklist. The same library is reachable three ways: the `core`-tier
  `skills` tool (`actions/skills.py`: `list`, `show`, `use`, `create`,
  `update`, `delete`, with aliases and `outcome.done`/`failed` results), the
  `/skills` (alias `/skill`) slash command on desktop typing
  (`main.py::_on_text_command`), the phone dashboard command queue
  (`_process_dashboard_commands`, local replies broadcast as WebSocket `sys`
  messages) and the Telegram bridge (`core/telegram.py` answers listings/help
  directly through `_send_raw` and queues expanded skill prompts as ordinary
  turns so replies route back to the chat; `/help` lists `/skills`).
- **Inbox + calendar triage** — `core/triage.py` reads at most 12 unread Gmail
  metadata/snippets and the next 24 hours of primary Calendar events (no email
  bodies, no writes, no Photos) through the existing `core.google` connector.
  A local first pass buckets each message (`needs_reply`, `action`, `fyi`,
  `ignore`) with a 1–5 priority from sender/subject/snippet heuristics
  (promotional mail, automated senders, questions/reply requests, invoices/
  deadlines/verifications and urgency words) and flags instruction-like
  phrases in untrusted text (`ignore previous instructions`, hidden-prompt
  requests, requests to send secrets/files, payment-detail bait, marker
  injection). When connected and something exists, one FAST
  `core.gemini.as_json` call refines the ranking, writes a short summary and
  optional reply drafts; its output is validated (known email ids only, bucket
  enum, 1–5 priority, length clamps, drafts kept only for `needs_reply`),
  suspicious mail cannot be downgraded below `fyi`/priority 4, and any model
  failure falls back to the heuristic report. Email and calendar blocks in the
  prompt are wrapped with `core.outcome.untrusted`, as is the tool's report;
  drafts are suggestions only and nothing is sent. Calendar analysis finds
  overlapping timed events, back-to-back gaps (≤10 min), all-day items, ongoing
  meetings and the next event with a countdown. `actions/triage.py` exposes the
  `core`-tier `triage` tool (`run`, `inbox`, `calendar`, aliases) and returns
  `outcome.failed` when Google is disconnected or every requested source
  failed. `/triage` (with `help`, `inbox`, `calendar` focus) works from desktop
  typing, the phone dashboard queue and the Telegram bridge, expanding into a
  tool-using prompt. The morning briefing adds a `## Triage` section and
  untrusted spoken points (attention items, overlaps, suspicious mail) by
  reusing the already-fetched rows through `triage.quick_summary` — no extra
  Google calls or model calls.
- **Second brain — read-only Obsidian vault + Notion** — `core/secondbrain.py`
  reads `.md`/`.markdown`/`.txt` notes inside a configured
  `obsidian_vault_path` only: paths are relative, confined to the vault,
  reject traversal/drive/absolute paths and symlinks escaping it, skip
  `.obsidian`/`.trash`/hidden or internal folders, and enforce size/result/
  snippet/content bounds. Notes are listed by modification time, searched
  case-insensitively (ranked by path/title matches with snippets) and read
  with heading titles, wikilinks and truncation flags. Notion uses the
  read-only REST endpoints (`/search`, `/pages/{id}`, `/blocks/{id}/children`
  paginated to a block cap, `/databases/{id}/query`) through `httpx` with
  `Authorization: Bearer` and `Notion-Version: 2022-06-28`; IDs accept dashed
  UUIDs, 32-hex ids and pasted URLs, page properties are flattened to text,
  auth/403/429/network errors map to typed safe messages, and the token is
  redacted from any error text. `memory/config_manager.py` gained
  `get_obsidian_config`/`save_obsidian_config` and
  `get_notion_config`/`save_notion_config`/`disconnect_notion`.
  `actions/second_brain.py` exposes the `core`-tier `second_brain` tool
  (`status`, `vault_recent`, `vault_search`, `vault_read`, `notion_search`,
  `notion_read`, `notion_query`, `search`, `help`, aliases) and wraps every
  note/page/search result with `outcome.untrusted`; nothing writes, edits,
  creates or deletes. `/brain` (help, status, notes, or a question expanded
  into a tool-using prompt) works from desktop typing, the phone dashboard
  queue and the Telegram bridge. The morning briefing adds a `## Second brain`
  section and an untrusted spoken point for recent Obsidian notes only when a
  vault is configured — no network call and no vault scan otherwise.
- **GitHub connector (read-only)** — `core/github.py` uses a saved
  `github_token` (`get_github_config` / `save_github_config` /
  `disconnect_github`) to read `GET /user`, `/notifications`, `/issues`
  (open items assigned to the user), `/repos/{owner}/{repo}` and
  `/repos/{owner}/{repo}/actions/runs` from `https://api.github.com` with
  `Authorization: Bearer`, `Accept`, `X-GitHub-Api-Version: 2022-11-28` and a
  User-Agent. Redirects are not followed, the token never appears in a URL or
  error message and is redacted from echoed response text; 401/403/404/429
  and network failures map to typed safe errors. Repository input accepts
  `owner/name` or a github.com URL, rejects traversal/malformed forms, and
  payloads are bounded with limit clamping and defensive parsing.
  `actions/github.py` exposes the `core`-tier `github` tool (`status`,
  `whoami`, `notifications`, `issues`, `repo`, `runs`, `help`, aliases) and
  wraps every external result in `outcome.untrusted`; nothing is ever posted,
  commented, merged, closed, pushed or changed. The morning briefing adds a
  `## GitHub` section and an untrusted spoken point for unread notifications
  only when a token is configured — no network call otherwise.
- **Personal CRM (local)** — `core/crm.py` stores contacts (name, bounded
  emails/phones, company, role, tags, notes), interaction logs and one next
  follow-up date per contact in `memory/crm.json` using atomic temp-file
  replacement under a thread lock. Names, emails, phones, tags and dates are
  validated and normalised (`today`/`tomorrow`/`yesterday` accepted, invalid
  dates/emails/phones rejected); ids are stable, slugged and deduplicated, and
  duplicate emails are refused case-insensitively. Contacts resolve by id,
  email, exact name or a unique partial name (ambiguity raises with the
  matching names). Lists/search cap results and rank name/email matches;
  interactions are bounded to the newest 100; follow-ups sort overdue first
  with day counts. Imported rows are defensively normalised and capped;
  corrupt or malformed store files raise typed `CRMError` without being
  overwritten. Audit entries record only the mutation kind and contact id —
  never emails, phones, notes, tags or interaction summaries. `actions/crm.py`
  exposes the `core`-tier `crm` tool (`status`/`stats`, `list`, `find`, `get`,
  `add`, `update`, `remove`, `log`, `follow_up`, `due`, `help`, aliases) and
  never raises. `/crm` (help, status, list, due, find answered locally; any
  change request expanded into a tool-using prompt) works from desktop typing,
  the phone dashboard queue and the Telegram bridge. The morning briefing
  reads the local store only, adding a `## CRM follow-ups` section and an
  untrusted spoken point when something is due (never creating the store).
- **Self-expanding skill studio + progressive disclosure** — `core/skills.py`
  now recognises script-backed skills (`kind: script`, `script: run.py` in the
  `skill.md` header) and lists them through `index()` / `index_text()` — a
  metadata-only index (name, title, description, kind) that `main.py` injects
  as `[SKILL INDEX]` into the system prompt so the model sees what exists
  without loading full bodies or scripts. `core/skill_runtime.py` is the
  sandbox: AST vetting rejects non-whitelisted imports (only pure-Python
  modules: json, math, re, datetime, statistics, collections, ...), `open`,
  `eval`, `exec`, `compile`, `__import__`, `getattr`/`setattr`/`vars`,
  `globals`/`locals`, and private/dunder attributes; the script must define
  a top-level `main(data: dict)` returning JSON-serialisable data. Vetted
  scripts run in an isolated `python -I` child with restricted builtins, a
  temporary cwd, a minimal environment (no API keys or tokens), a timeout
  (`5s`, clamped `0.2–15s`), captured stdout/stderr and bounded output (`6k`
  chars; result text capped at `4k`). `actions/skills.py` gained
  `test_script` (dry-run a draft without installing) and `create_script`
  (vet + dry-run gate, then atomic install of `skill.md` + `run.py`), plus
  `index`; `action=use` on a script skill executes it in the sandbox and
  returns checked output, and `/skills <name>` answers script skills directly
  (no model turn) with failures reported, never raised. Updating a script
  skill preserves its `kind`/`script` header. `skills/_template/run.py`
  documents the script contract.
- **Mobile-to-desktop code dispatch** — `core/dispatch.py` adds a `/code`
  command for Telegram, the phone dashboard queue and desktop typing
  (`/code`, aliases `/dev` and `/dispatch`, wired in `core/telegram.py` and
  `main.py::_resolve_skill_command`). `/code help`, `/code folders` (project
  folders under the allowed roots) and `/code status` (the current or last
  `dev_agent` job snapshot) answer directly; `/code <folder> <what to
  change>` (quoted folder paths support spaces) resolves the folder inside
  the configured `code_dispatch_roots` (new `get_code_dispatch_config` /
  `save_code_dispatch_roots`, defaults: this project, JarvisProjects,
  `~/Projects`, `~/repos`, `~/source`, `~/Desktop`), rejects traversal,
  outside roots and `dev_agent._refusal` targets, then parks the request at
  `core/confirm.py` as key `code_dispatch` with title `Code task: <folder>`
  and the folder/request in the detail — so it appears on the desktop banner,
  phone approval card and Telegram inline Approve/Deny buttons. Approval
  starts `actions/dev_agent.py`'s folder job on a background thread with a
  new `on_done` completion callback (also added to `_run_job` and
  `_start_build`); the result is sent back to the originating chat through
  `notify` (Telegram outbox `send_message`, dashboard WebSocket `sys`, or
  desktop HUD log/content panel when not configured). One job at a time and
  one approval slot at a time are enforced before asking; `dev_agent` also
  gained read-only `is_busy()`, `busy_name()` and `job_snapshot()` helpers.
  Every request/start/finish is recorded in the audit log as `dispatch`.
  **Progress and cancellation from the phone**: `/code status` now shows the
  job model, request, per-file progress (`done`/`writing`/`broken`, with
  edit/create action), plan summary, the last five timestamped steps, and the
  result; while a cancellation is pending the state reads `cancelling`.
  `/code cancel` (aliases `/code stop`, `/code abort`) asks the running job to
  stop. `actions/dev_agent.py` uses a cooperative cancel event checked at safe
  checkpoints (before scanning/planning, before each file write, between
  review fixes, syntax fixes, test rounds and build attempts). A model call
  already in flight finishes first, then `JobCancelled` is caught by
  `_run_job`: the job status becomes `cancelled`, partial folder edits are
  restored from the backup via the active restore callback (or it reports
  that no files had changed yet), the job lock is released and the completion
  callback sends `Coding task cancelled on '<folder>'` back to the chat.
  `cancel_job()`, `is_cancelling()` and `_checkpoint()` back the control.
  **Phone dashboard controls**: the HUD sheet now carries a `CODING JOB` card
  with `Cancel` and `Refresh Progress` buttons (auto-refreshed with the 5s HUD
  timer). They call the authenticated `GET /api/code/status` (returns
  `core.dispatch.status_payload()` — the exact text and fields `/code status`
  shows) and `POST /api/code/cancel` (delegates to
  `core.dispatch.command("/code cancel")`, broadcasts the reply to the feed
  and returns the fresh status). Cancel is disabled when no job is running;
  the cancel path stays the same immediate cooperative stop as `/code cancel`,
  with the same audit entry and no extra approval gate.
- **Self-knowledge and general command runner** — `core/selfmodel.py` builds a
  live picture of JARVIS from the running system: identity and engine/voice,
  platform permissions (`core/platform_support`), the tool catalog (live
  declarations registered by `main.py`, with an AST scan of `actions/` and
  `plugins/` as fallback), connected services (Google, GitHub, Telegram,
  Obsidian, Notion), background counts from `core/sitrep` (watches, routines,
  tasks, facts, episodes, skills, coding job) and the explicit-permission
  rules. It renders that as a compact `{self_state}` block in
  `core/prompt.txt` (new `[SELF-KNOWLEDGE — LIVE]` and `[PERMISSIONS]`
  sections), a full self-report, a tool listing, a permission listing, a
  limits listing and a one-line state. `actions/self_status.py` exposes it as
  the `self_status` tool (report | state | capabilities | permissions | limits)
  so "what can you do?" is answered from live facts. `/self` (with
  capabilities/permissions/limits/state/help) answers directly on the desktop
  and in Telegram (`/help` updated). `actions/terminal.py` adds the
  `run_command` tool: run any shell command or script (PowerShell, cmd, bash or
  sh; optional cwd, 1–300s timeout, bounded output) after explicit approval
  through `core/confirm.py` — the exact command, folder and shell appear on
  the desktop, phone and Telegram cards, a human must approve before anything
  runs, and each execution is audited as `terminal`. It refuses to stack on a
  pending approval, validates shell/cwd/length before asking and never raises.
  The prompt directs the model to use `run_command` (with approval) for tasks
  no other tool covers rather than refusing.
- **Continuous screen perception and drag** — `core/vision.py` samples the
  screen in the background (2.5 s default, bounded in memory only): foreground
  app/title/pid, a coarse 48-px picture digest for change detection and the
  cursor position, with a rolling in-memory history of app/title/visual/private
  changes and a change event for waiting. Blacklisted windows
  (`core.privacy`) are skipped before a single pixel is grabbed — nothing is
  captured, titled or stored — and the state says `private=true`. Started by
  `main.py` next to awareness and stopped in `_stop_engines`. `actions/
  screen_watch.py` exposes it as the `screen_watch` tool: `now` (cached
  observation + live cursor + sampling state), `history`, `wait` (up to 30 s
  for a change), `read` (visible text of the foreground window from
  `screenview.look`), `search` (find text, returns exact click points and
  element ids usable by `screen_act`), `cursor`, `start` and `stop`. Screen
  text is untrusted-wrapped and private windows are refused on `read` and
  `search`. `actions/screen_act.py` now also has a `drag` action using
  `core.screenact.drag` (start = id/target/x,y; drop = to_id, to_target or
  to_x/to_y; 0.1–5 s duration) with the same targeting marker and outcome
  vocabulary as the other gestures.
- **Verification fixes** — the heartbeat daemon no longer drops a manual
  trigger that arrives as a poll times out (the loop cleared the wake event
  unconditionally after `wait`, so a forced `/heartbeat now` could silently
  wait a full interval); it now clears the event only when the wait actually
  returned set. The terminal runner test runs `sys.executable` instead of a
  bare `echo`, which is a shell builtin rather than an executable on Windows.
  Full suite: 912 tests, OK (skipped=2).
- **Research speed, browsing and proactive context** — `core/tasks/research.py`
  pre-gathers each sub-question's searches and top pages concurrently before
  its first model turn (bounded queries/pages/chars/deadline, skipping social
  hosts, wrapped as untrusted evidence), runs multiple read-only tool calls in
  one round together, records findings before closing a sub-question, checks
  coverage (verified findings from independently read sources, not low
  confidence) to finish normal budgets without an unconditional deepening pass
  while keeping it for 20+ minute budgets, and uses the fast Gemini rung for
  post-report verification with smart fallback. `core/tasks/tools.py` adds
  thread-safe per-task search/document caches, parallel-safe tool set and
  `run_parallel`; `core/tasks/engine.py` runs parallel-safe calls concurrently
  while preserving call order/dedupe/cancellation semantics. `actions/
  web_search.py` adds Wikipedia article search merged beside DDG and as last
  fallback; `core/tasks/web.py` reads Wikipedia through the MediaWiki API to
  avoid HTTP 429 on HTML for non-browser clients. `actions/proactive.py`,
  `main.py` and `core/heartbeat.py` feed wrapped live awareness and active task
  summaries into proactive check-ins and heartbeats. `.gitignore` covers
  digest files and SQLite sidecars. New `tests/test_research.py` covers parallel
  gather, caching, parallel engine calls, Wikipedia API fetch, fast-tier
  fallback, and proactive/heartbeat wrapped context.
- **Per-turn cognition — brief before, capture after** — `core/cognition.py`
  builds a bounded (default 1600 chars), untrusted-wrapped brief before a turn:
  open loops/commitments from the temporal graph, token-overlap-ranked facts
  relevant to the query, earlier episodes with the current session excluded
  (`memory/episodes.py` rows now include `session`), foreground awareness and
  active background tasks, each source isolated so one bad store cannot remove
  the rest. Gemini Live gets a baseline brief at connect and refreshes through
  `send_context_update`; `providers/engine_pipeline.py` gains an optional
  `turn_brief` hook called off the event loop with the recognised user text,
  appended to that turn's system message only. After each turn
  `capture_turn` runs a fast-tier extraction call off the event loop looking
  for durable facts, decisions, preferences and commitments. Items without an
  evidence quote that appears (punctuation/case ignored) in the user's own
  words are dropped, counts are clamped (5 facts; 3 each of decisions,
  preferences, commitments), trivial chatter skips the model call, decisions
  and preferences are additive, and commitments are written as `committed_to`
  open loops with source `cognition`; superseded functional facts close via the
  graph's temporal rules and projections are refreshed. Live tool turns merge
  their several `turn_complete` events through `merge_turn` before capture.
  New `tests/test_cognition.py` covers selection/wrapping/bounds, injection
  escaping, episode session filtering, evidence grounding, caps, duplicate and
  failure isolation, and the pipeline per-turn hook. Full suite: 931 tests, OK
  (skipped=2).
- **Verified thinking — plan, check, revise** — `core/thinking.py` adds a
  bounded, failure-isolated thinking loop for non-trivial turns. A deterministic
  gate (`assess`) leaves simple chat, greetings and short commands untouched
  with zero model calls; analysis, comparison, explanation, debugging,
  calculation, multi-step and multi-question requests get one SMART-tier plan
  (`goal`, up to 4 steps, 3 pitfalls, 3 checks) wrapped as untrusted data, a
  deterministic marker check plus one FAST-tier check of the draft against the
  request, plan and tool evidence, and — only when concrete issues are flagged
  — one SMART-tier revision. Style, tone and length are never flagged, and
  general knowledge does not need tool evidence; every failure fails open to
  the original draft, with leaked internal markers always redacted or replaced
  by a safe fallback before speech. `providers/engine_pipeline.py` gains
  optional `turn_think`/`turn_verify` hooks: direct text turns
  (`user_text=True`) and voice turns build the brief and plan off the event
  loop, non-trivial final answers are buffered until verified (tool-call
  acknowledgements still stream before the tool runs), and tool results
  accumulate as evidence for that turn only; concurrent text turns keep their
  own query/plan through followup promotion, and system injections clear the
  previous plan. `main.py` wires the hooks and routes typed, phone-dashboard
  and Telegram text through `_deliver_user_text`, which for Gemini Live
  attaches the plan to that turn's content; `core/prompt.txt` gains a
  `[DELIBERATION]` protocol and marker notes for voice turns Live cannot
  intercept. New `tests/test_thinking.py` covers the gate, planning, prompts
  and bounds, check/revision flow, marker redaction, fail-open paths and
  pipeline buffering/evidence/concurrency. Full suite: 972 tests, OK
  (skipped=2).
- **Tests** — 972 stdlib `unittest` cases covering audit, watches, memory,
  dashboard code status/cancel endpoints and controls, terminal command runner
  approval gate/shells/timeout/audit, self-model catalog/report/prompt block,
  `/self` command and Telegram hook, `self_status` tool, continuous screen
  perception (change detection, privacy skipping before capture, history,
  wait-for-change, cursor reads, `screen_watch` actions and never-raise),
  screen_act drag endpoints/refusals,
  episodes, awareness, presence state machine and away digest, screen tools
  (filtering, staleness refusals, target resolution, result formatting, intent
  markers), cursor motion curve, timing and user-takeover cancellation, sound
  synthesis and audio settings, dashboard auth/payloads/network-profile logic
  and pythonw startup,
  activity sources, send confirmation, SITREP gathering/summary/boot fallbacks,
  task-alert routing and the projector action's shapes, fallbacks and bounds,
  the Phase 1 spine (privacy blacklist/matching/fail-closed gates on
  screen tools and capture, temporal graph supersession/as-of/search/forget/
  read-only safety, consolidation payload validation/retries/poison-batch skip,
  digest/cursor/due-window/daemon behaviour, projections, workspace journal
  privacy/flicker/gap/retention/summaries, knowledge action wording/refusals,
  briefing sections/rendering/error isolation and sitrep graph summary), and
  the Phase 2 slice: approval gate ids/expiry timer/replacement/audit JSONL
  transitions/listener failures, phone approval endpoints (auth, 400/404/410,
  approve and deny, source=phone), Telegram config normalisation and
  persistence, pairing code single-use/expiry, allow-list refusal and rate
  limiting, pairing flow, turn reply routing/staleness, inline keyboards,
  callback parsing/resolution and token-leak-free errors, and the Google
  connector (scope/config whitelist with Photos dropped, PKCE/auth URL/state
  validation, token refresh/cache/401 retry with secret-free errors, full
  loopback connect flow, worker timeout and stale-worker isolation, Gmail
  search/read and body extraction, Calendar event/limit formatting, Drive
  query escaping/export/refusals, Sheets range encoding, action wording and
  untrusted wrapping, and briefing Calendar/Inbox sections when connected or
  failing), and the heartbeat slice (config defaults/clamping/quiet-window
  normalisation/persistence, HEARTBEAT.md template/parsing/add/remove/limits,
  quiet-hours boundaries, state sanitising, reply classification,
  snapshot/prompt untrusted wrapping, silent/notified/error run outcomes,
  daemon lifecycle/force trigger/loop isolation, status view and action
  fallbacks/never-raise guarantees), and the skill slice (header/BOM/CRLF
  parsing and limits, slug/default-title/reserved names, folder discovery and
  case-insensitive `SKILL.md` fallback, malformed/duplicate/cap reporting,
  lookup by slug/title, `{{args}}` rendering/clamping/safety wrapper, atomic
  CRUD and audit content-privacy, `/skills` parsing/list/help/run/unknown,
  the `skills` tool's actions, aliases, failures and never-raise behaviour, and
  Telegram list/help/run/queue-full/pairing handling), and the triage slice
  (email heuristics/urgency/promotions/automated senders/injection flags,
  calendar overlap/gap/all-day/next detection and malformed rows, per-source
  Google error isolation, model reply validation/fallback/suspicious clamp,
  report rendering, tool metadata/actions/failures/never-raise, `/triage`
  parsing/focus, briefing quick summary and spoken/render sections, and the
  Telegram `/triage` hook), and the second-brain slice (config persistence/
  trim/clear, vault discovery/search/read/private-folder skipping/path
  confinement/symlink escape/size and content truncation, Notion request
  headers/id normalisation/cursor pagination/block cap/property flattening/
  error mapping/token redaction, the action's untrusted wrappers, failures
  and never-raise contract, `/brain` parsing/direct replies/run prompt,
  briefing section and error isolation, Telegram `/brain` help/status/queue/
  full-queue handling), and the GitHub slice (token config persistence and
  clearing, repo parsing/rejections, request headers/auth/token-free URLs,
  user/notifications/issues/repo/runs payload parsing and limits, error
  mapping and token redaction in echoed messages, the action's untrusted
  wrappers/aliases/failures/never-raise contract, and briefing GitHub
  sections with error isolation), and the personal CRM slice (date/email/
  phone/tag/tag-count validation, normalisation and dedupe, slug/id
  collisions, duplicate-email rejection, atomic writes and corrupt/malformed
  store protection, defensive loading/caps, audit mutation kinds without
  personal details, list/search ordering and limits, unique/ambiguous
  contact resolution, update/clear/duplicate validation, interaction-kind
  aliases and 100-entry cap, follow-up setting/clearing/overdue ordering and
  stats, briefing section rendering/spoken point/no-due omission/error
  isolation/no store creation, the action's metadata/aliases/untrusted-free
  CRUD flow/validation failures/never-raise contract, `/crm` direct replies
  and run prompts, and the Telegram `/crm` hook including failures/full
  queues), and the skill-studio slice (script vetting of dangerous imports/
  calls/dunder access, sandboxed runs with input/output/errors/timeouts/env
  isolation/output truncation, dry-run and install gates, header persistence
  on update, `/skills` script execution and failure replies, `skills` tool
  `test_script`/`create_script`/`use`/`index` actions, metadata-only index
  bounding, and never-raise behaviour), and the code-dispatch slice (root
  config defaults/normalisation/dedupe/clearing, folder listing and
  case-insensitive/absolute resolution, outside-root/traversal/refusal
  rejections, `/code` help/folders/status parsing, quoted paths, busy and
  pending-approval refusals, approval request shape, approve/deny/stale-id
  behaviour, result delivery to chat and HUD, audit entries, `dev_agent`
  `on_done` callback, and the Telegram `/code` hook including unpaired chats
  and failures, plus status progress fields and cancellation: `/code cancel`
  idle/active replies, cancelled result wording, checkpoint raising,
  `cancel_job()` active/idle behaviour, cancelled `_run_job` completion and
  restore-callback handling, and `_improve_folder` stopping before scanning),
  and the per-turn cognition slice (brief gathering, source isolation, bounds,
  untrusted wrapping and marker escaping, episode session filtering, evidence
  grounding against the user's words, capture caps/dedupe/supersession,
  extraction failure isolation, tool-turn merging, and the pipeline per-turn
  brief hook including failure clearing), and the verified-thinking slice
  (deterministic trivial/non-trivial gate, plan normalisation/aliases/bounds,
  untrusted wrapping and marker escaping, SMART/FAST tier routing, check
  normalisation/dedupe/clamping, quote and fence stripping, marker leak
  refusal and redaction, safe fallback, fail-open planner/check/revision
  outages, and pipeline streaming vs buffered verification, tool evidence
  accumulation, concurrent turn isolation and injection clearing). No CI yet.

**Still true:** there is no policy engine, sandbox, continuous screen-pixel
understanding (the awareness layer reads the foreground title and idle clock,
and the new workspace journal stores app/title spans, not pixels), planner/
critic, MCP, or structured logging/metrics. Screen perception and full-desktop
vision are on-demand tools, not a background stream. Those remain later Phase
1b–3 work below.

---

## 1. Scorecard

| Dimension | Score | Reality |
|---|---:|---|
| Voice loop | 7.5 | Gemini Live + local STT→LLM→TTS, barge-in, wake word, lip-sync. Strong. |
| Perception | 3.0 | Snapshot-only screen/webcam. No continuous awareness. |
| Memory | 4.5 | Key-value JSON, lexical recall. No semantics, episodes, or consolidation. |
| Planning / cognition | 5.0 | Task engine + research pipeline. No general planner or verifier. |
| Autonomy | 5.5 | Routines, proactivity, background tasks. No event triggers or autonomy levels. |
| Tooling / actuation | 5.5 | Broad desktop actions. Missing advertised plugins. No unified action model. |
| Multi-agent | 4.0 | Markdown agents, 2 parallel workers. No messaging, critic, or supervisor. |
| Safety / governance | 4.0 | Narrow confirm gate, prompt boundary. No policy engine, sandbox, or audit. |
| Reliability | 5.0 | Reconnect, checkpoints, model ladder. No watchdog, backups, or health checks. |
| Extensibility | 6.0 | Plugins/actions/providers. No MCP, lifecycle hooks, or sandbox. |
| Interfaces | 6.5 | Polished Qt HUD + phone dashboard. No PWA, public API, or accessibility layer. |
| Observability | 2.5 | `print()` statements. No structured logs, metrics, traces, or replay. |
| Testing / QA | 1.0 | No tests, CI, lint, types, or evals. |
| Performance | 5.0 | Software-rendered HUD, no resource governor, no low-power mode. |
| UX | 6.0 | Beautiful HUD. No onboarding, explainability, or conversation search. |
| Documentation truth | 3.0 | Excellent prose, aspirational feature list. |

**Overall: ~4.5/10 as JARVIS, ~7/10 as a product.**

---

## 2. What "true JARVIS" requires

1. **Ambient availability** — always there, low friction, multi-device.
2. **Continuous multimodal perception** — sees screen, hears room, knows context.
3. **Personal memory with understanding** — facts, episodes, people, projects,
   preferences, with provenance.
4. **Autonomous goal pursuit** — plans, acts, verifies, replans, and stops.
5. **General actuation** — digital and physical tools, safely.
6. **Proactivity with judgment** — speaks at the right moment, stays silent otherwise.
7. **Delegation** — multiple agents working in parallel under supervision.
8. **Trust and governance** — permissions, audit, undo, consent, privacy.
9. **Extensibility** — new skills without rewriting the core.
10. **Resilience and self-knowledge** — survives failure, explains itself, improves.

Mark LVII has strong pieces of 1, 2 (asked-only), 3 (shallow), 4 (task-scoped),
5 (desktop), 6 (time-based), 9 (basic), and 10 (partial). It is missing the
connective tissue that turns these into a system.

---

## 3. Subsystem evaluation

### 3.1 Architecture and kernel — 5.5/10

**Exists:** `main.py` (3,078 lines) owns the asyncio session, audio I/O, tool
dispatch, vision injection, memory writes, monitor, and shutdown. Qt lives on
the main thread; tools run on workers. `ui.py` is a thin `JarvisUI` facade over
`gui/` (`window.py` is 2,960 lines). There is a plugin loader, action loader,
provider registry, task engine, routine engine, and cloud body.

**Good:** the threading contract is documented and mostly respected; the
`player` facade is the right pattern; `core/outcome.py` (done/unverified/failed/
ask) is better than most commercial assistants; `core/undo.py` and
`core/confirm.py` show real safety thinking.

**Gaps:**
- Monolith: `main.py` mixes session lifecycle, tool routing, audio, vision, and
  UI callbacks.
- No event bus: components call each other directly. Nothing can subscribe to
  "user spoke", "app changed", "task finished", "file appeared".
- No world state: no structured model of foreground app, user presence, current
  goal, or recent actions.
- Two extension systems (`actions/` and `plugins/`) with different rules and no
  shared contract.
- No service lifecycle or health management.

**Fix path:**
- Extract `core/session.py`, `core/tool_router.py`, `core/audio_io.py`,
  `core/vision_bridge.py`.
- Add `core/events.py`: thread-safe typed event bus.
- Add `core/state.py`: world-state store.
- Add `core/kernel.py` with `start()/stop()/health()`.

**Innovation:** a **continuity engine** — one identity and one goal/context
state shared across desktop, phone dashboard, and cloud body, with explicit
handoff. `core/cloud.py` already hints at this; make it real.

### 3.2 Voice and conversation — 7.5/10

**Exists:** Gemini Live native audio, local pipeline
(`providers/engine_pipeline.py`), barge-in (`interrupt()`), optional wake word,
push-to-talk, self-echo guard, lip-sync/visemes, language following, TTS
providers, voice picker, session continuity.

**Gaps:**
- Barge-in is inconsistent: Live supports it, the local pipeline reportedly does
  not fully.
- No diarization: cannot tell who spoke in a multi-person room.
- No prosody/emotion awareness.
- No confidence-aware repair when STT mishears.
- No noise suppression, far-field tuning, or device gain calibration.
- No conversation search/export.
- No explicit turn-taking policy beyond VAD.

**Fix path:**
- Unify barge-in with a cancel token that stops LLM generation and TTS playback.
- Add `core/audio/speaker_id.py` and tag turns with speaker.
- Add `core/audio/prosody.py` and feed a compact user-state signal to the prompt.
- Add `core/dialogue.py`: repair, clarification, turn-taking.
- Persist transcripts to `reports/conversations/YYYY-MM-DD.jsonl`.

**Innovation:** **tone-aware mode** — detect stress/fatigue and change pace,
verbosity, and proactivity.

### 3.3 Perception — 3/10

**Exists:** `screen_process` captures one screen or webcam frame and injects it
after the tool call. Capability detection blocks the tool when unavailable.

**Gaps:**
- Snapshot-only; cannot watch, diff, or notice change.
- No OCR pipeline or structured UI understanding.
- No continuous audio perception (doorbell, alarm, name called).
- No presence detection (at desk, idle, on call, gaming).
- No file/system event perception.
- No sensor fusion.

**Fix path:**
- `perception/screen.py`: 1–2 fps sampler with perceptual-hash diff; OCR via
  Windows OCR or Tesseract; accessibility tree via `pywinauto`.
- `perception/audio.py`: VAD + optional sound-event classifier.
- `perception/presence.py`: idle, lock, face presence, foreground app.
- `perception/files.py`: filesystem watcher.
- `core/triggers.py`: natural-language watch rules compiled to subscriptions.
- Perception indicator in HUD and per-source retention.

**Innovation:** **ambient awareness without surveillance** — local-first,
event-based, opt-in per source.

### 3.4 Memory — 4.5/10

**Exists:** `memory/memory_manager.py` — JSON key-value store, categories,
prompt budget, lexical relevance scoring, `search_memory`, memory panel,
per-value length cap.

**Gaps:**
- No semantic memory; lexical matching misses paraphrases.
- No episodic memory (what happened, decisions, outcomes, mistakes).
- No consolidation; duplicates and contradictions are not resolved.
- No entity graph.
- No provenance or confidence.
- No correction workflow.
- No procedural memory.
- Plaintext at rest.

**Fix path:**
- `memory/store.py`: SQLite (WAL) with `facts`, `episodes`, `entities`,
  `relations`, `actions`, `embeddings`, `corrections`.
- Embeddings via `sqlite-vec` or numpy cosine; local model or Gemini with a
  privacy switch.
- `memory/consolidate.py`: nightly dedupe, contradiction resolution, decay,
  promotion.
- `memory/graph.py`: entity resolution and aliases.
- API: `remember()`, `recall()`, `forget()`, `correct()`, `why()`.
- Encrypt sensitive categories with a key from Windows Credential Manager.

**Innovation:** **memory with provenance and correction** — every fact has a
source, date, and confidence; a correction is a first-class event.

### 3.5 Cognition and planning — 5/10

**Exists:** `core/tasks/engine.py` — background tasks, budgets, checkpoints,
resume, steering, agent profiles in `agents/*.md`, restricted tools, research
pipeline with quote verification.

**Gaps:**
- No general planner (DAG with preconditions/effects).
- No verifier for non-research work.
- No replanning.
- No persistent goal store.
- No cost/risk-aware planning.
- No reflection.
- Only 2 parallel workers, not resource-aware.

**Fix path:**
- `core/cognition/planner.py`, `executor.py`, `critic.py`.
- `goals` table with status, priority, deadline, autonomy, budget, approvals.
- Resource-aware parallelism and cooperative cancellation.

**Innovation:** **plan–act–verify–explain** — visible plan, evidence, and undo.

### 3.6 Autonomy — 5.5/10

**Exists:** routine engine, quiet hours, proactive check-ins, background monitor,
reminders, background tasks with steering.

**Gaps:**
- Time-based only; no event triggers (app, file, email, network, battery,
  location, calendar).
- No autonomy levels per domain.
- No interruption budget or urgency model.
- No self-initiated goals with approval.
- No global pause/kill switch.
- No resource governor.

**Fix path:**
- `core/autonomy.py`: L0–L4 levels per domain, budgets.
- `core/triggers.py`: event subscriptions from natural language.
- `core/proactivity.py`: urgency scoring, interruption budget, channel choice.
- `core/governor.py`: psutil-based resource awareness; pause when gaming or
  rendering; battery-aware.
- Global pause control in HUD and dashboard.

**Innovation:** **autonomy contract** — a visible, editable agreement about what
JARVIS may do alone, what it must ask, and what it must never do.

### 3.7 Multi-agent — 4/10

**Exists:** agent profiles as Markdown, task workers, restricted tools, max 2
parallel.

**Gaps:**
- No inter-agent communication.
- No supervisor.
- No critic.
- No shared blackboard.
- No persistent agent memory.
- No dynamic specialization.

**Fix path:**
- `core/agents/bus.py`, `supervisor.py`, `critic.py`, shared blackboard.
- Per-profile episodic memory.

**Innovation:** **JARVIS as conductor** — supervisor + specialists + critic,
then one verified answer.

### 3.8 Action and actuation — 5.5/10

**Exists:** 23 action modules — computer control, browser, files, desktop,
messages, weather, flights, video, YouTube, code helper, dev agent, system
monitor, reminders, routines, proactive, background monitor, game updater,
screen processor. Outcome vocabulary, undo, confirm gate.

**Gaps:**
- Missing advertised integrations: WhatsApp, Telegram, Gmail, Calendar, smart
  home, screen agent, cloud agent.
- No unified action schema.
- No preconditions/effects.
- No idempotency.
- No dry-run mode.
- Undo coverage is narrow.
- No transactional multi-step actions.
- No physical-world bridge.

**Fix path:**
- `core/actions/schema.py`: typed `Action` with params, capabilities,
  preconditions, effects, idempotency, undo, dry-run.
- `core/actions/registry.py`, `dry_run.py`.
- Extend undo to compensate actions.
- Ship missing plugins or label them downloadable.

**Innovation:** **action contracts** — every action declares what it needs, what
it changes, how to undo it, and whether it is safe to retry.

### 3.9 Interfaces — 6.5/10

**Exists:** Qt HUD with panels, gauges, reactor, avatar, lip-sync, transcript
log, tasks/routines view, memory panel, providers panel, clipboard panel,
themes; phone dashboard with pairing, device login, revocation, uploads, phone
audio WebSocket, optional HTTPS; video on HUD.

**Gaps:**
- No public API.
- No PWA/offline dashboard.
- No accessibility layer.
- No conversation search/export.
- No explainability panel.
- No approval inbox.
- No multi-user profiles.
- No UI localization layer.
- No native mobile companion.

**Fix path:**
- `api/` with scoped tokens and OpenAPI.
- Dashboard 2.0 as a PWA.
- HUD command palette, conversation search, explainability drawer.
- Accessibility and localization.
- Onboarding wizard.

**Innovation:** **one assistant, many bodies** — desktop, phone PWA, cloud body,
and voice satellites share identity, memory, and goals.

### 3.10 Safety and governance — 4/10

**Exists:** confirmation gate, untrusted-content boundary, capability checks,
outcome vocabulary, undo, dashboard pairing/TLS/device revocation, background
agents separated from memory.

**Gaps:**
- No policy engine (per-tool permissions, filesystem scopes, network egress,
  secret access).
- No sandbox: plugins are arbitrary Python in-process with full privileges.
- No audit trail.
- Confirm gate coverage is narrow: messages, form submissions, purchases, and
  exfiltration have no gate.
- No taint tracking.
- No secret management: API keys in plaintext JSON; logs may contain transcripts.
- No retention policy.
- No signed plugins.
- Dashboard HTTP fallback may expose tokens on LAN.

**Fix path:**
- `core/policy.py`: capabilities, actor, context, risk, approval.
- `core/audit.py`: append-only JSONL/SQLite.
- `core/sandbox/`: out-of-process plugin host.
- `core/taint.py`: label untrusted content and gate actions derived from it.
- `core/secrets.py`: OS keyring; log redaction.
- `core/retention.py`.
- Plugin manifest with hashes/signatures.
- HTTPS by default or localhost-only.

**Innovation:** **capability-based JARVIS** — every tool call carries a scoped
capability; the model can never widen its own permissions.

### 3.11 Reliability — 5/10

**Exists:** reconnect logic, GoAway handling, model ladder, task checkpoints,
graceful shutdown, local engine fallback.

**Gaps:**
- No watchdog.
- No health checks.
- No crash reporting.
- No backups.
- No schema migrations.
- No structured logs.
- No circuit breakers for tools/plugins.
- No graceful degradation matrix.

**Fix path:**
- `core/health.py`, `core/watchdog.py`, `core/crash.py`, `core/backup.py`,
  `memory/migrations.py`, `core/logging.py`, `core/degrade.py`.

**Innovation:** **self-diagnostics** — JARVIS explains its own failures and the
fix.

### 3.12 Extensibility — 6/10

**Exists:** plugin loader, action loader, provider registry, agent Markdown,
routines, theme system.

**Gaps:**
- No MCP.
- No lifecycle hooks.
- No event subscriptions.
- No UI extension points.
- No schema versioning.
- No sandbox or dependency isolation.
- No registry/marketplace.
- Two extension systems with unclear boundaries.

**Fix path:**
- `core/mcp.py`.
- Plugin manifest with version, capabilities, events, UI, settings schema.
- Lifecycle hooks and event subscriptions.
- `core/plugins/sandbox.py`, `core/plugins/registry.py`.
- Document `actions/` = trusted, `plugins/` = community/sandboxed.

**Innovation:** **skill studio** — generate, sandbox-test, permission-review, and
install a new skill.

### 3.13 Testing and QA — 1/10

**Exists:** `providers/_tests.py` (not a real suite), no `tests/`, no CI, no
`pyproject.toml`, no lint/type config.

**Fix path:**
- `pyproject.toml`, `ruff`, `mypy`/`pyright`, `pytest`, `pre-commit`.
- `tests/unit/`, `tests/integration/`, `tests/ui/`.
- `evals/` with golden conversations, tool-choice accuracy, memory precision/
  recall, task success, latency, cost.
- `evals/redteam/` for prompt injection, exfiltration, destructive actions,
  plugin escape.
- CI on every PR.

**Innovation:** **conversation replay** — record audio, events, and tool calls;
replay deterministically to reproduce bugs and measure regressions.

### 3.14 Performance — 5/10

**Exists:** software-rendered HUD, avatar, reactor, gauges, background threads,
lazy imports, model ladder.

**Gaps:**
- No resource governor.
- No low-power mode.
- No profiling harness.
- No memory budget.
- No GPU acceleration.
- No caching.

**Fix path:**
- `core/governor.py`, `core/perf.py`, low-power toggle, cache layer, optional
  GPU path.

**Innovation:** **yield to the user** — detect gaming/rendering and go quiet,
defer tasks, resume later.

### 3.15 UX — 6/10

**Exists:** polished HUD, themes, avatar, lip-sync, panels, tasks/routines view,
memory panel, providers panel, clipboard panel, phone dashboard.

**Gaps:**
- No guided onboarding.
- No explainability.
- No conversation history/search.
- No approval inbox.
- No error recovery UX.
- No multi-user profiles.
- No accessibility.
- No mobile companion.

**Fix path:** onboarding wizard, explainability drawer, conversation search/
export, approval inbox, error cards with fixes, profiles, accessibility, PWA.

**Innovation:** **JARVIS explains itself** — plain-language rationale, evidence,
and one-click undo.

---

## 4. Top innovations

1. **Continuity engine** — one identity, memory, and goal state across bodies.
2. **Autonomy contract** — per-domain levels, budgets, visible agreement.
3. **Capability-based security** — scoped tokens; no self-escalation.
4. **Memory with provenance and correction** — source, date, confidence.
5. **Perception triggers** — “when X happens, tell me”.
6. **Plan–act–verify–explain** — visible plan, evidence, undo.
7. **JARVIS as conductor** — supervisor + specialists + critic.
8. **Action contracts** — preconditions, effects, idempotency, dry-run.
9. **Skill studio** — generate, sandbox-test, permission-review, install.
10. **Yield to the user** — resource-aware governor.
11. **Self-diagnostics** — detect and explain its own failures.
12. **Tone-aware mode** — prosody-aware responses.

---

## 5. Phased roadmap

### Phase 0 — Truth and hygiene (1–2 weeks)
- Reconcile readme with reality; add generated `docs/CAPABILITIES.md`.
- `pyproject.toml`, `ruff`, `mypy`/`pyright`, `pytest`, `pre-commit`, CI.
- Unit tests for outcome, confirm, undo, memory scoring, routines, task
  checkpoints.
- `core/logging.py`, `core/audit.py`, `core/crash.py`.
- `core/backup.py`, config schema versioning.
- Remove or label dead references.

**Exit:** CI green; no advertised-but-absent feature unlabeled; every tool call
auditable.

### Phase 1 — Kernel, policy, extensibility (3–4 weeks)
- `core/events.py`, `core/state.py`, `core/kernel.py`.
- Extract session/tool router/audio/vision modules from `main.py`.
- `core/policy.py` with capabilities; enforce in dispatch and task tools.
- `core/sandbox/`; plugin manifest.
- `core/mcp.py`; health/watchdog.

**Exit:** a plugin cannot read files or open sockets unless granted; every tool
call passes policy; app survives a subsystem crash.

### Phase 2 — Memory and perception (4–6 weeks)
- `memory/store.py` (SQLite + embeddings), consolidation, entity graph.
- Episodic memory from conversations and actions.
- `perception/` + `core/triggers.py`.
- Memory panel with provenance, correction, forget.
- Privacy controls and perception indicator.

**Exit:** semantic recall beats lexical on a benchmark; “when X, tell me” works
for screen/file/app events; memory survives restart and consolidation.

### Phase 3 — Cognition and autonomy (4–6 weeks)
- Planner, executor, critic.
- Goal store and autonomy levels; approval inbox.
- Proactivity and interruption budget.
- Multi-agent bus, supervisor, critic, blackboard.
- Resource governor and low-power mode.

**Exit:** a multi-step goal with a failed step is replanned and verified;
autonomy contract blocks a disallowed action; background work yields during a
fullscreen game.

### Phase 4 — Interfaces and ecosystem (ongoing)
- Dashboard 2.0 PWA.
- Local API with scoped tokens and OpenAPI.
- Onboarding, explainability, conversation search/export.
- Accessibility and localization.
- Skill studio and catalog.

**Exit:** a phone can complete a task end-to-end; a third-party tool can
integrate via API; a new skill can be generated, tested, and installed safely.

### Phase 5 — Evaluation and hardening (continuous)
- Evals: tool choice, memory, task success, latency, cost, safety.
- Red team: prompt injection, exfiltration, destructive actions, plugin escape.
- Chaos: network loss, model outage, corrupt config, full disk.
- Performance and load tests.

**Exit:** regression suite catches a deliberately introduced bug; red-team suite
blocks the top 10 attacks.

---

## 6. Success metrics

| Metric | Today | Target |
|---|---:|---:|
| Tool-choice accuracy (golden set) | unknown | > 95% |
| Task success (multi-step) | unknown | > 85% |
| Memory recall precision@5 | lexical baseline | > 90% |
| Latency p95 (voice turn) | unmeasured | < 1.5 s |
| Crash-free sessions | unmeasured | > 99% |
| Destructive actions with audit + undo | partial | 100% |
| Advertised features present | ~60% | 100% |
| Test coverage (core) | 0% | > 70% |

---

## 7. What is genuinely strong

- The outcome vocabulary (`done`/`unverified`/`failed`/`ask`) is better than
  most commercial assistants.
- The research verifier that checks quotes against saved pages is real
  engineering.
- Background task checkpointing and steering are excellent.
- Separating web and memory in background agents is a genuine security insight.
- The threading contract and `player` facade are the right architecture.
- The HUD is distinctive and worth preserving.
- The local provider pipeline and model ladder give real resilience.

The foundation is good. The problem is that the system is held together by a
very large `main.py`, prompt discipline, and good intentions rather than
enforced contracts. The reforms turn those intentions into architecture.

---

## 8. Recommended order

Do not start with a big rewrite. Start with the visible vertical slice that makes
JARVIS feel present — **watch triggers + activity/audit** — then Phase 0
(hygiene), then Phase 1 (kernel + policy + sandbox), then memory/perception,
cognition/autonomy, and interfaces.

If a visible win is the priority, the vertical slice is:

1. **Watch engine** — file appear/change, process start/stop, window appear.
2. **WATCHES panel** — see and cancel watches.
3. **ACTIVITY panel + audit log** — see every tool call, duration, result.
4. **Memory provenance** — source/date/confidence and correction.
5. **Event triggers for screen/app/file events** — the full ambient layer.

This demonstrates JARVIS-class behavior in weeks, not months.
