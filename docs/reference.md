# Fubala reference

API, lifecycle and feature detail, moved from the front page [README](../README.md) without changes.

## Architecture

```
┌──────────────┐   HTTP + SSE    ┌─────────────────────────────┐
│  web UI      │ ──────────────► │  FastAPI server             │
│  (React 19)  │                 │  ├─ story engine            │
└──────────────┘                 │  ├─ Claude Code headless ───┼──► claude CLI
                                 │  │   (claude-max, zai-plan) │
┌──────────────┐   MCP           │  └─ SQLite or Postgres      │
│ AI agents    │ ──────────────► │     (SQLModel)              │
└──────────────┘                 └─────────────────────────────┘
```

One always-on server owns all state. Every consumer — including the bundled web
UI — is a client of the same HTTP API. Every model call runs through the Claude
Code CLI in headless mode. A server keeps its state in Postgres, set with
`FUBALA_DATABASE_URL` (it wins). SQLite at `FUBALA_DATABASE_PATH` is only for
tests and a local try, without the memory (see
[Database](INSTALL.md#database)).

**Canonical model ids** are `provider/model` (split on the *first* slash), for
example `zai-plan/glm-4.7` or `claude-max/claude-sonnet-5-6`.

## API

Base path `/api/v1`, JSON everywhere except the event stream (SSE).
Interactive docs: http://localhost:8000/docs

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | liveness + version |
| GET | `/models` | provider/model catalog with readiness |
| POST | `/stories` | create story (title, description, acceptance, model) |
| GET | `/stories` | list stories (`?status_filter=`, `?merged=`) |
| GET | `/stories/{id}` | story detail incl. spec + event history |
| GET | `/stories/{id}/diff` | **uncapped** worktree diff, plain text (`?download=1` for attachment) |
| PATCH | `/stories/{id}` | edit story (backlog/queued/failed only) |
| DELETE | `/stories/{id}` | delete story |
| POST | `/stories/{id}/queue` | backlog/failed → queued (scheduler picks it up) |
| POST | `/stories/{id}/unqueue` | queued → backlog; a spec-gate story (human_review, no `base_ref`) → backlog too, but `reason` is required (400 without one) and is stored as a note; a code-gate story (human_review with `base_ref`) and every other status → 409. Afterwards `queue` writes a new spec, `retry stage=human_review` restores the gate |
| POST | `/stories/{id}/approve` | **human gate**: human_review → done. A code story is done only with a proven merge, see [When a code story is done](#when-a-code-story-is-done) |
| POST | `/stories/{id}/reject` | human_review → queued, reason fed into next spec run |
| POST | `/stories/{id}/supersede` | operator close of a **failed or human_review** story as `superseded` (work made irrelevant); gate stories get worktree/branch torn down and an open PR commented + closed best-effort; running stories (in_progress, ai_review, executing, landing) are refused with 409 — cancel first |
| POST | `/stories/{id}/confirm-landed` | close a **land-failed** story whose work is on the target branch. Body: `merge_sha`, `by`, `note`. 409 unless the story is `human_review` with an error starting `land failed:`; 403 when the project has a coordinator and `by` is not that coordinator (case-insensitive; a project without a coordinator accepts any `by`); 409 when the project has no root or the story has no approved-files note; 409 when `merge_sha` is not an ancestor of `origin/<target>` or its diff shares no file with the approved files; 409 naming both shas when the approved commit (`approved_sha`) is not on the target and `merge_sha` is not a squash of it. On success the story goes to `done`, `error` and `land_state` are cleared and a `confirm_landed` note is recorded |
| POST | `/stories/{id}/close-no-code` | close a code story in `human_review` as "no code" (MCP `close_no_code`). Body: `by`, `reason`. Humans and the project's coordinator only. 422 on an empty reason. 409 when the worktree has uncommitted changes, a lost-work patch exists, the remote cannot be read, a ref cannot be read (named in the answer), `base_ref` is set but the branch is missing, merging the branch into `origin/<target>` would change its tree, or the story changed during the check. Result: `done`, `merged=false`, the reason stored |
| GET | `/stories?view=light` | the light list the board loads (MCP `list_stories light=true`): identity, run and state fields only, no long texts, null fields left out, `error` cut to 300 characters. Takes the same filters; without `view` the list is unchanged, an unknown `view` gives 422 |
| GET | `/stories/events` | SSE: live `story`, `story_log` and `story_progress` events for the board. `story` events carry no `description`, `acceptance`, `spec`, `spec_history`, `verify_result`, `ai_review` or `coder_note`, and `error` is cut to 300 characters |
| GET | `/status/capacity` | always 200. `quota`: `name` plus `used`/`hard` for `limits.memory`, `requests.memory` and `pods`; `pods_by_status`: live worker pods per story status (`unknown` when the story is not found). A failed kube read shows as the string `"unreadable: <status>"`. `idle_waits` (p50/p95 per wait kind plus `idle_pod_hours`, and a nested `cold_start`) comes from the notes of the last 7 days and is left out when there are no measurements |
| GET | `/providers` | provider rows with models, cost tiers, key status |
| GET | `/providers/presets` | the add-provider type dropdown |
| POST | `/providers` | create from a preset with overrides (slug, URL, key) |
| PATCH | `/providers/{id}` | edit name / base URL / env var / enabled |
| DELETE | `/providers/{id}` | delete provider (protected ones 409) |
| POST | `/providers/{id}/key` | store/clear the API key locally |
| POST/PATCH/DELETE | `/providers/{id}/models[/{row}]` | manage models + cost tiers |
| POST | `/memory/facts` | record a fact (MCP `remember_fact`): `by`, `kind`, `scope`, `text`, `source.type`; 201 created, 200 renewed, 409 similar facts |
| GET | `/memory/facts/{id}` | the fact plus its history, oldest first (MCP `get_fact`) |
| POST | `/memory/facts/{id}/state` | `action`, `by`, `reason`; `quote` and `date` for an owner_rule (MCP `set_fact_state`) |
| POST | `/memory/contradictions/{id}` | answer a contradiction: `action` (replace, retire, keep_both, ask_owner), `loser`, `by`, `reason`; `quote` and `date` for the owner's words (MCP `settle_contradiction`) |
| POST | `/memory/search` | 1 to 6 phrasings plus filters; facts, stories, specs, notes and briefs in one relevance order (MCP `search_memory`) |
| GET | `/memory/pack` | start pack within a token budget: `project`, `epic`, `story`, `role`, `budget`; returns `pack`, `tokens`, `budget` (MCP `get_start_pack`) |
| GET | `/memory/export` | the memory as a Markdown file: `project` (required), `epic`, `offset` (MCP `export_memory`) |
| GET | `/memory/changes` | what changed since a time: `since` (required), `project`, `epic`, `offset` (MCP `memory_changes`) |
| GET | `/memory/batch` | the daily batch: model, state, tokens per week, extra tokens granted this week (`extra`), cap, candidates waiting, last 20 runs (MCP `memory_batch`) |
| POST | `/memory/migrate-brief` | the current brief as candidates: `project`, `by`, `mode` (preview or apply), `extra_tokens`; human or project coordinator (MCP `migrate_brief`) |
| GET | `/memory/owner-rules` | the migrated owner rules that wait for the owner: `project`; returns `markdown`, `list_id`, `counts` (MCP `list_owner_rules`) |
| POST | `/memory/owner-rules/accept` | accept that list: `project`, `by`, `list_id`, `quote`, `date`, `exceptions`, `also_accept`; human or project coordinator (MCP `accept_owner_rules`) |

### Memory

Facts that any session can record and find, plus a search over stories, specs,
notes and briefs. It needs Postgres: on SQLite every
memory route answers 501 `Memory needs Postgres; this Fubala runs on SQLite.`

- **Fields.** `kind`: owner_rule, decision, fact, lesson, open_point. `scope`:
  general, project (`project`) or epic (`epic`). `text` (English, at most 400
  characters), `words` (Dutch and English search words), `why`, `source`
  (`type`, `id`, `quote`, `date`, `value`), `trust` (owner, coordinator, pipeline,
  outside), `valid_from`, `carried_by`, `tags`. A secret-shaped value in any
  field is refused with 422 naming the pattern only.
- **Who may write.** A *privileged* writer is a human token, or a `by` naming
  a coordinator: of the project, of any project linked to the epic, or (general
  scope) of any enabled project. Their facts are `current`; everyone else's are
  `candidate`, with trust `pipeline` or `outside`. An `owner_rule` needs a
  privileged writer, the owner's quote and date, and never trust `outside`.
- **States.** `accept`: candidate to current. `confirm`: current or doubtful to
  current, renews `confirmed_at`. `doubt`: current to doubtful. `retire`:
  candidate, current or doubtful to retired. `restore`: a retired or replaced
  fact back to the state before that change (`replaced_by` is cleared, and an
  undone merge takes its source off the fact it went into); a live fact
  shortened by the batch back to `candidate` with its old text, why, words and
  kind, together with the fact it had replaced. Other transitions are 409. All need a privileged writer, except
  that any agent may retire a candidate. Retiring or restoring an owner_rule
  also needs `quote` and `date`. Every write is logged; the log is append-only.
- **Relations.** Text with the same words as a live fact of the same kind in
  the scope renews it. Similar text (word overlap of 0.5 or more) or equal text
  of another kind answers 409; repeat with `relation` `same` (renew the most
  similar), `addition` (store a new fact) or `replaces:<id>` (the old fact
  becomes `replaced by <new id>`). Agents may replace only candidates; an
  owner_rule is replaced only by an owner_rule. `contradicts:<id>` stores the
  fact without a 409 and opens a contradiction with that live fact of the same
  scope, or with one side general (else 422; a fact cannot contradict itself).
  Equal text renews the existing fact and opens the pair on it.
- **Sources in Fubala.** `source.type` `story` or `epic` with the id (at least
  8 hex characters; an ambiguous prefix is not judged), or `setting` with the
  setting key as `id` and its `value` (MCP `source_value`). The key must be an
  application setting, so a credential can never be a source; anything else is
  422. Story ids in `carried_by` are checked too.
- **Causes.** A sweep runs after boot, then hourly, and right after a story is
  superseded, discarded or deleted or an epic is archived or deleted. A current
  fact becomes `doubtful`, with a sentence in `doubt_reason`, when: a story was
  superseded; its work was discarded (and it is not done since); its landed
  commit was reverted on the local `origin/<default branch>` with git's
  `This reverts commit <sha>` and that revert is not itself reverted (checked
  at boot and hourly only, without a fetch); the source story no longer exists;
  the source epic was abandoned or deleted; or a setting differs from the
  recorded value (`"5"` equals `5`, `"true"` equals `true`). A landing (a
  fact captured when a story landed) also becomes `doubtful` when its story
  still exists but is no longer `done` or its landing is disproved (`merged`
  false; unknown says nothing), unless another cause already applies to that
  story; a story leaving `done` or becoming disproved starts a sweep too. An
  owner_rule stays `current`: it gets `source_note` instead. A revert of single commits
  inside a merge is not detected.
- **Settling.** `my_work` lists doubtful facts and noted owner rules to the
  coordinator, one `doubtful_facts` item per project (general facts in one item
  without a project). Confirm, replace or retire them. `confirm` also clears
  `source_note`, and the same cause never marks the fact again; a new one does.
- **Age.** A fact without a source in Fubala is not judged. When it was last
  confirmed more than 180 days ago, search, `get_fact` and the start pack say
  `not confirmed since <date>`; its state does not change.
- **Start pack.** Current and doubtful facts of the general scope plus the
  project and epic (a `story` supplies both), as Markdown. `budget` defaults to
  8,000 tokens for `role` coordinator and 1,500 for spec_writer, coder and
  reviewer (at most 100,000). Shares: owner rules 40%, open ends 25%,
  decisions 15%, lessons 10%, facts 10%; unused space moves down. Within a
  section current comes before doubtful, then facts tagged `pinned`, then
  matches with the story's words, then the last confirmed. Owner rules and open
  ends without room show in a short form with their id; `Left out` counts what
  is not shown in full; when it gives a `search_memory` call per scope, one more
  line there says to search with up to 6 phrasings. A budget below the mandatory text is a 422
  `budget too small: minimum <n> tokens`.
  An unknown or ambiguous `project` is a 422 that lists projects; an unknown
  `epic` or `story` is a notice in the pack.
  For `role` coordinator a project's pack also takes the facts of the other
  epics linked to the project (an epic linked to two projects shows in both).
  Each such line carries `[epic <first 8 of the id> <title>]`. Active epics go
  first, then the rest, each by their newest fact. In every section a named
  epic's facts precede general and project facts, and other epics only fill
  what those left of the shares. Their lines are shown in full or left out,
  also owner rules and open points: unlike elsewhere these can be dropped.
  `Left out` then has one line per epic with a `search_memory` call, in at
  most 10% of the budget; the other epics are counted in one line that points
  to `export_memory`. Only that line adds to the minimum budget.
  Landings come last: the pack is built from the other facts first, then
  landings fill what those leave of the `Facts` share (not space moved down to
  it), current before doubtful, then the newest, within the budget. `Left out`
  counts the rest in one line when it fits. They never raise the minimum
  budget. The memory block of a story stage holds a landing only when the spec
  cites its id.
- **Open ends.** Only the coordinator role gets this section; other packs have
  no open points at all. Four groups, oldest first within each, with the age in
  whole days:
  1. Landed but not live, from the project coordinator's `my_work` (`not_live`):
     one line per story, and `Live state unknown` with the repo, reason and
     count where the live state is unknown or no landed commit is recorded.
  2. Coordinator tasks and deliberate fails of the project, from `my_work`.
  3. Current decisions not carried out: a story in `carried_by` (ids or unique
     prefixes of at least 8 characters, split on commas and spaces) is not
     `done` or is unknown, or `carried_by` is empty and the fact is tagged
     `needs-action`. The decision also stays under `Decisions`.
  4. Open points.

  After these, a coordinator gets per other epic of the project its decisions
  not carried out, then its open points, only where they fit in full; none
  once an entry above uses the short form. With a named epic, its open points
  come first in group 4.

  Once one entry does not fit, all later open ends use the short form; `Left
  out` points to `my_work` for groups 1 to 3. A project without a coordinator
  shows a notice and groups 3 and 4; a pack without a project shows groups 3
  and 4.
- **Download and changes.** `export` is a `text/markdown` attachment: line 1
  with the copy time, the scope, the coordinator start pack, then all current
  and doubtful facts of general, project, the project's epics and the named
  epic by kind; a fact of the project's other epics shows its epic. `changes`
  takes `since` (ISO 8601, no timezone means UTC; an invalid value is a 422)
  and covers general plus the given project, its epics and the given epic, or
  every scope with neither.
  It lists each fact once, newest first, by its latest state change to or from
  current or doubtful: new, replaced (`id` and `new_id`), doubtful, retired,
  restored or confirmed (doubtful back to current); renewals and candidates are
  left out. No entries answers `nothing changed`. Times are UTC ISO 8601 with
  microseconds and `Z`; use the returned `time` as the next `since`. Caps: a
  fact line 4,000 characters and the facts part of one download 200,000; 100
  changes per answer, `by` and `reason` 500 characters each. A cut text ends
  with `(cut: get_fact <id>)`. A cut list says how many are left and takes the
  next `offset`; keep the time of the first part (`time` is null and the pack
  is left out when `offset` is above 0). A fact that leaves the list between
  two parts can shift the next part by one; a new download fixes that. An
  unknown project or epic is a 422.
- **Search.** Send 4 to 6 phrasings of 3 to 8 words: the question in everyday
  Dutch and in English, technical English terms and likely English story titles,
  with synonyms in separate phrasings. Checked facts, candidates,
  landings and texts share one order, highest score first. A row's score is the
  sum, over the distinct words of one phrasing that it matches in one language
  configuration, of `rarity * (length_norm + title)`; it keeps its highest over
  all phrasings and both configurations. `rarity` is
  `ln(1 + (N - n + 0.5) / (n + 0.5))`, with `N` all indexed texts and `n` those
  that match the word, whatever the filters (also for facts). `length_norm` is
  `1 / (1 + ln(1 + L / 200))` with `L` the number of distinct terms stored for
  the row. `title` is 1 when the word is in the title, else 0; a fact of at most
  40 words has its text as its title (`words`, `why`, tags and the quote do not
  count), a longer one has none. A title match therefore ranks above a body
  match only at equal coverage. Notes are found by their body only. A current
  fact that is not a landing has its score multiplied by 1.1. At equal scores
  current facts come first, then doubtful ones, then candidates, current and
  doubtful landings and texts. Replaced and retired facts are last, only in
  places left over. `limit` defaults to 10 (at most 50); when
  texts match, checked facts take at most half (rounded up) unless the texts
  leave places unused: the first ones in the order stay, the others are dropped.
  No places are reserved for landings. A candidate of kind `fact` or `decision`
  captured from a story is left out when that story, its spec or its note is in
  the answer, and the next hit takes its place; a `lesson` or `owner_rule`
  candidate always stays. A story appears once: only the highest hit among its
  landings and its story, spec and note texts is kept (of several landings the
  best state, then the newest); briefs and other facts are never combined. A
  text kept in this way for a story whose landing matches carries `fact_id`,
  `fact_state` and, if set, `doubt_reason` (MCP shows `(fact m-... [state])`).
  A landing kept in place of its story's matching text counts as a text when
  checked facts leave places for texts. `sources`
  (`facts` or `texts`) limits the search to one. `project`, `epic` and `since`
  (last update) apply to both; `scope` and `kinds` exist only on facts, so they
  leave texts out (422 with `sources=texts`). No hits answers `not known`. A
  query over 2 s answers 503. A candidate hit carries `label: "not yet
  checked"`. A `project` filter does not return epic-scoped facts; search
  without it or with `epic`.
- **Captured candidates.** Every 30 s the scheduler reads new story and epic
  events, without a model, and stores facts with trust `pipeline` and the
  event as source. A landed story (fact) is `current` at once; everything else
  is a candidate: gate rejections (lesson), stories parked by repeated or
  rejecting AI reviews (lesson), superseded, declined, vetoed and discarded
  stories with a reason (decision), deliberate fails (lesson), `as_feedback`
  notes (decision) and new or changed `asked_words`
  (`owner_rule` for an owner ask without `done_when`, else `open_point`). The
  scope is the epic, else the project, else general. Candidates never enter a
  start pack. Text is cut at 400 characters; an event with a secret-shaped string is
  skipped. It starts at the events present on its first run. The API-only
  setting `memory_capture_backfill_days` (0 to 365, default 0) reads that many
  days back once, when it is set above the highest value applied so far.
  After boot the scheduler makes landing candidates that nobody changed (only
  `create` or `renew` in the log) `current`, 100 per tick, with an `accept` log
  row by `memory-capture`.
- **Daily batch.** One tool-less Claude Code session turns raw candidates into
  short facts. Settings (API only): `memory_model` (empty, the default, is off;
  flat-rate CLI providers only, else 400), `memory_weekly_token_cap` (default
  400,000; 0 to 10,000,000) and `memory_batch_runs_per_day` (default 1; 1 to
  24). Null resets each.
  - **When.** Checked every 60 s. Runs are spaced evenly over the UTC day from
    02:00; each slot gets at most one completed run. A failed or interrupted
    run is retried an hour later, and after 3 of those no run starts that day.
    It takes a model slot only when one is free and no story waits, and does
    not start during a provider hold or without a key. A drain or restart
    cancels it (`interrupted`).
  - **Cap.** Weeks start Monday 00:00 UTC. A run starts only when the tokens
    used plus the estimate of its prompt are below the cap, and is killed when
    it passes what is left. A run without reported usage counts its estimate
    (`estimated`). When the cap is reached, the batch does not check again for
    one hour; a new week, another cap setting or a new grant ends that pause at
    once (a restart does too). The check takes no model slot. `GET
    /memory/batch` builds no prompt: it shows "cap reached" only when the tokens
    used (input and output of this week's runs, an estimate until a run reports
    its usage) reach the cap plus what was granted.
  - **Input.** At most 40 candidates, lessons first and newest first, then the
    oldest, each with up to 5 similar facts. Not taken: owner rules, facts
    already processed or restored, candidates 3 runs refused, and landings,
    which are never offered as similar facts either. `waiting` does not count
    landings, and `my_work` does not list untouched landing candidates.
  - **Checks.** An answer that is not a JSON array, or names an unknown or
    repeated candidate, changes nothing and refuses every candidate of the run.
    An item with a bad field, a wider scope, an unoffered `fact_id` or a
    secret pattern leaves its candidate untouched.
  - **Effects.** `addition` rewrites the candidate (log `shorten`). It becomes
    current only when its old and new kind are decision, fact or open_point and
    it was captured from a Fubala event or migrated from a brief; lessons wait for `accept`. `same`
    renews the similar fact, adds the source to its `sources` and marks the
    candidate replaced (on an owner rule it only logs `propose`).
    `replacement` is an `addition` that also replaces the similar fact when the
    candidate becomes current and that fact has trust `pipeline`, the same
    scope and one of those three kinds. `contradiction` opens a contradiction
    (below). A candidate in an unsettled one is not taken, and such a fact is
    not replaced. `nothing worth keeping` retires the candidate.
  - **Seen as.** Shortened facts show "shortened by a model", and `get_fact`
    gives the `original` text. `my_work` shows a coordinator one
    `memory_candidates` item per project (general ones without a project) with
    up to 20 of the candidates the batch will not take, or all candidates while
    it is off.
- **Contradictions.** Reported by the batch or by `relation contradicts:<id>`.
  A pair of facts is recorded once, so an answered one does not return. Nothing
  is replaced automatically. An *owner rule* here is current or doubtful. With
  one in the pair it stays untouched, a current opponent becomes `doubtful`
  (a candidate stays one), and `accept` and `confirm` of that opponent are 409.
  Two owner rules of one scope with different quote dates are `open` (for the
  coordinator); any other two are `owner` (a question to the owner).
  `my_work` shows `memory_contradiction` to the coordinator and
  `memory_question` to the owner and the coordinator, with both facts; these
  facts are left out of `memory_candidates`, and facts doubtful only for this
  out of `doubtful_facts`. The start pack and the prompt block name the other
  id (`Contradicts m-...`).
- **Settling a contradiction.** Needs a privileged writer for both scopes.
  `replace` (`loser` points to the other fact; a candidate winner becomes
  current), `retire` (`loser`), `keep_both`, or `ask_owner` (two owner rules).
  An owner rule loses only with the owner's `quote` and `date`, and is replaced
  only by an owner_rule. Of two owner rules in state `open` only the older may
  lose (else 409); in state `owner` every answer needs `quote` and `date`.
  Replacing or retiring one of the facts with any other tool also settles the
  pair. A settled pair answers 409. A fact with no other doubt returns to
  current, logged as `confirm`.
- **Repeats.** Every 10 minutes the rejections of the last 60 days (gate
  rejections, review parks and deliberate fails) are compared: word overlap of
  0.5 or more between their original or current texts, or merged into the same
  fact. Three different stories make one proposed lesson (a candidate with
  trust `pipeline`, every rejection in `sources`, the story ids in
  `proposed_for`), in the narrowest scope that covers them; the single
  candidates are merged into it (`restore` undoes that). Later rejections join
  it. After `accept`, a new one adds an entry to `repeats`. A retired proposal
  does not return for its stories. `my_work` lists proposals first.
- **Brief migration.** Order per project, the smallest brief first: preview,
  apply, the owner's check of the list, accept. Brief versions are only read.
  - **Split.** Per bullet, number, `rule:`/`non-goal:`/`status:`/`next:` line or
    paragraph: Owner rules and Non-goals (tag `non-goal`) become owner_rule,
    Live state fact, Open threads open_point. Headings and other sections stay
    hand-written; tables, fenced blocks, rulers and items without a word are not
    placed. Lines with a secret-shaped string are skipped and reported by
    section and line number only.
  - **Candidates.** `valid_from` is the first date in the item, else the date of
    the first brief version that holds it. Quoted owner words become
    `source.quote`. Text is cut at 400 characters (`full_text` keeps the whole
    item, and the batch reads up to 2,000 of it). A repeat adds only new lines.
  - **Extra budget.** `extra_tokens` raises the weekly cap in the UTC week it is
    given, once per brief version; a cap of 0 still stops the batch.
  - **Check.** An owner rule without a quote that starts with a date, INCIDENT
    or CORRECTION is listed as an incident report. Accept takes all rules but
    `exceptions`, plus the incidents in `also_accept`, with trust `owner`; a
    rule without a quote gets the check's quote and date. A list that changed
    gives 409. Quotes, incidents and "seems to replace" are guesses. An excepted
    rule stays a candidate until it is retired with `/memory/facts/{id}/state`.
- **Text hits.** `type` (story, spec, note, brief), `id` (story id, note id, or
  project id for a brief), `story_id`, `title`, `date`, `project`, `snippet`
  (secrets redacted) and the story's live `status` (null for briefs). A story
  is indexed by title, description and coder note; its spec and notes are
  indexed separately, and a search shows only the best of them; of a brief only
  the current version is searched.
- **Text index.** `memory_texts` is filled by the scheduler, 100 rows per tick;
  once caught up it checks every 30 s, so new text is searchable after about
  30 s. It is derived data: emptying the table refills it.
- **Quality check.** `backend/tools/memory_quality.py` measures how many
  questions a live Fubala answers from the start pack or the first five search
  results. It only reads. Run it from `backend/`, with the token in
  `FUBALA_API_TOKEN` (sent as Bearer when set, never printed):
  `uv run python tools/memory_quality.py QUESTIONS.json --url https://fubala.example.com [--min N] [--phrasings FILE]`.
  The real questions file stays outside the repo.
  - **File.** A non-empty JSON list of objects: `nl` and `en` (the question, at
    most 200 characters each), `project`, `stories` (right story ids or
    prefixes of at least 8 characters) and `facts` (right fact ids); the two
    lists may not both be empty. Example:
    `[{"nl": "Hoe exporteren we facturen?", "en": "How do we export invoices?", "project": "webshop", "stories": ["5f3a9c1e"], "facts": []}]`
  - **Match.** A right fact, or a fact or text whose source is a right story,
    in a full line of the coordinator pack or in the first five results of one
    search with both phrasings.
  - **Output.** `<n> of <total> found`; per question pack or not, search rank
    and time (both calls); found in the first 1, 5 and 20 of the search; the
    same for the texts alone, ranked among text hits and without the pack; pack
    tokens per project; the missed questions, or `none`. It holds question
    texts, so keep it out of the repo.
  - **Exit codes.** 0 OK, 1 below `--min`, 2 bad file, unknown project or
    failed call. A 503 on search counts as not found by search (`error 503`).
  - **Phrasings.** `--phrasings FILE` scores other phrasings next to the old
    ones. The file is a JSON list with one entry per question, in the same
    order, each a list of 1 to 6 non-blank strings of at most 200 characters.
    Example for one question:
    `[["hoe exporteren we facturen", "how do we export invoices", "invoice CSV export endpoint", "Export invoices"]]`
    After all other calls, the tool makes one extra search per question with
    only these phrasings. The old report comes first, then
    `New phrasings: <n> of <total> found` (in the pack, or in the first five of
    the new search), per question the new search rank (or `not found`, or
    `error 503`) and its time, and the question numbers `Gained` and `Lost`.
    With the flag, `--min` applies to the new score only. A bad file or wrong
    length exits 2 before any call, and any failed extra search but a 503 exits
    2 without a report. The phrasings file stays outside the repo.
  - **Header.** Every call sends `X-Fubala-Uncounted: 1`, for leaving these
    calls out of use counts. Nothing counts use yet, so it has no effect today.

### When a code story is done

A code story reaches `done` in two ways only: git proves that its approved,
non-empty work is on the target branch of the remote (`origin`), or a person or
the coordinator closes it as "no code". One function (`app/finish.py`) sets
every final status. The story fields `merged`, `merged_sha`, `merged_branch`,
`approved_sha`, `no_code_reason`, `discard_reason` and `merged_state` (`yes`,
`no`, `discarded`, `no_code`, `not_checked`; null for info, prep and task) are
read-only. `discarded` means the code was thrown away with that reason
(`discard_reason`, from the newest discard record) and the story has no
`base_ref` or is superseded; a story that is being coded again is not shown as
discarded. The card and the story page show the state, and the board filters on
it (URL parameter `merged`). `GET /stories?merged=` and MCP `list_stories` take
`yes`, `no`, `discarded`, `no_code`, `not_checked` or `unmerged` (`no`,
`discarded` or `not_checked`); another value gives 400. The MCP text output
shows at most 25 stories: pass `raw=true` for the full list.

- **Approve** first checks that the branch holds work of its own, then stores
  `approved_sha`. An empty branch, or one with only a merge of the target, stays
  at `human_review` with `land failed: the story branch has no changes`.
- **Commits after the approval** send the story back to the gate. Clean merges
  of the target and a conflict round's merge commit are allowed.
- **Merge delivery** merges locally and never pushes the target. The story parks
  until you push `<target>` and approve again. A project without an `origin`
  can finish code stories only as no code.
- **Push without PR settings** parks until the pushed branch is merged into the
  target; approve again then finishes it.
- **Unreachable remote or forge** never fails the story: it stays at
  `human_review` with `land failed: push failed: ...` (approve again retries),
  and a poller tries again on the next poll.
- **`auto_approve_after_ai_review`** does not finish code stories: they park at
  the spec gate.

### Story lifecycle & guardrails

The server's own spec → review → coder pipeline owns everything after "queue":

```
backlog ── queue ──▶ queued ── scheduler ──▶ in_progress ── runner ──▶ ai_review
ai_review ── approved ──▶ human_review ── approve ──▶ done   (the human gate)
ai_review ── rejected ──▶ queued          (the reason feeds the next spec run)
in_progress ── error ──▶ failed ── queue/retry ──▶ queued
queued ── unqueue ──▶ backlog
human_review (spec gate) ── unqueue + reason ──▶ backlog
```

A coder that fails on purpose in the code stage (a `FUBALA_FAIL` block) is
corrected without losing the work: post the decision as a note with
`as_feedback: true` (`POST /stories/{id}/notes`, MCP `add_story_note`), then
retry to `queued` or `executing`. Spec, `spec_version`, `base_ref` and the
branch are kept; the note is binding for the next coder run and the code
review and overrides the spec where they differ. A description edit alone
does not reach the coder.

`retry` keeps the spec and `base_ref`. `re-spec`
(`POST /api/v1/stories/{id}/re-spec`, MCP `respec_story`) clears the spec,
`spec_version` and `base_ref`, discards the worktree and queues the story for
a fresh spec run. Both accept `failed`, `blocked`, `backlog` and
`queued` stories. `retry` also accepts a parked story (`human_review`, error
starting `failed with unmerged work:`), which `re-spec` refuses with 409.

The scheduler picks up queued stories, generates a spec, AI-reviews it, then
(after the human approves the spec) runs the coder in an isolated git
worktree.

#### Waiting queue

Status `waiting` parks a story until a date. A `failed`, `backlog` or `queued`
story can be parked (any other status returns 409): `PATCH /stories/{id}` or MCP
`park_story(story, until, reason, then="queued")`, with `wait_until`
(required, in the future; a naive datetime counts as UTC), `wait_reason`
(required, one line, at most 300 characters) and `wait_then` (`queued` or
`backlog`, default `queued`). The wait fields must be the only fields in that
PATCH. Validation failures return 422.

`POST /stories/{id}/unpark` (MCP `unpark_story`) sends a `waiting` story to its
`wait_then` at once (409 if it is not `waiting`). Otherwise the scheduler moves
it there when `wait_until` has passed and adds the note "back from waiting:
<reason>". The sweep reads the database on every call, so a restart loses
nothing.

Dependents in `backlog` or `queued` become `blocked` with the error
`dependency waiting: <title>`; dependents that an earlier failure blocked are
relabelled the same way. They resume only when the prerequisite is `done`, not
when it leaves `waiting`.

A spec-stage `FUBALA_FAIL` block may carry the line
`fubala_wait: <ISO date> reason: <line>`. If the date is valid, in the future
and at most 120 days away (no timezone counts as UTC), the story parks with
`wait_then=queued` instead of failing. Otherwise it fails as usual with the
note "FUBALA_WAIT ignored: <why>". A `FUBALA_FAIL` from the coder stage always
fails.

The process guard rails (caller identity, tiers, scope, proposals, review
cadence) are in the docs index: [`docs/README.md`](README.md).

### General guardrails

- **Transitions are actions, not status writes** — invalid moves can't be
  expressed; the server validates anyway (409s).
- **Two review gates**: the AI reviewer (`prompts/ai_reviewer.md`) checks the
  spec for completeness/verifiability/consistency and must approve before a
  story reaches `human_review`; an AI rejection requeues the story with the
  reason fed into the next spec run. Only `/approve` at the human gate
  (human_review → done) closes a story, stamping `approved_by`.
- **`human_review` can also be handled by an AI agent** acting as
  lead engineer: approve and reject are API actions (REST, or MCP
  `approve_story` / `reject_story`), so an agent can read the spec, the
  verify output and the diff and pass or reject the gate. Its reject reason
  reaches the next run, and its name is stamped in `approved_by`.
  Such an agent follows the "Coordinator role" in the working rules
  (`docs/mcp-instructions.md`, served via MCP): it coordinates and keeps the
  pipeline full, and is hands-on only for research and steering.
- **The scheduler lives in the server** (never the UI), so stories run headless
  with no browser open. Parallelism: `FUBALA_MAX_PARALLEL_STORIES` (default 2).
- **Prompts are data**: `backend/prompts/spec_writer.md` and
  `backend/prompts/ai_reviewer.md` — edit them without touching code.
- Stories are immutable while in flight or done; failed stories keep their
  error and can be retried.

## Agent tools

The story spec writer is a tool-using agent backed by a small
**read-only** toolset (the coder works in its own worktree):

- `list_files` / `read_file` / `search_files` — grounded in a **project root**
  you configure in Application settings; paths are sandboxed (traversal
  outside the root is rejected) and results are capped
- `list_stories` / `get_story` — the agent can see the board it works within

The Claude Code session runs the tools, feeds results back, and continues until
the model produces its answer. Tool calls stream into the run log. Set a
project root in **Settings → Application** to enable the filesystem tools.

### Guardrails

- **Secret redaction** — every tool result is scrubbed of secret-shaped
  strings (API keys, GitHub/Google/AWS tokens, JWTs, `password=` assignments)
  before it reaches the model, the logs, or the database
- **Sensitive-file deny-list** — `.env*`, keys/credentials, `*.sqlite`/`*.db`
  are refused outright and hidden from listings/search, plus your own globs
  (`tools_deny_globs`)
- **Budgets** — max tool calls and a wall-clock budget per agent run; once
  spent, tools are withdrawn and the model must answer with what it has
- **Stage toggles** — tools for the spec writer can be turned off
- **Injection containment** — tool output is framed as data, not
  instructions, so file contents can't hijack the agent
- All knobs live in **Settings → Application → Agent guardrails**

## Epics & dependencies

Stories can be grouped into **epics** and can **depend on each other**:

- `POST /api/v1/epics` (CRUD); stories carry `epic_id`; the board filters by
  epic (header dropdown, chips on cards) and the new-story modal creates epics
  inline
- **Maintenance epic** — every project has one, titled `maintenance`,
  created on demand:
  - **Create default** — a story with a project and no `epic_id` goes to
    it; the response carries `epic_title` and `epic_defaulted: true`.
  - **Delete move** — deleting an epic moves its stories to their
    project's maintenance epic; stories without a project end up with no
    epic.
  - **409** — deleting a maintenance epic, or setting its status to `done`
    or `archived`, returns 409.
  - **Boot migration** — at startup, epic-less stories that have a project
    move to its maintenance epic, and so do stories with a dangling
    `epic_id`. Stories without a project are left alone.
  - **`require_epic`** — ignored (since #470); setting it on `POST /projects`
    or `PATCH /projects/{id}` has no effect and the response carries a
    `deprecations` entry ("require_epic is ignored: every story gets an epic").
- **Epic `verify_command`** — an optional shell command (max 2000 characters)
  that replaces the verify command for the stories of a prototype epic:
  - **Set** — `POST /api/v1/epics`, `PATCH /api/v1/epics/{id}`, MCP
    `create_epic` and `update_epic`.
  - **Used by** — the verify stage, conflict rounds and `run_verify`.
  - **Prototype only** — it applies only when the epic has a `target_branch`.
    Without one the value is stored but has no effect. Promote stories and
    stories targeting main keep the project command.
  - **Precedence** — epic, then project, then the app setting
    `verify_command`. Only the command changes; the timeout stays
    `verify_timeout`.
  - **Clearing** — a blank value is stored as null. On PATCH, `""` or null
    clears it and an omitted field leaves it unchanged. With MCP
    `update_epic`, pass `""`.
- `depends_on: [story ids]` — validated at set time (unknown ids, self-deps
  and cycles are rejected). The **scheduler will not start a story** until
  every dependency is `done`; blocked cards show what they wait on.
- A **failed dependency cascades**, and Fubala undoes the cascade on its own
  when the dependency recovers:
  - **Cascade** — waiting dependents (`backlog` or `queued`) become `blocked`
    with the error `dependency failed: <title>`, transitively. Stories
    already in flight keep running.
  - **Auto-resume on done** — when the dependency reaches `done` by any path
    (approve, land, merge, reconcile, or the boot sweep after a restart),
    every blocked dependent with no dependency that is still `failed`,
    `blocked` or `superseded` goes back to its pre-block status (`backlog` or
    `queued`), with a note naming the dependency
    (`resumed: dependency <title> done`). This chains down the dependency
    tree.
  - **Restore on retry** — retrying (or re-queueing) the failed dependency
    restores its untouched dependents right away, with the note
    `re-opened: <title> was retried`, also down the tree.
  - **Stays blocked (needs `retry_story` on the dependent)** — a cascade from
    a *cancelled* dependency (error `dependency cancelled: <title>`); a
    dependent that still has another failed, blocked or superseded
    dependency (the retry path checks failed and blocked only); and, on the
    retry path only, a dependent that was PATCHed or changed status since the
    block. A story that failed on its own (`failed`,
    not `blocked`) is never restored.
  - **Coordinator tip** — do not `retry_story` a dependent after its
    dependency recovers. A 409 there usually means it already resumed and the
    scheduler picked it up.
- `POST /api/v1/epics/{id}/sync-main` (human-only) merges the default tip into the epic's
  prototype branch. Body: `project`, `on_conflict` (`"fail"` default or `"story"`), `by`:
  - **`"fail"`** — a conflict is aborted, the branch stays unchanged and the call answers 409.
  - **`"story"`** — a conflict files one code story in the epic (`filed_by` = `by`) and answers
    200 with `status: "conflict_story"`, `story_id`, `files`, `sha` and `default_sha`. While that
    story is still open, a repeat call returns it with `existing: true`.
- Story detail exposes `blocking` (unfinished deps); MCP `create_story`
  accepts `epic_id` and `depends_on` so agents can file coordinated work

### Human-review notifications

When a story lands in `human_review`, the board reacts so you don't have to
watch it:

- a **toast** slides in at the bottom right — auto-dismisses after ~6 s,
  click it to open the story, ✕ to dismiss; one toast at a time (a second
  story reaching review won't fire a new one while the first is up)
- a **soft ding** plays (Web Audio, short sine decay). Browsers' autoplay
  policy may suppress it until you've interacted with the tab.

Both are driven by the board's SSE `story` events; they fire only on the
board page. To disable the sound there is no app-level toggle — mute the
tab (or the site) via the browser's tab context menu. Info and prep stories
that skip human review entirely ("Auto-approve after AI review") never
notify, since they never reach `human_review`; code stories always do.


## Scheduled stories

A schedule is a story template that files a story at each cron match
(`schedules.py`, `routers/schedules.py`).

- **Managing** — in Settings, Schedules tab, or through `/api/v1/schedules`.
  Reads are open; POST, PATCH and DELETE are human-only (`require_human`).
- **Cron** — 5 fields (`*`, numbers, `a-b`, lists, `/n`; weekday 0 and 7 are
  both Sunday; names and `@macros` are rejected), matched against local wall
  time in the schedule's `timezone` (default `UTC`).
- **Firing** — `fire_due` runs on the runner tick. A schedule fires once the
  first cron match after its `anchor_at` has passed, and the firing moves the
  anchor to now: any number of missed slots (downtime) gives one catch-up. A
  PATCH that re-enables the schedule or changes `cron` or `timezone` resets the
  anchor, so nothing fires retroactively.
- **Filed story** — one urgent, queued, tier 1 story from the template, linked
  by `schedule_id`, its title ending with the local date. A disabled project or
  a paused merge train still gets it, with a note.
- **Skip** — if the schedule's newest story is not done, failed or superseded
  (or the project is gone), the firing is recorded as `skipped` and no story is
  filed.
- **One per project** — at most one scheduled story per project runs at a time
  (`in_progress`, `ai_review` or `executing`); other queued scheduled stories in
  that project are held (`scheduled_holds`).
- **Status** — each schedule shows `next_run` (null when disabled), `last_run`,
  `skip_count` and its last 20 firings; the backend keeps 100.


## Review cycles

Every `review_every` landed commits a project gets a review of that range,
and normal work waits until it is done.

- **Cadence** (`review_cadence.py`, `routers/projects.py`) — `review_every`
  counts first-parent commits on `origin/<default branch>` of the project's
  primary repo since the baseline; `0` turns reviews off. Merges of
  review-cycle stories, Renovate commits (subject `from renovate/`, or author
  name or email containing `renovate`) and image-tag-only commits (every
  changed line is an `image:`, `tag:` or `newTag:` line) are not counted;
  `review_commits_excluded` reports them. The count never
  fetches. The baseline is the `to_sha` of the last done cycle, else the
  project's `review_baseline_sha`. That is stamped with the current head by
  `PATCH /projects/{id}` when `review_every` is set above 0 while no baseline
  is stored (and at boot for projects without one, `main.py`). An agent may
  only lower `review_every`, to 1 or more; turning it off and raising it are
  human-only (403).
- **Trigger** (`review_trigger.py`) — once the count reaches `review_every`,
  `check_project` opens one `ReviewCycle` (`from_sha..to_sha`) and files one
  prep story "Review a..b" in the same transaction: urgent, queued, tier 1.
  The description is self-contained, because the spec stage has no git and no
  story tool: per first-parent commit the merged story's title, spec Goal and
  acceptance, a "no story" marker or an "excluded" marker, then `git diff
  --stat` and the range diff per file (capped, with the cut files named). The
  quality-gate text names the project's `verify_command` and `test_command`.
  A project has at most one open cycle. The paths that move a story to `done`
  only mark the project dirty; the git work runs in the runner's sweep (at
  boot, when a project is dirty, and every 300 s), never in a request or
  landing path.
- **Soft freeze** (`review_freeze.py`) — while a cycle is open and not
  postponed, the project's queued, normal-priority code stories are not
  picked up. Exempt are the review story itself, its cycle members per
  `cycle_members` (the review story, its direct fix children and the quality
  gate: the same set that completes the cycle) plus whatever those members
  depend on or are unblocked by, other kinds and priorities, and every story
  past pickup. Stories further down are not exempt. The freeze is read from the DB on every check;
  nothing is cached. While the review story is `failed` the freeze does not
  hold: the cycle stays open, the `failed` entry of `wait_for_events` carries
  `review_cycle`, and a retry brings the freeze back. A held story shows
  `freeze_reason` (cycle id and review story id) in `get_story`.
- **Agent guard** (`review_guard.py`, called in `routers/stories.py`) — while
  the cycle is open, an agent gets 403 on delete, unqueue, discard, decline,
  supersede and cancel of the review story or of any story that depends on it,
  transitively. A human keeps every action.
- **Postpone** (`routers/projects.py`) —
  `POST /api/v1/projects/{id}/review-cycles/{cycle_id}/postpone` with a
  non-blank `reason` is human-only and works once per cycle: a second try, a
  cycle that is not open and a review story that is mid-run all return 409.
  The review story moves to backlog and the freeze lifts. At
  2 x `review_every` commits since the baseline the sweep puts the story back
  as queued and urgent and the freeze is back (`review_trigger.py`).
- **Completion** (`review_trigger.py`) — the cycle is done when the review
  story is `done` and every `cycle_members` story is `done` or `superseded`.
  Stories further down do not hold the cycle open. Its `to_sha` is the next
  baseline.

### Code review of large diffs and merge stories

A review diff of up to 60,000 chars (`DIFF_CHUNK_SIZE`) goes to the reviewer in
one prompt. A larger one goes in turns of whole files, packed in diff order up
to that limit (a larger file gets a turn of its own and is never cut), plus a
summary turn. Before each turn a `note` event says where the review is
(`code review: file 12 of 40`).

A merge story is one with a target branch whose branch took in commits of the
default branch that the target lacks. It is reviewed only on what the merge
decided: conflicted files, files that differ from both parents, and files that
differ from git's own merge of the two. The others are listed as taken over
unchanged. If git cannot tell, the full diff is reviewed. The evidence runs
(tests, mutations and the other checks) always use the full diff.

### Change type and the move check

A story carries `change_type` (`schemas.py`): `normal` (default), `move_only`
or `refactor`. For a story that is not `normal`, the code review runs the
mechanical move check on the full diff when `review_methods.move_check.enabled`
is on (`move_check.py`, `runner.py`): it pairs removed and added blocks that
are equal after normalising whitespace and reports every other changed line.
A `move_only` story is rejected when the check finds a non-move line or did
not see the complete diff; for `refactor` the result is only reported in the
review ledger.

### Review methods

`review_methods` is a per-project setting (`review_methods.py`, set through
`PATCH /projects/{id}` in `routers/projects.py`). The defaults are
`move_check: {enabled: true, min_block_lines: 3}` and
`static: {enabled: false}` and
`complexity: {enabled: false, max_cc_growth: 5, min_confidence: 60}`.
`static` runs ruff and mypy on the changed `.py` files in phase B of the code
review (`runner.py`, `review_evidence.py`). `complexity` runs vulture (dead
code at or above `min_confidence`), radon (`.py`) and lizard (other supported
languages) on the changed files at the base and at head, and reports
complexity growth per function against `max_cc_growth` (`complexity_review.py`,
`runner.py`). A patch is merged per method and validated by
`review_methods.validate`. For an agent, loosening is refused (human-only):
turning an enabled method off, lowering `move_check.min_block_lines`, and
raising `complexity.max_cc_growth` or `complexity.min_confidence`
(`review_methods.loosens`). A future diff-coverage method (none exists yet) must
stay off for projects whose test command uses `pytest -n`.

### Epic scope

- `require_epic` (project setting, `routers/projects.py`) — ignored; the
  response carries a `deprecations` entry ("require_epic is ignored: every
  story gets an epic").
- **Epic scope** (`brief.py`, `epic_scope_prompt_block`) — an epic's goal, in
  scope, out of scope and done-when fields are added as one block to the spec
  writer's system prompt and to the coder's code request (`runner.py`). The
  block is omitted when the story has no epic or all four fields are blank.

## Projects & permissions (zcode-style)

Story worktrees live at `<project-root>/.fubala-worktrees/<story-id>/`
(excluded via the repo's local `.git/info/exclude`, never your tracked
`.gitignore`). The worktree is the coder's designed jail: writes there need
no permission prompt even in ask mode, while writes outside both the
worktree and the project root stay refused. Read-only agents (the
spec writer) have no write tools at all — only the coder writes, only in
its worktree. Deleting a story removes its worktree.

**Projects** are workspaces: a root directory that scopes file tools, the
coder's worktree, and merges. Stories bind to a project
(picker in the new-story modal; manage projects from the
Projects page). The project directory is the agent's **soft guardrail**:

- paths outside the project roots are refused with a pointer to the
  `request_permission` tool
- `request_permission(path, reason)` prompts the operator **live** (toast in
  the corner) — the agent run waits up to 120s for your Approve/Deny;
  approval also remembers the path in the project's extra allowed paths
- **Permission modes** (Settings → Application): `ask` (prompt, default),
  `strict` (deny outright), `skip` (auto-grant everything — yolo; the
  worktree jail, deny-lists and budgets still apply)

The project setting `land_job` defaults to true. Set to false (through
`PATCH /api/v1/projects/{id}` or MCP `update_project`) it applies to Gitea
only and to PRs that do not touch CI paths: a green, up-to-date PR merges at
once with no dwell, and a behind PR skips the dwell. A PR whose mergeability
is still unknown waits.

The project setting `forge` (through `PATCH /api/v1/projects/{id}` or MCP
`update_project`) takes one of `gitea`, `azure_devops`, `github` or
`bitbucket`. Every rule below returns HTTP 400 when violated:

- An unknown value is refused.
- `gitea`: no further checks.
- `github`: merge-train is refused.
- `azure_devops` and `bitbucket`: `delivery=push` is required.
- `azure_devops` and `bitbucket`: `pr_api_base`, `pr_repo`, `pr_base_branch`
  and `pr_token_file` must all be set.
- `azure_devops` and `bitbucket`: `pr_repo` is `<project>/<repo>` (Azure
  DevOps) or `<workspace>/<repo>` (Bitbucket): exactly one `/`, both parts
  non-empty, no whitespace.
- `azure_devops` and `bitbucket`: merge-train is refused.

### Merge train batches

A train batch has a nullable `error` field that says why it went red without a
pull request.

- **Where it shows** — `GET /api/v1/projects/{id}/train`. MCP
  `get_project_train` prints it when set, shortened to 300 characters (`raw`
  gives the full value).
- **Causes:**
  - the batch had no members at flush
  - no member merged (conflict round or bounce)
  - the batch could not be built
  - the PR create failed, or an existing batch PR was not adoptable
  - all members left landing before departure
  - fallback: a story still pointed at a red batch that did not hold it. This
    one can also be set on a batch that had a PR.
- **Not a general red reason** — a batch that goes red on CI normally has
  `error` null. Its details are in `failed_tests` and `ci_status`.

### Post-merge check

A project that lands per PR without CI can end up with two PRs that are each green but red together on the default branch. The post-merge check runs one command on the default-branch head after stories land.

- **Settings** (project form, `PATCH /api/v1/projects/{id}`, MCP `update_project`):
  - `post_merge_command`: null or blank means off.
  - `post_merge_on_red`: `alert` (the default, also when null) or `pause_landing`.
  - The check is active only when the command is set and `merge_train` is off. `post_merge_active` in the project output shows this.
- **When it runs.**
  - When a code story with a `base_ref` reaches done in an active project, it gets `post_merge_state = pending`. Stories with a target branch do not.
  - Each tick starts at most one run per project.
  - A run covers every `pending` and `red` story of the project. A story that lands during a run stays `pending` and starts one follow-up run.
  - After a red run, the default-branch head is checked at most once every 60 s. A new head starts a fresh run. That run covers no stories: it only sets or clears the pause.
  - Projects with a merge train never get a run.
- **Where it runs.**
  - The command runs in a detached checkout of the head at `.fubala-worktrees/postmerge-<project id>`. The checkout is removed afterwards.
  - Which head:
    - With merge delivery, it is the root checkout's `HEAD`.
    - With push delivery, it is the head of the forge's `pr_base_branch`, fetched into the root first.
  - It runs in a worker pod when `run_executor` is `verify` or `pod`.
  - The run holds one `test_slots` slot and no model slot. Its timeout is `verify_timeout`.
  - It never commits, pushes or moves a branch.
- **What is recorded.**
  - Every run is a row in `post_merge_runs`.
  - `post_merge` in `GET /api/v1/projects/{id}` (MCP `get_project`) holds `head_sha`, `status`, `exit_code`, `started_at`, `finished_at`, `output_tail`, `pending_stories` and `red_stories`.
  - Each covered story gets a note with `post_merge`, `result`, `head_sha`, `run_id` and `exit_code`. A green run clears its `post_merge_state`; a red run sets it to `red`.
  - A red run also records a `post_merge_red` event per covered story. `wait_for_events` (`GET /api/v1/stories/wait-for-events`) returns these events.
- **`pause_landing`.** A red run sets `landing_paused`, `landing_pause_reason`, `landing_paused_at` and `landing_pause_head`. The pause holds only Fubala's own merges:
  - Push with a PR: stories stay in `landing` with one `land_paused` note.
  - Merge delivery: approve answers 409 `landing paused: <reason>`, and the story stays at the gate.
  - A PR that a human or another job merges still lands.
  - Fubala never reverts anything and never files a fix story.
- **Clearing the pause.**
  - Any green run clears it, whether it covered stories or followed a new head.
  - You can also call `POST /api/v1/projects/{id}/landing/resume` with `by` and a non-blank `reason` (MCP `resume_project_landing`).
    - It answers 409 `landing is not paused` when there is no pause.
    - Each story in `landing` gets a `land_pause_cleared` note.
    - It does not change `post_merge_state`, so the next red run pauses again.
- **Restarts.**
  - On drain or boot, a run that is still going is marked `interrupted`, and its checkout is removed.
  - The story marks stay as they are, so the next tick starts a new run.

## Application settings

The settings page has an **Application** tab (everything stored in the DB,
effective live — no restart):

- **Default model** — pin one explicitly, or leave on Auto (the project
  default model)
- **Pipeline tuning** — parallel stories (1–16) and queue poll interval
- **Timeouts** — `verify_timeout` accepts 10–7200 s and
  `tools_timeout_seconds` 5–7200 s. Both default to 600 s.
- **Conflict-round verify** — `verify_result.scope` says what a conflict round
  ran:
  - **`touched`** — runs the project `test_command` on the selected tests only,
    listed in `verify_result.tests`. It needs all of:
    - a real merge conflict
    - only test files among the conflicted paths
    - a project `test_command`
    - a prior green verify that was not itself a `touched` run
    - at least one selectable test
  - **`full`** — everything else, including a clean merge. It runs the resolved
    verify command.
  - **Timeout retry** — either scope is retried once per round, only on a
    timeout (exit 124). `verify_result.attempts` holds the count.
- **Auto-approve after AI review** — *deprecated: prefer per-story gates
  (`gate_spec`/`gate_code` below)* — info and prep stories with an explicit
  `VERDICT: APPROVED` skip the human gate (stamped `auto (ai-approved)`);
  code stories park at the spec gate, and unparsable verdicts always wait for
  a human. Off by default. It is not routed through the gate checks.
- **Gates per story (human or auto)** — every story carries `gate_spec` and
  `gate_code` (`human` by default, else `auto`). Set at create (REST, MCP
  `create_story`, or the new-story dialog), while the story is editable via
  PATCH (REST, MCP `update_story`, or the story panel), or as a project
  default (`default_gate_spec`/`default_gate_code` in Projects) that new
  stories inherit. An `auto` gate passes only when every machine check is
  green — and any failed check parks the story at that human gate with the
  failed checks named in a note (`gate_auto` event). Spec gate checks:
  `ai_spec_review_approved`, `no_human_rejection`. Code gate checks:
  `verify_green` (a code story without a verify command fails it, so a human
  decides; info and prep stories pass without one), `ai_code_review_approved`,
  `no_protected_paths`, `no_frozen_paths`, `diff_within_max`
  (added+removed vs `base_ref` ≤ the project's `auto_max_diff_lines`,
  default 400) and `no_human_rejection`. A human **reject at either gate**
  sets `human_rejected`, permanently disabling both auto gates for that
  story — a later all-green run still parks at the human gate.
- **Prompt editing** — the spec-writer and AI-reviewer system prompts are
  editable in-app with reset-to-default
- **System** — provider/story counts

### Story notes (append-only work log)

`POST /api/v1/stories/{id}/notes` — append a secret-redacted work-log note
(`{body, author?}`, max 8192 bytes counted after redaction; no update/delete
routes exist). Notes show in the story panel; `GET /stories/{id}` includes
them oldest-first; the MCP tool `add_story_note` does the same for agents,
and `get_story` renders a `## Notes` tail. Notes are authored, resumable
state (STATE/VERIFIED/NEXT/BLOCKERS); events remain the system's own
record — the two timelines stay separate by design.

### Live refresh (SSE)

The board keeps one shared `EventSource` on `/api/v1/stories/events` for its
whole lifetime. `story` and `story_note` events update the list immediately
and — when the story-detail panel is open for that story — schedule a single
debounced `GET /stories/{id}` (300 ms window, so a burst of events costs one
request). Status is *never* debounced: the panel's badge reads the SSE-fresh
`stories` array, so only the detail sections can lag by up to 300 ms. The list
and the `story` events are light (no long texts): the panel reads those from
the fetched detail. Closing
the panel cancels the pending timer and does **not** close the connection; any
future event kind (e.g. run activity) just needs one extra
`scheduleDetailRefresh` line in `connectBoard`. While the panel is open the
tab title mirrors the story (`status · title`) and is restored on close.
### URL scheme

There is no router: `App.tsx` switches on the store's `view`. The address bar
mirrors it live, and every URL is deep-linkable / refresh-safe:

```
/board | /projects | /settings      # view
?story=<story id>                            # open story-detail panel
&project=<project id>                        # board project filter
&epic=<epic id>                              # board epic filter
```

- View switches `pushState` (the back button steps between views); filter and
  panel changes `replaceState` (no history spam).
- On load, `init()` re-applies the URL after stories are loaded: `?story=` opens
  the panel through the normal `openStory` path — but only if the id exists on
  the board, so a stale link (story deleted elsewhere) is ignored rather than
  opening an empty panel.
- The `popstate` listener re-reads the location, so Back/Forward restore the
  exact view, filters and open panel.
- `vite dev` serves the SPA fallback for `/board` etc. by default, and the
  backend does the same for the built bundle — no extra config.

### Run transparency: live activity, diff viewer, budget meters

While a story runs, the story panel shows what the agent is actually doing —
live, and again after a page refresh.

**Activity feed.** `run_agent` (`backend/app/agent.py`) fires `on_progress` at
each round start and the runner wraps `on_tool`, so every round, tool call and
tool result becomes a `StoryEvent` row (`round`, `tool_call`, `tool_result`)
*and* rides the SSE bus as `story_progress`. The panel appends live events in
the browser and re-seeds from `storyDetail.events` on status-transition
refetches (live SSE events have no DB id, so a refetch is what dedupes them —
residual duplicates within one phase are cosmetic). Tool args are persisted
capped at 80 chars and tool results only record a status heuristic
(`ok`/`error`/`truncated`) — display-only, it never gates anything. Assistant
text is the closest thing to a "thinking summary" the gateway offers (thinking
tokens are not separated out); it is not faked.

**Diff viewer.** `GET /api/v1/stories/{id}/diff` serves the **uncapped**
worktree diff as plain text, folding per `diff --git` file section (hunks fold
at `@@`), with a raw download (`?download=1`). It 404s with a clear message
when the story has no `base_ref` yet, is still pre-execution, or the worktree
is missing/empty. The panel polls it on a light 5s interval while the story is
`executing` — it is read-only (scratch index), so it can't collide with the
coder's commit. The `code_diff` field on `GET /stories/{id}` stays capped at
60k — it is **legacy**, kept for old clients; the viewer uses the endpoint.

**Budget meters.** Each `round` event carries the snapshot
`{round, max_rounds, tool_calls, max_tool_calls, elapsed_s, timeout_s,
prompt_tokens, completion_tokens}` (tokens cumulative across rounds). The story
panel renders `BudgetMeters` — tool calls, rounds, "agent time" (measured from
the first round of the *current* `run_agent` call, not the whole story) and
total tokens — flipping to `near-limit` at ≥80% and `exhausted` at ≥100%.
Board cards show a compact `r{n} · t{n}/{max}` badge with the same colour
states while the story runs.

## History

Fubala is a clean-room rewrite inspired by
[Auto-Claude](https://github.com/B1tMaster/Auto-Claude).
**No code was copied from upstream (AGPL-3.0).** Fubala borrows concepts only:
the spec→worktree→QA pipeline shape, status-driven execution, prompts-as-data.
The structural mistakes are deliberately designed out — see
[Design principles](../README.md#design-principles).
