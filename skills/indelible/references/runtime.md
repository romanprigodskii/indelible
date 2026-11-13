# Runtime adapter: Claude, ChatGPT Work and Codex

Read once at setup. Choose by available capabilities, not the product name.

## File mode

- A full session needs Python 3.9+, readable skill resources, and an approved,
  learner-owned folder that persists between conversations. A local project or
  a connected computer folder can qualify. An uploaded file, project instructions,
  assistant memory or a temporary code container alone cannot.
- Resolve `SKILL_DIR` from the loaded `SKILL.md`. Use the absolute script path
  in every call, plus `--workspace` when the working folder is elsewhere.
  `CLAUDE_SKILL_DIR` is optional; no OpenAI-specific environment variable is needed.
- In a confirmed lasting folder, use `ind doctor --quick` to check Python and
  workspace availability. A real workspace uses the same JSON/JSONL schema on
  all hosts; no conversion is needed when switching between assistants.
- New workspaces receive `CLAUDE.md` and `AGENTS.md` at their root and inside
  live subjects. `CLAUDE.md` remains the canonical learner notes and generated
  summaries file. `AGENTS.md` routes Codex-compatible hosts to it; never copy
  learner notes between two files or maintain divergent records.
- For an existing workspace opened from Codex or ChatGPT Work, run
  `ind instructions` once to add the routing adapters. It preserves text outside
  its managed block, keeps a backup of a changed existing file, and skips legacy
  and shadow subjects. It changes no learning records. Refreshing instructions
  in the current chat does not guarantee that the host reloads them mid-turn.
- The brief's section headed `-- for Claude, do not read aloud --` is private
  tutor context on every host. Do not read it to the learner. Names such as
  `--by claude`, `CLAUDE.md` and existing schema fields stay as they are.
- Use the learner's time zone and the current time supplied by the host; ask
  only if unavailable. Never set `INDELIBLE_NOW` in real study: it is a fixture
  clock for examples and tests.

## Isolated sheet builder

The builder is a separate agent context that can write files, run the CLI and
return only the one-line build result. Use the host's available Agent/Task or
`spawn_agent` capability, with `assets/prompts/builder.md` and its filled inputs.
When supported, start with a fresh context (`fork_turns: "none"`), not the
learner's entire transcript. Wait for the result before issuing the sheet.
Do not forward its conversation, file writes, answers or tool traces into chat.
Do not use a new user-visible chat as the builder.

This skill authorizes builder delegation only for actual sheet construction.
A runtime can still forbid it or lack the tool. If no isolated builder is
available, keep file tracking and read-only status, but use exercises in the
learner's own book with its answer pages left closed until submission. Explain
that new keyed sheets cannot be generated here. Results from a manual exercise
stay `[unverified]`; do not invent CLI evidence, keys or grades to fit them.

## Files, calendar and session timing

- File tool names differ between hosts. Use available file-writing and shell
  tools; never print answers into a shell command or chat to create a key.
- Return actual absolute file links when the host supports them. If attachments
  cannot be read as files, ask for a usable upload or typed answers; never claim
  evidence was ingested without a successful CLI result.
- Use a connected calendar only if it supports the required operation. Preview,
  obtain the learner's authorization, write, then read back. The available
  connector and its permissions decide what is possible. Otherwise use `.ics`
  export or the generated week view. No connector is required for study.
- Recheck elapsed time at each interaction. Give the 10-minute warning when
  observed, and close within the budget. Promise an alert between messages only
  if an actual notification mechanism is available and has been configured.

## No lasting folder or Python

Load [manual.md](manual.md), also usable as standalone ChatGPT instructions.
Do not bootstrap a temporary full workspace or treat uploaded knowledge files
as a writable database. Do not claim this repository is installed as a ChatGPT
plugin just because the learner uploaded its instructions. Plugin packaging,
local skill discovery and account-level plugin installation are separate steps.
