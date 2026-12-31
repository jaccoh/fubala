# Process guard rails

This page describes the process guard rails as the code implements them. The design was
story `829f076e`; where a child story changed the design, this page follows the code. All
routes are under `/api/v1`. MCP tool names come from `ROUTE_TOOLS` in
`backend/app/mcp_tools.py`.

The owner's decision of 17 Nov that the guard rails carry out:

> "Ik wil niet initiatief stoppen ... maar begeleiden en begrenzen"

> "Ik wil ook niet baby sitten"

> "soms hebben epics nieuwe stories nodig .. en dat mag"

## Caller identity

Every request resolves to one role (`resolve_caller` in `backend/app/auth.py`):

- **`human`**: the Bearer token is an unrevoked human token (its sha256 is in the
  `HumanToken` table), or the `fubala_session` cookie is a human cookie (`h.` plus an HMAC
  of that hash). `POST /auth/session` with a human Bearer token sets this cookie.
- **`legacy`**: the shared API token or its cookie while no unrevoked human token exists.
  This is the bootstrap state; `require_human` checks pass, so an install without an owner
  behaves as before.
- **`agent`**: the API token or its cookie once an unrevoked human token exists, and, with
  auth off, any caller without a credential. Code that runs without a request (the runner,
  the scheduler, prep-children creation, a direct MCP tool call) is also `agent`
  (`caller_role`).

With auth on, a caller without a valid credential gets 401. The client address gives no
rights, localhost included. Only the health paths and `POST /auth/bootstrap` are open.

An MCP tool call keeps the rights of its caller: the API token acts as above, and a human
token is recorded as `human` but has the rights of an `agent`.

`GET /auth/whoami` (tool `whoami`) returns `{role, bootstrap}`. Story and epic events record
the caller as `actor_role`.

### Gate decisions

Every approval, rejection, discard, retry to `human_review` and train force-merge adds a
`gate_decision` event (`backend/app/gate_decisions.py`): `decision`, `gate`, `by`,
`actor_role`, `actor_label` (human token only), `reason`, `override_verify` and
`review_skipped` (a code approval with no AI review verdict since the story last went to
`executing`). The role comes from the request, never from the body; automatic approvals are
`auto`. A conflict round is no approval and records none. This only records: it adds no
gate and no permission.

MCP forwards the caller's identity to the in-process API: a human token through `/mcp` is
recorded as `human` and still authorised as `agent`. The role shows
which token was used, so an agent holding a human token is recorded as the owner.

`get_story` and the story page show each decision in plain words, for example "approved by
<label> (owner)", "(agent)", "(automatic)". An older event without a role reads
"(role not recorded)".

A refused action returns 403 with
`human-only action <action>: agents are refused; <hint>`. `require_human` allows `human`
and `legacy`; `require_human_token` allows only `human`.

### Owner bootstrap

- `FUBALA_OWNER_BOOTSTRAP` is a single-use secret in the deployment env. At boot
  (`_apply_owner_bootstrap` in `backend/app/main.py`) the backend pops it from
  `os.environ`, so coder subprocesses never inherit it, and keeps only its sha256 in
  memory.
- `POST /auth/bootstrap {label, secret}` (`backend/app/routers/auth.py`) issues the first
  human token. It returns 409 when an unrevoked human token exists, and 403 when no secret
  is configured, the secret is wrong, or the secret's hash is already in the
  `owner_bootstrap_used` setting. The Bearer token is never treated as authority here.
  The response is the only place the token value appears:
  `{"token": "<human token>", "hint": "<last 4 chars>"}`.
- The route has no MCP tool (it is in `EXCLUDED`): the secret and the token must never
  enter an LLM context.
- The design named `/auth/setup`, a password and scrypt. The code has no password login: a
  human is a human token, and the hash is sha256.

### Human tokens and recovery

- `POST /auth/human-tokens {label}`, `GET /auth/human-tokens` and
  `DELETE /auth/human-tokens/{token_id}` issue, list and revoke human tokens. They need a
  human token (`require_human_token`): a `legacy` caller is refused too. None has an MCP
  tool.
- Revoking the last unrevoked human token returns 409 "cannot revoke the last human
  token": the install would fall back to bootstrap with its secret already used.
- **Recovery.** The operator sets a new `FUBALA_OWNER_BOOTSTRAP` and restarts the backend.
  At boot, a secret whose hash is not in `owner_bootstrap_used` revokes every human token,
  so the install is in bootstrap again and `POST /auth/bootstrap` works once with the new
  secret. A restart with the used secret changes nothing.

## Three tiers

A story records `tier` (1, 2 or 3) and `tier_reason` on create (`create_story` in
`backend/app/routers/stories.py`, `POST /stories`, tool `create_story`). The owner does not
want to stop initiative, and does not want to babysit either (the quotes above), so only
tier 3 waits for him.

- **Tier 1**: the work goes ahead. It is the default when no tier is stated. A human who
  states no tier gets the reason "created by a human".
- **Tier 2**: the project coordinator decides. `Project.coordinator` is free text that
  names who coordinates the project. A tier-2 story filed by the coordinator (`filed_by`)
  records `tier_decided_by`; one filed by someone else lands in status `unrefined` until
  the coordinator accepts or declines it (`POST /stories/{id}/accept`,
  `POST /stories/{id}/decline`). With an empty `Project.coordinator`, tier 2 becomes
  tier 3.
- **Tier 3**: the story lands in status `proposed` and waits for the owner. A story created
  with a `proposal` is always tier 3.

Epics:

- A new story in an open epic keeps its tier: "soms hebben epics nieuwe stories nodig ..
  en dat mag".
- A new story in a closed epic (status `done` or `archived`) is never refused, but its tier
  is raised to at least 2, with the epic named in `tier_reason`. The design said tier 3;
  the code raises to 2, which is tier 3 only when the project has no coordinator.

A `proposed` story is parked: the scheduler and the claim guard skip it, and
`POST /stories/{id}/queue`, `/retry`, `/re-spec` and `/approve` return 409 "story is a
proposal: only the owner can release it".

## Project and epic scope

- **Project scope.** `PUT /projects/{id}/scope` (tool `update_project_scope`) saves a new
  version with `in_scope`, `out_of_scope`, `boundaries` and `author`. It is human-only.
  `base_version` must equal the current version (0 when there is none), else 409.
  `GET /projects/{id}/scope` returns the current version or `?version=N`;
  `GET /projects/{id}/scope/versions` lists the versions (both through tool
  `get_project_scope`).
- **Epic scope.** An epic has `goal`, `in_scope`, `out_of_scope` and `done_criterion`
  (`backend/app/routers/epics.py`). For an agent, `POST /epics`, any change of these four
  fields through `PATCH /epics/{id}`, and reopening a `done` or `archived` epic are
  refused. An agent may still edit the title and description and close an epic.
- **`require_epic`.** Ignored: every story gets an epic. The projects routes return a
  `deprecations` entry when a payload sets it; there is no 422 and no human-only guard.
- **Scope in the prompts.** `scope_prompt_block` and `epic_scope_prompt_block`
  (`backend/app/brief.py`) add the project scope and the epic scope to the spec writer's
  prompt, the coder's code request and the code review (`backend/app/runner.py`). A block
  is omitted when its scope is blank. The project block says that a broad mission never
  widens the scope.

## Proposals and veto

- **Filing.** An agent that needs more scope files a proposal: `POST /stories` (tool
  `create_story`) with `proposal: {grows, why, unlocks}`. The story is tier 3 and
  `proposed`. Every scope refusal names this route in its hint.
- **Release.** `POST /stories/{id}/proposal/release` (tool `release_proposal`) moves a
  proposal to `backlog`; the optional reason is stored in the status event.
- **Decline.** `POST /stories/{id}/proposal/decline` (tool `decline_proposal`) moves it to
  `superseded`; the reason is required and stored as a story note.
- **Veto.** `POST /stories/{id}/veto` (tool `veto_story`) is the owner's veto on a tier-2
  story that is not done. An in-flight run is cancelled first; the story becomes tier 3
  and `proposed`, with `tier_reason` "vetoed: <reason>" and the reason as a note.

All three are human-only, and their events carry `actor_role`.

## Scope review

- **On create.** There is no model pass on create. `create_story` applies the tier rules
  above: the stated `tier`, the closed-epic raise, the `Project.coordinator` rule and the
  `proposal` rule.
- **After spec.** The spec writer's prompt carries the tier claim with both scopes and asks
  for one line, `FUBALA_TIER: <1|2|3> reason: <one line>` (`_tier_claim_block` in
  `backend/app/runner.py`). `_apply_tier_assessment` only ever raises a tier: a higher
  assessment sets `tier` and `tier_reason`, records a `tier` event, and moves the story to
  `proposed` when the new tier is 3 (an assessed 2 without a coordinator is 3). A lower
  assessment, or a missing line, is only a note. The design allowed lowering; the code
  does not.
- **On the diff.** When the project has a scope, the code review must end with
  `SCOPE_VERDICT: <in_scope|out_of_scope|scope_growth> - <reason>`. The verdict is stored
  on the story as `scope_verdict`, `scope_verdict_reason` and `scope_verdict_at`. Without a
  project scope the verdict is `in_scope` ("no scope set"); a missing line stores no
  verdict and records a note. The auto code gate passes only on `in_scope` (check
  `scope_in_scope`). With `out_of_scope` or `scope_growth`, `POST /stories/{id}/approve`
  at the code gate is human-only.

## Digest

`GET /projects/{id}/digest?since=<ISO 8601>` (tool `get_project_digest`; default: the last
24 hours) lets the owner follow the work without approving each story. It returns:

- `stories`: the stories created since `since`, each with `tier`, `tier_reason`, creator
  and `tier_decided_by`;
- `tier_moves`: tier raises after spec and vetoes, with their reasons;
- `epic_scope_writes`: epic scope and status writes made by agents;
- `scope_verdicts`: a count per diff verdict;
- `proposals`: every `proposed` story, whatever its age, with its `proposal` fields;
- `gate_decisions`: the gate decisions of the last 7 days, whatever `since` says: counts per
  role (including `not_recorded`), verify overrides, skipped reviews and one row per
  decision with its story.

## Review cadence

- **`review_every`.** A project setting (default 15; 0 is off): the number of first-parent
  commits landed on the primary repo's default branch between reviews.
- **Counter.** `GET /projects/{id}/review-status` (tool `get_project_review_status`)
  returns `commits_since`, `baseline_sha`, `next_trigger_in` and the open cycle.
  `GET /projects/{id}/review-cycles` (tool `list_project_review_cycles`) lists the cycles.
- **Auto-filed review story.** When the count reaches `review_every`, `check_project`
  (`backend/app/review_trigger.py`) opens one `ReviewCycle` and files one prep story
  "Review a..b": urgent, queued, tier 1. A project has at most one open cycle.
- **Soft freeze.** While a cycle is open and not postponed, the project's queued,
  normal-priority code stories are not picked up (`backend/app/review_freeze.py`). The
  review story and stories that depend on it, directly or transitively, are exempt.
- **Postpone once.** `POST /projects/{id}/review-cycles/{cycle_id}/postpone` (tool
  `postpone_review_cycle`) is human-only, needs a reason and works once per cycle. The
  review story moves to `backlog` and the freeze lifts.
- **Requeue.** At 2 x `review_every` commits since the baseline, the sweep puts the review
  story back as queued and urgent, and the freeze is back.
- **Completion.** The cycle is done when the review story is `done` and every story in its
  dependent tree is `done` or `superseded`.

## Deeper review

- **`change_type`.** A story is `normal` (default), `move_only` or `refactor`. For a story
  that is not `normal`, the code review runs the mechanical move check on the full diff. A
  `move_only` story is rejected when the check finds a non-move line or did not see the
  complete diff; for `refactor` the result is only reported.
- **`review_methods`.** A per-project setting, written through `PATCH /projects/{id}`
  (`backend/app/review_methods.py`). The defaults are
  `move_check: {enabled: true, min_block_lines: 3}`, `static: {enabled: false}` and
  `complexity: {enabled: false, max_cc_growth: 5, min_confidence: 60}`. An agent may
  tighten a method but not loosen one: turning an enabled method off, lowering
  `min_block_lines`, and raising `max_cc_growth` or `min_confidence` are human-only.

## Human-only actions

One row per `require_human` / `require_human_token` call in `backend/app`. The test
`backend/tests/test_guard_rails_doc.py` fails when an action string in the code is missing
from this page.

| Action | Route | MCP tool | Allowed roles | Agent alternative |
|---|---|---|---|---|
| `approve story` | `POST /stories/{id}/approve`, at the code gate when `scope_verdict` is `out_of_scope` or `scope_growth` | `approve_story` | human, legacy | ask the owner or file a proposal |
| `release proposal` | `POST /stories/{id}/proposal/release` | `release_proposal` | human, legacy | ask the owner |
| `decline proposal` | `POST /stories/{id}/proposal/decline` | `decline_proposal` | human, legacy | ask the owner |
| `veto story` | `POST /stories/{id}/veto` | `veto_story` | human, legacy | ask the owner |
| `create epic` | `POST /epics` | `create_epic` | human, legacy | file a proposal: `create_story` with `proposal {grows, why, unlocks}` |
| `change epic scope` | `PATCH /epics/{id}` with `goal`, `in_scope`, `out_of_scope` or `done_criterion` | `update_epic` | human, legacy | file a proposal: `create_story` with `proposal {grows, why, unlocks}` |
| `reopen epic` | `PATCH /epics/{id}` with `status: open` on a `done` or `archived` epic | `update_epic` | human, legacy | file a proposal: `create_story` with `proposal {grows, why, unlocks}` |
| `activate epic` | `POST /epics/{id}/activate` | `activate_epic` | human, legacy, or an agent whose `by` matches the coordinator of every linked project | pass by as the project's coordinator; otherwise ask the owner |
| `sync epic main` | `POST /epics/{id}/sync-main` | `sync_epic_main` | human, legacy | ask the owner |
| `promote epic` | `POST /epics/{id}/promote` | `promote_epic` | human, legacy | file a proposal: `create_story` with `proposal {grows, why, unlocks}` |
| `plan epic` | `POST /epics/{id}/plan` | `plan_epic` | human, legacy, or an agent whose `by` matches the coordinator of every linked project | pass by as the project's coordinator; otherwise ask the owner |
| `rank epic` | `PUT /projects/{id}/epics/{epic_id}/rank` | `rank_epic` | human, legacy, or an agent whose `by` matches the coordinator of every linked project | pass by as the project's coordinator; otherwise ask the owner |
| `abandon epic` | `POST /epics/{id}/abandon` | `abandon_epic` | human, legacy | file a proposal: `create_story` with `proposal {grows, why, unlocks}` |
| `loosen review_methods` | `PATCH /projects/{id}` with a loosening `review_methods` | `update_project` | human, legacy | ask the owner |
| `set active_limit/maintenance_rank` | `POST /projects` or `PATCH /projects/{id}` with `active_limit` or `maintenance_rank` | `create_project`, `update_project` | human, legacy | ask the owner |
| `postpone review cycle` | `POST /projects/{id}/review-cycles/{cycle_id}/postpone` | `postpone_review_cycle` | human, legacy | ask the owner |
| `abandon review cycle` | `POST /projects/{id}/review-cycles/{cycle_id}/abandon` | `abandon_review_cycle` | human, legacy | ask the owner |
| `create schedule` | `POST /schedules` | `create_schedule` | human, legacy | ask a human to manage the schedule in Settings |
| `update schedule` | `PATCH /schedules/{id}` (pause is `enabled: false`) | `update_schedule` | human, legacy | ask a human to manage the schedule in Settings |
| `delete schedule` | `DELETE /schedules/{id}` | `delete_schedule` | human, legacy | ask a human to manage the schedule in Settings |
| `write project scope` | `PUT /projects/{id}/scope` | `update_project_scope` | human, legacy | propose the change as a tier-3 story |
| `manage human tokens` | `POST /auth/human-tokens`, `GET /auth/human-tokens`, `DELETE /auth/human-tokens/{token_id}` | none | human | sign in with a human token |
| `rotate API token` | `POST /auth/token` | none | human, legacy | ask a human to rotate the API token in Settings |
| `clear API token` | `DELETE /auth/token` | none | human, legacy | ask a human to clear the API token in Settings |
| `rotate builds token` | `POST /auth/builds-token` | none | human, legacy | ask a human to rotate the builds token in Settings |

### Agent refusals without the helper

These refusals are written inline, so the test does not see them. This table is maintained
by hand.

| Refusal | Route | MCP tool | Allowed roles | Agent alternative |
|---|---|---|---|---|
| Writing `coordinator` | `PATCH /projects/{id}` (`update_project` in `backend/app/routers/projects.py`) | `update_project` | human, legacy | propose the change as a tier-3 story |
| Turning `review_every` off or raising it | `PATCH /projects/{id}` (`update_project`) | `update_project` | human, legacy | lower it to 1 or more; ask a human to turn it off or raise it |
| Removing or skipping the review story of an open cycle, or a story that depends on it (`backend/app/review_guard.py`) | `DELETE /stories/{id}`, `POST /stories/{id}/unqueue`, `/discard`, `/decline`, `/supersede`, `/cancel` | `delete_story`, `unqueue_story`, `discard_story`, `decline_story`, `supersede_story`, `cancel_story` | human, legacy | a human can postpone the cycle once with a reason |

## Superseded

The children of `829f076e` replaced six original stories: f6525dfe, 3068656c, 33f39a13,
aa4bdefb, 880a0718 and aae3e390.
