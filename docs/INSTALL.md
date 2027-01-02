# Install and operate Fubala

Setup and operations detail, moved from the front page [README](../README.md) without changes.

## Database

A server uses **Postgres**: set `FUBALA_DATABASE_URL` to a `postgresql://` URL
(it wins over `FUBALA_DATABASE_PATH`). The server needs `max_connections` >= 100.

SQLite is only for tests and a local try, such as the quickstart below. It runs
without the memory.

The schema is brought up to date at start, in numbered steps recorded in
`schema_migrations`. On Postgres each step is one transaction; a failing step
stops the start with its number and name.

## Quickstart

Prerequisites: Python 3.14+, Node 20+, [`uv`](https://docs.astral.sh/uv/).

```bash
make install          # backend deps (uv) + frontend deps (npm)
make backend          # API on :8000 — http://localhost:8000/docs for OpenAPI
make frontend         # UI on :5173, proxies /api to the backend
```

Open http://localhost:5173. A new install starts protected: sign in first
(below). The built-in **echo** provider needs no key, so you can then exercise
the whole pipeline.

### First sign-in

A new database starts with auth on and `run_executor` set to `pod`. An existing
database keeps its settings.

1. Export a secret of your own and start the backend:

   ```sh
   export FUBALA_OWNER_BOOTSTRAP="$(openssl rand -hex 24)"
   make backend
   ```

   Note the generated value (`echo "$FUBALA_OWNER_BOOTSTRAP"` before
   `make backend`); step 2 needs it.

2. Issue the first human token (the secret works once). Run this in a second
   terminal, and first export the same value there
   (`export FUBALA_OWNER_BOOTSTRAP=<the value from step 1>`); do not generate
   a new one:

   ```sh
   curl -s http://localhost:8000/api/v1/auth/bootstrap \
     -H 'Content-Type: application/json' \
     -d "{\"label\": \"owner\", \"secret\": \"$FUBALA_OWNER_BOOTSTRAP\"}"
   ```

3. Sign in on the board with that human token. Keep it in a password manager.
4. Generate an API token for agents and MCP clients in Settings.

A machine without a cluster must set `run_executor` to `in_process` (Settings,
or `PATCH /api/v1/settings`), or runs wait.

**Locked out** (auth on and no working token): set a new
`FUBALA_OWNER_BOOTSTRAP`, restart, and repeat steps 2 to 4. Localhost is no
way in.

A second, separate instance with its own Gitea: see [`docs/runbooks/second-instance.md`](runbooks/second-instance.md).

### Engine and providers

Every spec, review and code session runs through Claude Code headless (the
`claude` CLI). The providers are:

- `claude-max`: Claude Code OAuth token (`claude setup-token`).
- `zai-plan`: the Z.ai GLM Coding Plan through the Claude Code CLI at
  `https://api.z.ai/api/anthropic`.
- `echo`: the built-in test provider. It needs no key and can't be deleted.

Providers live in the database and are managed from the **Providers** page:
click **+ Add provider**, pick a preset, and adjust the name, slug, base URL
or key. Models can be added and removed, each with a **cost tier** ($/$$/$$$).
Keys entered in the UI are stored in the database (self-hosted tradeoff).
Rows of removed provider kinds are disabled, not deleted, so old story model
ids still display.

## Development

```bash
make test      # backend pytest (no keys needed)
uv run pytest -q -n auto --maxprocesses=4   # same suite, xdist parallel (run from backend/);
                                            # `make test` stays serial as the no-xdist fallback
make test-frontend  # frontend store tests (vitest)
make lint      # ruff
make build     # frontend type-check + production build
```

The test suite may never inherit the server environment. Never run it in the
server pod's shell with that environment. To run it on Postgres, use only
`FUBALA_TEST_DATABASE_URL`, pointed at a throwaway server.

Backend layout: `app/providers/` (the only code that knows
how models are reached), `app/routers/` (HTTP adapters), `app/models.py`
(persistence), `backend/tests/`.

## MCP for AI agents (HTTP)

The server itself speaks MCP over **streamable HTTP at `/mcp`**, on the same
port as the web UI and the REST API. There is no extra process to run: if the
UI opens, the MCP endpoint is up. It is stateless, so any number of agents
can connect at once.

**Connect.** With Claude Code:

```sh
# same machine (localhost needs the token too when auth is on)
claude mcp add --transport http fubala http://localhost:8000/mcp \
  --header "Authorization: Bearer fubala_..."

# another machine (use TLS, see Security)
claude mcp add --transport http fubala https://fubala.example.com/mcp \
  --header "Authorization: Bearer fubala_..."
```

Other clients use their HTTP MCP config, for example:

```json
{
  "mcpServers": {
    "fubala": {
      "type": "http",
      "url": "https://fubala.example.com/mcp",
      "headers": { "Authorization": "Bearer fubala_..." }
    }
  }
}
```

**Auth.** `/mcp` sits behind the same token wall as `/api/v1`. A new install
has it on; an upgraded one keeps its setting (Settings → Application → *Require
a token for API calls*). With it on, every client needs a token, on localhost
too. With it off, a client without a token is an agent and is refused the
human-only actions. Generate or rotate the API token on the same page (or `POST
/api/v1/auth/token`); this needs a human token, or the current API token while
no human token exists. The full token is shown exactly once; afterwards only
its last four characters are visible.

### New machine

One command is enough. A new session then gets the server's instructions,
which tell it to load and search the memory:

```sh
claude mcp add --scope user --transport http fubala https://fubala.example.com/mcp --header "Authorization: Bearer <token>"
```

**Optional session start hook.** It prints a 2,000-token start pack for the
project named after the git folder, and the last saved copy (with its date)
when Fubala cannot be reached. It needs Python 3.9 or newer.

1. Copy [`docs/examples/fubala-session-start.py`](examples/fubala-session-start.py)
   to `~/.claude/hooks/`.
2. Export both variables outside any repo, for example in your shell profile:

   ```sh
   export FUBALA_API_URL="https://fubala.example.com/api/v1"
   export FUBALA_API_TOKEN="<token>"
   ```

3. Add the hook to `~/.claude/settings.json`:

   ```json
   {
     "hooks": {
       "SessionStart": [
         {
           "matcher": "startup|clear|compact",
           "hooks": [
             {
               "type": "command",
               "command": "python3 ~/.claude/hooks/fubala-session-start.py",
               "timeout": 10
             }
           ]
         }
       ]
     }
   }
   ```

`resume` is left out of the matcher: a resumed session already has its context.
Saved copies are in `${XDG_CACHE_HOME:-~/.cache}/fubala/`.

**What an agent gets.**

- On connect, the server sends its working rules as MCP instructions
  ([`docs/mcp-instructions.md`](mcp-instructions.md)): read the memory
  first (start pack, then search; the brief when memory is off or empty), file every finding as a story, decisions go into the spec, how the
  gates and landing work. `get_fubala_instructions` returns them again,
  optionally with a project's "How we work" section.
- Every REST capability as a tool. `tools/list` gives the full set with
  schemas; the main groups are:
  - **Context:** `get_workspace_brief`, `get_project_brief`,
    `update_project_brief`, `list_projects`, `list_epics`, `list_models`.
  - **Stories:** `create_story`, `update_story`, `add_story_note`,
    `queue_story`, `unqueue_story`, `list_stories`, `get_story` (spec, AI
    review, verify output, history), `get_story_diff`, `wait_for_story`
    (blocks until a target status, so agents need not poll).
  - **Gates:** `approve_story`, `reject_story` (the reason reaches the next
    run), `respec_story`, `retry_story`, `supersede_story`, `cancel_story`,
    or the generic `story_action`.
  - **Landing:** `get_project_train`, `pause_project_train`,
    `land_train_batch_now`, `force_merge_train_batch`, and their siblings.
  - **Admin:** projects, epics, providers, models and settings.
- Gate, train and brief actions take a `by` field naming the agent, so the
  board shows who did what. Credentials are never readable through tools:
  a provider key can be set, not read back, and the API token is not a tool.

**Stdio-only clients.** A client that can only launch a command can use the
deprecated stdio bridge, which forwards everything to `/mcp`:

```json
{
  "mcpServers": {
    "fubala": {
      "command": "uv",
      "args": ["run", "--directory", "/abs/path/to/fubala/backend",
               "python", "-m", "app.mcp"],
      "env": { "FUBALA_API_URL": "http://localhost:8000/api/v1",
               "FUBALA_API_TOKEN": "fubala_..." }
    }
  }
}
```

Plain REST works too: see the [API table](reference.md#api).

## Headless Claude Code

Claude Code headless is the only engine. The CLI runs non-interactively
(`claude -p ... --output-format stream-json`) for every spec, review and code
session; the code stage runs inside the story's git worktree. Spec, verify,
AI review, the gates and landing are Fubala's own.

- The board shows the session live while it runs; afterwards the redacted
  transcript is kept per story (`get_headless_transcript` over MCP).
- The run never blocks on a question: `AskUserQuestion` is disabled and the
  prompt tells the CLI to decide.
- Providers: `claude-max` (the token from `claude setup-token`,
  `sk-ant-oat01-...`) and `zai-plan` (Z.ai GLM through its Anthropic URL).
  `echo` is the test provider.
- Per phase you choose the model and the `--effort` level in Settings →
  Application (`spec_model`, `review_model`, `spec_effort`, `code_effort`,
  `review_effort`). `review_model_alternative` (API or MCP only) is used for a
  code review whose reviewer is the model that wrote the code.
- Bounded by `headless_timeout_seconds` (default 2400). With worker pods
  enabled (`run_executor`, `FUBALA_WORKER_IMAGE_REPO`, `worker_image`) the run
  happens in a per-story pod instead of the server's own container.

The token and any provider key reach the CLI only through its environment,
never its arguments, and every log line, event, note and transcript is
redacted with the key as an extra literal.

Requirement: the `claude` CLI on the host that runs Fubala. The Docker image
installs it for the non-root runtime user.

### Where runs execute (`run_executor`)

- `in_process`: the coder, verify and review run as processes of
  the Fubala server. In-process means that AI-written code runs on that machine
  with the server user's rights: it can read and change whatever that user can.
  Choose it for local development only. The server logs a warning at start.
- `verify`: verify runs happen in worker pods; the coder still runs in the
  server process with the server user's rights. When no pod can be had, verify
  runs in-process.
- `pod` (the default for a new install; an existing database keeps its
  setting, `in_process` if never set): spec, coder, verify and review runs
  happen in worker pods. Without a
  usable pod a run **waits** (the story shows the reason) and retries by itself;
  it never starts on the server. A waiting review keeps its stage and its work.

Still run by the server in `pod` mode: `regenerate_on_conflict` commands, the
memory batch (a CLI session without tools), and git and the static complexity
tools, which read story code but do not run it.

## Reporting builds

A build workflow reports each pushed image so Fubala can resolve a tag to its
commit (`GET /api/v1/builds?repo=`, MCP `list_builds`). Fubala holds no registry
credentials; the workflow pushes the report.

Create the builds-only token once with `POST /api/v1/auth/builds-token` (the
clear value is returned once; only its hash is stored; calling it again
rotates). It is accepted on `POST /api/v1/builds` and nowhere else. Store it as
a Gitea Actions secret (for example `FUBALA_BUILDS_TOKEN`), then after the
image push:

```sh
curl -fsS -X POST https://fubala.example.com/api/v1/builds \
  -H "Authorization: Bearer ${FUBALA_BUILDS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d "{\"repo\":\"myrepo\",\"commit_sha\":\"${GITHUB_SHA}\",\"image\":\"${IMAGE}\",\"tag\":\"${TAG}\",\"built_at\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"}"
```

`repo` is the Fubala repo name (`Repo.name`, the primary repo of a project),
not the Gitea `owner/name`. An unknown repo gives 404. Re-posting the same repo
and tag with the same commit returns 200 and changes nothing; a different commit
for an existing tag gives 409 (tags are immutable). A new row gives 201.

### Run-id tags need no report

On Gitea and GitHub a tag of the form `YYYYMMDD-<run_id>` (the UTC date and the
id of the Actions run that built the image) needs no report. The live sweep asks
the forge for that run, with the project's `pr_api_base`, `pr_repo` and
`pr_token_file` (the token must be able to read Actions runs), and stores the
answer as a build row of the primary repo. The run is accepted only when its
`head_sha` is a full sha and the tag date is the run's UTC start date or the day
after. A `pull_request` run counts only when its path names a PR
(`refs/pull/<n>/head`) and that PR is merged; the build row then gets the merge
commit, not the `head_sha`. This assumes that the run builds the image after the
merge. `POST /api/v1/builds` stays for other
forges and for tags without a run id.

## Live tracking (read-only RBAC)

A project's `live_namespaces` (PATCH `/api/v1/projects/{id}`, MCP
`update_project`) lists the namespaces whose running images Fubala reads
(`app/live.py`). It uses the in-cluster ServiceAccount, makes only `get` and
`list` calls on deployments, and maps each image tag to a build commit through
the `Build` rows (or the run-id tag, above). Any failure (no namespaces, no in-cluster token, RBAC 403, a
tag without a build row) gives `unknown` with a reason and never raises.

The coordinator applies this in homelab2, in each live namespace:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: fubala-live-read
rules:
  - apiGroups: ["apps"]
    resources: ["deployments"]
    verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: fubala-live-read
subjects:
  - kind: ServiceAccount
    name: fubala
    namespace: fubala
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: fubala-live-read
```

The real 403 path is only checked once these are applied; the tests use a fake
reader.

On top of that, a periodic live sweep records these marks and states:

- `landed_sha` (on a story): the commit on the default branch, recorded with
  every proven landing (and refined to the PR merge sha where one is reported).
  Epic-branch stories never get one; their `merged_sha` is compared instead.
- `live_at` and `live_version` (on a story): a mark, not a status. It follows
  what production runs: the sweep sets it when every running commit of the
  project's primary repo contains the story's commit, and clears both again
  (with a note on the story) when one no longer does, for example after a
  rollback. `live_at` is the time of measurement, not of the deploy. Only the
  primary repo is checked. A missing commit is fetched once; if it is still
  missing, the clone is shallow, an image known from this repo has an
  unresolved tag, the forge cannot be read or a namespace cannot be read, the
  repo state becomes `unknown` and no mark changes.
- `live_when`, `live_when_state`, `live_when_by` (on a story): the switch it
  waits on, set by the coordinator with a reason (`POST
  /api/v1/stories/{id}/live_when`, MCP `set_live_when`). With `shadow` or `off`
  a deployed story shows as such, not as live. Past `live_when_by` it is a
  `live_decision` item in the coordinator's my_work.
- `live_grace_h` (on a project): hours after done before a story that is not
  live is reported. Integer, default 24, >= 0. Settable by PATCH
  `/api/v1/projects/{id}` and by MCP `create_project` and `update_project`.
- `live_check` (on a project): the sweep's per-repo state, stored as JSON
  `{checked_at, repos: {<repo>: {status, reason, running_commits,
  running_image}}}`. `status` is `ok` or `unknown`.
- `not_live` (my_work item kind): at most one item per repo. For the primary
  repo it lists done stories without `live_at` whose done time is more than
  `live_grace_h` ago; those with a `landed_sha` count as not live, the rest as
  unknown. Any repo whose state is not `ok`, or that has not been checked yet,
  gets one item "live state unknown (reason)".
- UI: done story cards show a live / shadow / switched off / not live / unknown
  badge, and project
  cards show one row per repo with the newest build tag next to the running
  tag.

### Asks

`my_work` of the owner lists `your_asks` (oldest first) and `finished_asks`
(newest first, at most 50). Each has a state: `building`, `merged` (not in
production, or delivered without code and not confirmed in use), `shadow`,
`off`, `live` or `dropped`. An ask of the owner is finished only when it is
`live` or `dropped` (`drop_ask`, with a reason); `fulfil_ask` answers 409
before that, and also for a dropped owner ask. Without `live_namespaces` a code
ask never reaches `live`; an ask without code does once the coordinator sets
`live_when` to `live`. An owner
ask with no movement for more than 7 days is overdue for the coordinator.

### Backfill

`python -m app.live_backfill` (from `backend/`) shows what git and the running
version prove for existing stories, and writes nothing. With `--apply` it writes
`landed_sha`, `live_at`, `live_version` and build rows only. It prints the
counts per state per project and each repo's `live_check` reason.

### Merged audit

`python -m app.merged_audit` (from `backend/`) checks the existing done code
stories against git and writes no database row (it does fetch, which updates
`origin/*` refs). It prints, per project, how many are merged (stored), proven
now, no code, not merged and not checked, and lists each proven, not merged and
not checked story. Lines marked "hint (not proof)" say where to look. With
`--apply` it stores `merged`, `merged_sha` and `merged_branch` of the proven
stories only; reload the board to see them. Run `live_backfill --apply`
afterwards to fill `landed_sha`.

## Security

Fubala runs AI coding agents that execute shell commands and push to your git
remotes with the credentials you give it. Run it only behind authentication on
a trusted network, never exposed to the internet. Keep provider keys and git
tokens in the settings store or env, never in the repo.


## Worker pod quota preflight

Before creating a worker pod, Fubala reads the namespace ResourceQuota with a named `get`
(never `list`). A pod the quota would refuse is not created. Without a test slot, the story is
requeued with `waiting: namespace quota full (...)` (a story in `ai_review` keeps its status and
is retried). With a test slot, it parks: it keeps its status and place, gives the slot up, and
tries again until there is room. If the quota cannot be read, the old Pending wait runs.
The fubala-namespace worker Role:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: fubala-worker
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["create", "get", "list", "delete", "watch"]
  - apiGroups: [""]
    resources: ["pods/exec"]
    verbs: ["create"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
  - apiGroups: [""]
    resources: ["resourcequotas"]
    verbs: ["get"]
    # resourceNames: ["fubala"]   # optional; must match FUBALA_QUOTA_NAME
```

The coordinator applies this in homelab2.
`FUBALA_QUOTA_NAME` names the quota (read per call; default: the namespace name).
