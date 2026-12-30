<p align="center">
  <a href="https://orqella.io">
    <img src="logo.png" alt="Orqella" width="96">
  </a>
</p>

<h1 align="center">Agent Harness</h1>

<p align="center">
  One workspace for the coding agents on your Orqella machine.
</p>

<p align="center">
  <a href="https://orqella.io">Website</a> ·
  <a href="https://github.com/orqella/orqella#install">Install Orqella</a> ·
  <a href="https://orqella.io/docs/">Documentation</a> ·
  <a href="https://github.com/orqella/orqella-agent-harness/releases">Releases</a>
</p>

![Agent Harness workspace](docs/screenshot.png)

Agent Harness brings OpenCode, Claude Code, Codex, Gemini, GitHub Copilot, and
other ACP agents into the same conversation UI. Each session has its own
workspace, transcript, model, and mode, with streamed messages, tool activity,
approvals, plans, diffs, and terminals.

## Start here

Agent Harness is installed by default by `orqella setup`. If it is missing,
install it from **Settings → General → Install module**, or run:

```bash
orqella module install https://github.com/orqella/orqella-agent-harness
```

Then open **Agent Harness** in the Orqella sidebar, select **New session**,
choose an agent and folder, and send a prompt. If you do not have a coding agent
yet, use **Settings → Agents → Install OpenCode** to install one with a free
default model.

The module needs Python 3.9+ on the Orqella machine. Its sidecar runs
unsandboxed because it launches agent processes and reads their local
configuration. Review the permission sheet before installing.

## Supported agents

| Agent | What it needs |
| --- | --- |
| OpenCode | `opencode` on `PATH`. Orqella shares its managed service, so sessions stay live with the OpenCode app. |
| Claude Code | `claude-agent-acp` on `PATH`, or the npx fallback. Sign in with `claude`. |
| Codex CLI | `codex-acp` on `PATH`, or the npx fallback. Sign in with `codex login`. |
| Gemini CLI | `gemini` on `PATH` (runs `gemini --acp`). Sign in with `gemini`. |
| GitHub Copilot CLI | `copilot` on `PATH` (runs `copilot --acp`). Sign in with `copilot`. |
| Custom ACP | Any ACP v1 agent or adapter over stdio. Supply the executable and arguments separately. |
| One-shot command | Put `{prompt}` in an argument, or the prompt is appended. |

Open **Agent Harness settings** to edit, disable or add agents. Availability
checks look for executables. **Probe** runs a version check on the saved command.
Enable **Allow adapter fallback (npx)** there to use the npx adapters; it needs
Node and network access on first run.

## The workspace

On hosts advertising device-local view recovery, the workspace automatically
checkpoints unsent conversation drafts, attachments that fit the host's storage
limit, the selected conversation and uncertain deliveries. Reload restores
them only after the host verifies the original machine and installation.
Missing or changed conversations retain their drafts in a selectable recovery
panel. Recovery never creates/adopts a conversation or resends a prompt.

Storage errors are visible and keep the current draft in place. Large images
may exceed the host's checkpoint limit; keep that workspace open until the
attachment is sent or explicitly removed. Drafts stay on this device and are
cleared by the host's explicit sign-out/discard controls. Hosts without the
recovery capability retain drafts only in the live page.

- **Sessions** keeps the selected conversation, active work and drafts in view.
  Inactive conversations move to **History**. Search covers both lists by title,
  agent or folder. **Find agent history** asks installed agents for sessions
  they can list. Opening one imports its history when supported. An agent that
  cannot reopen a session leaves a readable local transcript.
- **Compact** groups related activity. Use **Expanded** for details or
  **Answers only** to minimize activity. **Alt+E** or **Ctrl+Shift+E**
  expands or collapses everything.
  Scroll up to read earlier messages; **Latest** resumes following the stream.
- On mobile, **Enter** inserts a new line. Tap **Send** or **Queue** to submit.
  On desktop, **Enter** submits and **Shift+Enter** inserts a new line. Edit or remove
  queued messages from any connected Orqella client. A successful turn releases
  the next message. After cancellation, failure or uncertain delivery, check
  the transcript before resuming the queue. **Steer now**, when offered, sends
  input into the running turn instead. **Stop** requests cancellation.
- **Working…** appears below the latest message while the agent runs, including
  in **Answers only**. It clears when the agent finishes or needs your input.
- **Approvals and questions** stay above the prompt in every view. Other
  devices see outstanding requests too. **Details** opens the inspector on
  narrow screens. Plans, file details, tool output, reasoning, usage, image
  input, model and mode controls depend on what the agent reports.
- **Slash commands** come from the agent or managed service. Type `/` to
  browse them. Use **Options** for additional settings and keyboard shortcuts.
- **Startup destination** is set in **Settings → Modules → Agent Harness**. A
  visit from the sidebar can open this workspace, an agent Web UI, or an
  embedded TUI. Conversation links always open the Orqella workspace.

## Settings and permissions

- Every shell with custom module settings can host the agent registry, the
  default for new conversations and the startup destination. Choose **Save
  settings** to apply all three. Setup seeds the first launch only. A missing
  executable stays selected so you can reinstall it or choose another.
- If another editor saves first or the agent service restarts, your draft
  stays visible and Save is disabled. Copy the changes you want to keep,
  then choose **Reload → Discard and reload** and reapply them to the
  latest settings. **Keep editing** cancels the reload. If the save reply
  is lost, the editor checks the last save once without sending it again.
  A failed reload keeps your edits on screen.
- The official shell shows the same editor in **Settings → Modules → Agent
  Harness** and **Settings → Agents**. Build and background jobs use the
  serving hub's separate agent configuration. Adapter fallback, concurrency,
  transcript retention and Orqella MCP tools are regular module settings.

The module requests `backend`, `storage`, `app.open`, and `fs.pick`. `backend`
runs the sidecar and manages agent processes; it requires the
unsandboxed-sidecar acknowledgment.

Agents can receive the local Orqella MCP server. The read-only profile is the
default; the dev profile adds module and build tools.

## Security and data

Agent Harness is model-directed code execution. It mediates the agent but does
not sandbox it.

- File and terminal delegation are controlled per agent. Paths stay inside the
  session workspace, commands use a stripped environment, and every write or
  command is recorded in the transcript and `data/audit.jsonl`.
- Built-in agents use their own login and configuration. A custom agent's
  environment is stored in the module registry, so use `${VAR}` to reference
  secrets from the daemon environment instead of pasting them.
- Transcripts are local, included in `orqella backup`, and kept for 30 days by
  default. Deleting a session removes its transcript.
- Drafts stay in memory in the open workspace. Queued messages stay in hub
  memory until sent or removed; restarting the sidecar discards the queue.

## Troubleshooting

- **Agent not installed:** select **Probe** in **Settings → Agents**, then
  install the adapter or enable the npx fallback.
- **Login required:** run the agent once in a terminal using its login hint.
- **Web UI does not open:** check the agent URL and proxy mount. For OpenCode,
  confirm its service is running.
- **TUI does not start:** confirm the terminal command is on `PATH` and the
  session folder exists.
- **An agent seems stuck:** check for an approval or question above the prompt.

## Development

```bash
python3 -m unittest discover -s backend -p 'test_*.py'
node --test ui/test_common.js
orqella module check .
```

See [`AGENTS.md`](AGENTS.md) for the module contracts and
[`backend/tests/mock_acp_agent.py`](backend/tests/mock_acp_agent.py) for the
test fixture.

MIT licensed. See [`LICENSE`](LICENSE).
