# Agent Harness module

One Orqella module that hosts coding-agent harnesses. OpenCode, Claude Code,
Codex, Gemini, Copilot, and other ACP agents all render in the same conversation
UI; arbitrary commands can run as one-shot `exec` harnesses. A harness can also
declare web and terminal destinations; the startup destination setting chooses
which one a visit from the sidebar opens. Web destinations use `app.open`; TUI
destinations render in an embedded PTY owned by this module. Null handling in
`backend/registry.py` keeps older registry files loadable.

## Layout

- `backend/server.py` — loopback HTTP API and WebSocket event stream.
- `backend/registry.py` — built-in harness definitions, validation, probing.
- `backend/sessions.py` — session index, transcripts, normalized events, the
  ACP host implementation (permissions, filesystem, terminals), and the `exec`
  driver.
- `backend/embedded.py` — PTYs for the TUI startup destination rendered inside
  the Agent Harness page. These sessions are separate from the Terminal module.
- `backend/acp.py` — ACP v1 client (JSON-RPC over stdio), process lifecycle, and
  terminal management.
- `backend/acp_features.py` — connection-scoped routes, child sessions,
  negotiated v1 features and form validation.
- `backend/opencode.py` — OpenCode web-workspace helper. The default OpenCode
  transport uses `backend/opencode_service.py` (managed HTTP and SSE).
- `backend/turns.py` — hub-owned editable follow-ups and delivery IDs.
- `backend/transcript.py` — bounded JSONL snapshots, cursors and catch-up.
- `ui/index.html` + `app.js` — conversation workspace. `timeline.js` renders
  normalized events; `requests.js` handles live questions and approvals.
- `ui/overview.html` + `overview.js` — harness switcher, prompt launcher, recent
  sessions.
- `ui/settings.html` + `settings.js` — standard custom settings editor.
- `ui/vendor/markdown.js` — bundled CommonMark/GFM renderer (marked + DOMPurify)
  used by `common.js` for chat and tool output.

## Contracts

- Every settings host gets the same registry, conversation default and startup
  destination. Use `backend.request` and explicit Save; do not require shell
  messages or a particular frame name. Preserve unedited registry entries.
  `default_harness` is a first-launch seed only. The saved registry owns the
  default even when the chosen executable is temporarily unavailable.
- `GET /api/registry` supplies a whole-registry `revision`. Require it on
  every write, including POST. The sidecar rotates revisions after a commit
  and on restart. Discovery does not change them. Send a fresh `save_id`
  (32 lowercase hex digits) on each Save; after a lost reply, read once and
  compare `last_save` without replay. These fields belong to the running
  sidecar, not `harnesses.json`. Keep conflicted edits visible and require
  explicit discard before reloading.
- The registry owns the startup destination (`landing`) and each harness's
  optional `web` and `tui` destinations. Keep options derived from the enabled
  registry rather than hard-coding agent names. Older registries without these
  fields must keep loading, and missing built-ins are appended.
- A visit to the page first asks `/api/startup`. When the destination is not
  Orqella, do not initialize the conversation workspace or load sessions; show
  the selected Web UI launcher or embedded TUI instead.
- Never use the startup destination when `session`, `harness`, or `cwd` is
  present (or `stay=1`): `agent.prompt`, `conversation.open`, Build, and the
  module's own session links must open the conversation in the Orqella
  workspace.
- TUI destinations are embedded PTYs owned by `backend/embedded.py` and rendered
  by `ui/app.js` in the Agent Harness page. Do not navigate to the Terminal
  module or share its sessions, tabs, or storage. One embedded TUI per harness,
  reattached by harness id, and only while it is running. Independent views may
  keep different harness TUIs alive. A changed command/folder cannot replace a
  running TUI without explicit restart. Renderer recovery validates the exact
  saved session and never calls the start endpoint.
- Use `ORQELLA_HOST_HOME` for host paths; `HOME` is the module home. Strip
  `ORQELLA_*` variables from every child process, except the deliberate
  `ORQELLA_BIN`/host-`HOME` handoff for the Orqella MCP server.
- ACP sessions receive the Orqella MCP server from `SessionManager.mcp_servers`
  when enabled. The server command must be the daemon's `ORQELLA_BIN` (or a
  verified fallback), and its `HOME` must be the host home, not the sidecar's
  sandboxed `HOME`.
- Every public session exposes the active model as
  `{id,label,provider,variant}`. Keep it updated from ACP config options and
  managed-service session info, and emit a `model` event on change so the
  workspace header stays current.
- Harnesses use their own login and configuration. The module never stores API
  keys or service passwords. Pass OpenCode's one-use pairing path only as
  `app.open`'s sensitive `handoff`. Let the isolated app redeem it. Never
  redeem it in the sidecar or put a session token in the destination.
- ACP filesystem and terminal delegation is opt-in per harness in settings.
  Paths are confined to the session root set, terminal environments are
  sanitized, output is capped, and every command and write is appended to
  `data/audit.jsonl`.
- Discovery is read-only. `POST /api/opencode/service/start` and
  `POST /api/sessions` are explicit actions.
- `GET /api/opencode/service` and `GET /api/harnesses` must never start a
  process.
- Module WebSocket URLs are relative to the page so the same code works on a
  remote node (`/n/<node>/m/agent-harness/ws/...`).
- Overview cards open the full workspace through the `module.open` host API.
- Existing harness history is discovered through ACP `session/list` and adopted
  on demand. Adopting registers the local row before `session/load` so replayed
  history has a transcript to land in. Never scan harness-specific storage. The
  rail collapses inactive local and discovered conversations into History.
  Keep the selected session, active work and drafts visible. Search both lists.
- Delete calls ACP `session/delete` when advertised, removes the local record and
  transcript, and records a tombstone in `data/hidden_sessions.json` so a cached
  `session/list` cannot resurrect the conversation. Deleting history directly
  uses the same tombstone/native-delete path.
- Conversation density controls thought/tool visibility; do not remove events
  from the transcript for it.
- Route callbacks by live connection and upstream session ID, and address
  client requests by local session ID. Do not infer support from an agent name.
  Replay is never an instruction to reopen a permission or form. Reconcile
  against the authoritative pending list at WebSocket ready.
- On mobile Enter inserts a newline. Desktop Enter and the submit button
  queue during a turn. Only explicitly requested, supported steering
  may change an active turn. Keep pending prompts and attachments out of
  transcripts until delivery, and never retry ambiguous delivery automatically.
- Streaming chunks are coalesced before markdown is re-rendered. Rebuilding a
  whole message per delta is quadratic DOM work and can keep a web process at a
  full core; keep the scheduled render path.
- The composer Options panel lists actions with shortcut hints on desktop.
  Every row is a button that performs its action.
- Historical `status` events are not authoritative. Skip them during transcript
  replay; the session row/WS `ready` event and native activity hint drive the
  header. For managed-service sessions the live session times override the
  stored status, and `idle`/`working` must mean the same thing in the rail and
  header.
- Opening a session may refresh history from the harness when its activity is
  newer than the stored transcript. The refresh endpoint preserves a backup and
  restores it if the harness does not replay.

## Tests

```bash
python3 -m unittest discover -s backend -p 'test_*.py'
node --test ui/test_common.js
orqella module check .
```

Add backend tests under `backend/test_*.py`; the mock ACP agent lives at
`backend/tests/mock_acp_agent.py`. `backend/test_embedded.py` covers the
embedded TUI, and `ui/test_common.js` covers startup-destination and deep-link
routing. Run both commands before publishing.
