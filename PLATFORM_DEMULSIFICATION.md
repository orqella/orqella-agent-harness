# Platform demulsification — Agent Harness

Branch: `platform-demulsification` · PR target: `main`

[Shared tracker](https://github.com/orqella/orqella/blob/platform-demulsification/docs/platform-demulsification/README.md) ·
[Full plan](https://github.com/orqella/orqella/blob/platform-demulsification/docs/platform-demulsification/PLAN.md)

This is the long-running research, prototyping, development, integration and
completion branch for this repository. Status: prepared; awaiting the owner's
implementation `/goal`.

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
