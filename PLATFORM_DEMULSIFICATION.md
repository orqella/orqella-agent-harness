# Platform demulsification — Agent Harness

Branch: `platform-demulsification` · PR target: `main`

[Shared tracker](https://github.com/orqella/orqella/blob/platform-demulsification/docs/platform-demulsification/README.md) ·
[Full plan](https://github.com/orqella/orqella/blob/platform-demulsification/docs/platform-demulsification/PLAN.md)

This is the long-running research, prototyping, development, integration and
completion branch for this repository. Status: implementation in progress.

## Responsibilities

- P1/M2/M5: prove draft-bearing continuity and implement scoped/versioned
  checkpoints for supported composer and conversation view state.
- M1: preserve the standard registry/settings editor through new settings
  navigation, including pending edits and explicit revision-checked Save.
- M3: independent conversation and forwarded-app destinations, with exact
  session/target identity and existing startup/deep-link semantics.
- Preserve pending delivery IDs, attachment state and module-owned embedded
  TUI attachment behavior across supported transitions.

Never replay uncertain prompts, registry writes or consumed app-login handoffs.
Keep application-owned login separate from Orqella scoped access. Coordinate
shared host contracts in Core/Kit and settings integration in Dashboard.

## Completion evidence

Use actual drafts and active sessions through launcher closure, reconnect,
renewal and renderer loss. Verify separate view drafts, unchanged identity,
no duplicate submissions and safe old-host behavior.

## Preparation checks

Existing baseline checks passed: 140 backend unit tests and 6 UI common tests.
The seed is documentation-only; these do not establish the planned lifecycle.

## Device-local conversation recovery

The workspace now uses Core's optional `viewState` contract to checkpoint
unsent text/attachments, selected conversation and uncertain delivery IDs.
Conversation identity includes local ID, harness, upstream ID and working
directory. Missing/changed conversations retain selectable drafts without
automatic adoption or creation. Restore never submits the saved outbox.
Storage failures remain visible; the live workspace keeps its contents.

Verification: 140 backend tests, 9 UI unit tests, syntax and module validation
passed. A real-daemon/Chromium journey using the packaged Kit and deterministic
ACP fixture passed: two independent conversation drafts, selected-conversation
reload, an interrupted submission with no replay, and a draft retained after
its conversation was deleted externally. No real agent/provider was invoked.

The integration also exposed consecutive reloads before a replacement
checkpoint; Core `e4edf60` retains opaque ancestry for that case. Full native
renewal and physical-phone acceptance remain open.

## Embedded TUI recovery

The workspace checkpoints the exact TUI ID, harness, creation time and folder.
Renderer restoration reads the current session list and attaches only that
running session. An ended or changed session requires an explicit restart.
An unconfirmed start remains pending across reload; no input or start request
is replayed. Unavailable recovery storage requires an explicit start.
Conversation deep links continue to take priority over TUI restoration.

Different harnesses can stay alive in independent windows. A new command or
folder cannot replace an existing running harness without explicit restart.

Verification: **141 backend tests**, **10 UI unit tests**, module validation,
and **6 browser journeys** passed. The real-daemon TUI journey crashes Chromium's
renderer, restores opaque history in a fresh renderer, reattaches with one
original start and no repeated input, refuses an ended session, and retains an
unconfirmed start after losing its reply. This is browser-host acceptance;
native WebView and physical-device coverage remains open.
