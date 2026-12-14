# Install and operate Fubala

Setup and operations detail, moved from the front page [README](../README.md) without changes.

## Quickstart

Prerequisites: Python 3.14+, Node 20+, [`uv`](https://docs.astral.sh/uv/).

```bash
make install          # backend deps (uv) + frontend deps (npm)
make backend          # API on :8000 — http://localhost:8000/docs for OpenAPI
make frontend         # UI on :5173, proxies /api to the backend
```

Open http://localhost:5173. The built-in **echo** provider works with zero
configuration, so you can exercise the whole pipeline immediately.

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
Keys entered in the UI are stored locally in SQLite (self-hosted tradeoff).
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
# same machine (loopback needs no token)
claude mcp add --transport http fubala http://localhost:8000/mcp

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

**Auth.** `/mcp` sits behind the same token wall as `/api/v1`. It is off by
default. Turn it on in Settings → Application → *Require a token for API
calls*. With it on, loopback clients are always allowed and every other
client needs the Bearer token. Generate or rotate the token on the same page
(or `POST /api/v1/auth/token` from loopback). The full token is shown exactly
once; afterwards only its last four characters are visible.

**What an agent gets.**

- On connect, the server sends its working rules as MCP instructions
  ([`docs/mcp-instructions.md`](mcp-instructions.md)): read the brief
  first, file every finding as a story, decisions go into the spec, how the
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
  `review_effort`).
- Bounded by `headless_timeout_seconds` (default 2400). With worker pods
  enabled (`run_executor`, `FUBALA_WORKER_IMAGE_REPO`, `worker_image`) the run
  happens in a per-story pod instead of the server's own container.

The token and any provider key reach the CLI only through its environment,
never its arguments, and every log line, event, note and transcript is
redacted with the key as an extra literal.

Requirement: the `claude` CLI on the host that runs Fubala. The Docker image
installs it for the non-root runtime user.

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

## Live tracking (read-only RBAC)

A project's `live_namespaces` (PATCH `/api/v1/projects/{id}`, MCP
`update_project`) lists the namespaces whose running images Fubala reads
(`app/live.py`). It uses the in-cluster ServiceAccount, makes only `get` and
`list` calls on deployments, and maps each image tag to a build commit through
the `Build` rows. Any failure (no namespaces, no in-cluster token, RBAC 403, a
tag without a build row) gives `unknown` with a reason and never raises.

On top of that, a periodic live sweep records these marks and states:

- `landed_sha` (on a story): the commit on main, recorded when a merge is
  reported done (from the PR merge sha, or from the head of the local merge).
  Epic-branch stories never get one; a missing sha stays empty.
- `live_at` (on a story): a mark, not a status. The sweep sets it on done
  stories that have a `landed_sha` and no `live_at`, only when every running
  commit of the project's primary repo has `landed_sha` as a git ancestor. Only
  the primary repo is checked, and the code never clears the mark. If the
  ancestry check fails, the repo state becomes `unknown`.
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
- UI: done story cards show a live / not live / unknown badge, and project
  cards show one row per repo with the newest build tag next to the running
  tag.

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

## Security

Fubala runs AI coding agents that execute shell commands and push to your git
remotes with the credentials you give it. Run it only behind authentication on
a trusted network, never exposed to the internet. Keep provider keys and git
tokens in the settings store or env, never in the repo.


## Worker pod quota preflight

Before creating a worker pod, Fubala reads the namespace ResourceQuota with a named `get`
(never `list`). A pod the quota would refuse is not created: the story is requeued with
`waiting: namespace quota full (...)`. If the quota cannot be read, the old Pending wait runs.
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
