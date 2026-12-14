<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/fubala-logo-dark.svg">
  <img src="docs/brand/fubala-logo-light.svg" alt="Fubala" width="180">
</picture>

# Fubala: file the work, the AI delivers it, you manage at the gates

You file the work as stories. The pipeline specs it, codes it, verifies it, reviews it and lands it.
You decide only at the gates: approve, or reject with a reason that goes to the next run.

![The Fubala story board](docs/images/board.png)

*The story board. The screenshot shows demo data.*

<!-- SCREENSHOT TODO: a story at the spec gate, showing the spec, the AI review verdict and the approve/reject buttons -->
<!-- SCREENSHOT TODO: a story at the code gate, showing the diff, the verify result, the review evidence and the gate checks -->

## How it works

A story moves through fixed stages:

spec → AI review → spec gate → executing → verify → AI review → code gate → landing

The AI writes the spec and an AI reviewer checks it. At the spec gate a decision is made on the spec.
The coder then works in its own worktree, the project's verify command runs, and an AI reviewer checks
the diff. At the code gate a decision is made on the result. Then the story lands. Each gate is
decided by a human or, when you set it to auto, by machine checks only.

## What enforces quality

- **Two gates with named checks.** `evaluate_spec_gate` and `evaluate_code_gate` (`runner.py`) run
  checks such as `ai_spec_review_approved` and `verify_green`. The gate modes `gate_spec` and
  `gate_code` are human or auto. Once a human has rejected a story, auto no longer applies
  (`human_rejected`).
- **A verify command per project.** `Project.verify_command` is run by the pipeline
  (`resolve_verify_command`, `_run_verify_command`) before the code gate.
- **Mutation evidence in the AI review.** The code reviewer names key production lines to mutate
  (`prompts/code_reviewer.md`); `review_evidence.py` generates and validates the mutations and
  checks whether the tests killed them all (`all_mutations_killed`).
- **A failed verify needs a written reason to override.** Approving with `override_verify` requires a
  justification (`schemas.py`, the approve route in `routers/stories.py`).
- **A session can fail on purpose.** A deliberate fail records the reason, what is missing and what
  would unblock it, and is not retried automatically. In the spec stage an optional `fubala_wait`
  date parks the story until then (`failfast.py` `parse_fail`; `runner.py`).
- **Review cycles end in a quality gate.** Landed commits trigger a review story
  (`review_cadence.py`, `review_trigger.py`); queued code stories wait behind an open review
  (`review_freeze.py`). Review methods are in `move_check.py`, `review_methods.py` and
  `complexity_review.py`.
- **Coordinators, intake and triage.** A project can have a coordinator (`Project.coordinator`). Intake
  stories wait as `unrefined`, and when a coordinator is set only that coordinator can accept or
  decline them (`_triage_guard`).
- **Tiers and proposals for scope growth.** A tier 2 story needs a project coordinator, or it becomes
  tier 3 (`effective_tier`). A story filed with a `proposal` is forced to tier 3 and status
  `proposed`; it is released or declined (`release_proposal`, `decline_proposal`) or vetoed
  (`veto_story`), with matching MCP tools.
- **Landing through a merge train.** A project can enable `merge_train` (`train.py`); without a
  train, an optional post-merge check runs (`post_merge.py`).
- **Provider limits.** A usage-limit answer holds the provider until its reset time; the active holds
  are listed at `GET /api/v1/providers/limits`.
- **Secret redaction.** `redact_secrets` (`guardrails.py`) masks known secret patterns in text.

## Features

- **Gates.** The spec gate and the code gate are each human or auto. A reject carries a reason that is
  fed into the next run of the story. Details: [lifecycle](docs/reference.md#story-lifecycle--guardrails)
  and [process guard rails](docs/process-guard-rails.md).
- **Projects and coordinators.** Each project has its own verify command and an optional coordinator.
  Tiers and proposals control scope growth. See
  [projects and permissions](docs/reference.md#projects--permissions-zcode-style) and
  [process guard rails](docs/process-guard-rails.md).
- **Epics and target branches.** Group stories in an epic with dependencies, and give an epic its own
  target branch. See [epics and dependencies](docs/reference.md#epics--dependencies).
- **Story kinds.** `code` runs the full worktree pipeline, `info` makes the document the deliverable,
  `prep` delivers child stories that depend on it. See [reference](docs/reference.md).
- **MCP and REST.** REST is the `/api/v1` API behind a Bearer token. MCP is served at `/mcp` behind
  the same token, and every route has a tool or a listed exclusion. See the
  [API table](docs/reference.md#api) and [connecting to MCP](docs/INSTALL.md#mcp-for-ai-agents-http).
- **Schedules.** A cron schedule files a story at each match. See
  [scheduled stories](docs/reference.md#scheduled-stories).
- **The board UI.** A web board shows every story and its stage. See
  [run transparency](docs/reference.md#run-transparency-live-activity-diff-viewer-budget-meters).

## Get started

See [docs/INSTALL.md](docs/INSTALL.md) for setup, providers, MCP and operations, and
[docs/README.md](docs/README.md) for the full docs index.

## Design principles

1. **One server owns state.** No orchestration in UI processes.
2. **Every consumer is an API client.** The web UI gets no privileged paths.
3. **One engine.** Every model call runs through Claude Code headless.
4. **Provider-agnostic model identity.**
5. **Status transitions are the control plane.**
6. **Human gates stay human** until you set a gate to auto.

## License

MIT licensed, see `LICENSE`. Contains no code from the
AGPL-3.0 upstream — concepts and design lessons only.
