# Runbook: a second, separate Fubala instance with its own Gitea

Goal: run a second Fubala instance that shares nothing with the private one: own data dir, own
database, own secret key, own API token, own providers and keys, own Gitea, own MCP entry.
Every name below was read from `backend/app`; the `file:line` references are the proof.

Placeholders are written `<like-this>`. Never paste a real token into this file or into a
repo. The private instance host (`fubala.<private-host>`) is a **do not use** example: this instance
must never point at it, share its database, or reuse its tokens.

## 1. Run

Either the image (built from `Dockerfile`) or a local checkout.

A server uses Postgres: set `FUBALA_DATABASE_URL` to a database no other instance uses. SQLite
(`FUBALA_DATABASE_PATH`, as in the example below) is only for tests and a local try, without the
memory; see [Database](../INSTALL.md#database).

```bash
cd backend
mkdir -p <data-dir>
# Create the key file first: when FUBALA_SECRET_KEY_FILE is set and the file is missing,
# Fubala refuses to start the secret box (SecretKeyError, secretbox.py:52-53) instead of making one.
# The key goes into the file only, never to the terminal.
( umask 077; uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" > <data-dir>/secret.key )
export FUBALA_DATABASE_PATH=<data-dir>/fubala.db
export FUBALA_SECRET_KEY_FILE=<data-dir>/secret.key
export FUBALA_HOST=127.0.0.1
export FUBALA_PORT=8001
uv run python -m app
```

Use a data dir, DB and `FUBALA_SECRET_KEY_FILE` that no other instance uses. The secret key
encrypts stored repo credentials only (`secretbox.py:1`), not provider keys; if the variable is unset, Fubala creates `secret.key` itself next to the
database (`secretbox.py:28`), so two instances sharing a directory would share a key.
Runtime settings and provider keys live in the DB, not in env.

For the UI, `make frontend` (dev server on :5173) or build `frontend/dist`, which the backend serves.

`Settings` (`backend/app/config.py`, env prefix `FUBALA_`, an optional `backend/.env` is read):

| Variable | Default | Purpose | Source |
|---|---|---|---|
| `FUBALA_DATABASE_PATH` | `backend/data/fubala.db` | SQLite file | `config.py:18` |
| `FUBALA_DATABASE_URL` | empty | empty = SQLite at the path above, else a `postgresql+psycopg` URL | `config.py:20` |
| | | Postgres server: `max_connections` >= 100 (pool 20 + 57 overflow = 77, + 1 readiness NullPool connection, + headroom) | `db.py` |
| `FUBALA_HOST` | `127.0.0.1` | bind host | `config.py:23` |
| `FUBALA_PORT` | `8000` | bind port | `config.py:26` |
| `FUBALA_DEFAULT_MODEL` | unset | overrides the registry default model | `config.py:28` |
| `FUBALA_CORS_ORIGINS` | `["http://localhost:5173","http://127.0.0.1:5173"]` | allowed browser origins (JSON list) | `config.py:29` |

Run the second instance on a different port than the first if both are on one machine.

## 2. Auth bootstrap

A new instance starts with `api_auth_enabled` on and `run_executor` `pod`. The token wall
covers `/api/v1/*` and `/mcp` for every address, localhost included; MCP on localhost needs a
token too.

1. Export `FUBALA_OWNER_BOOTSTRAP` (a secret of your own, for example from `openssl rand -hex 24`) and start the instance.
2. `POST /api/v1/auth/bootstrap` with `{"label": "owner", "secret": "<secret>"}` returns the
   first human token, once. Store it in a password manager; do not print it into logs or
   commit it.
3. Sign in on the board with the human token.
4. Generate the API token: Settings in the UI, or `POST /api/v1/auth/token`. The full token is
   returned exactly once. `GET /api/v1/auth/token` returns only the last 4 characters.
5. Rotating (`POST /auth/token` again) invalidates every Bearer client of the API token, MCP
   included, until their config is updated. `DELETE /auth/token` clears it.

Without a cluster, set `run_executor` to `in_process`, or runs wait.

Locked out: set a new `FUBALA_OWNER_BOOTSTRAP`, restart, and repeat from step 2.

If the instance binds a non-loopback host, keep auth on.
`/api/v1/health` and `/api/v1/health/live` stay open (`main.py:106`).

## 3. Execution without Kubernetes

A new instance starts in `pod` mode: set `run_executor` to `in_process`. Settings (stored in the DB, change via the UI or
`PATCH /api/v1/settings`):

| Setting | Default | Meaning | Source |
|---|---|---|---|
| `run_executor` | `pod` (new install) | `in_process` runs everything in the backend process, AI-written code with the server user's rights; `verify` runs verify in worker pods (the coder stays in the backend); `pod` runs spec, coder, verify and review in worker pods and waits when there is none | `settings_store.py` |
| `worker_image` | empty | image tag for pods; empty = no pods; the coordinator moves it via the settings API after a green `worker-image.yaml` run, `latest` is never followed, `/health` warns when it is older than the newest published tag | `settings_store.py` |
| `worker_fallback_parallel` | `2` | most coder runs on the backend's own node at once; `0` is only accepted with `run_executor=pod` (400 otherwise) | `settings_store.py`, `routers/settings.py` (`patch_settings`) |
| `self_update_enabled` | `False` | laptop self-update; leave off for a server install | `settings_store.py` |

Other settings used by the smoke test: `verify_command` (`settings_store.py`, empty = verify
skipped, and the merge gate with it) and `context_files` (`settings_store.py`, default
`AGENTS.md, CLAUDE.md, HANDOVER.md`). `spec_model` (`settings_store.py`) defaults to
`claude-max/claude-opus-5-6`: set it to a model your providers on this instance can serve.
Presets only seed an empty database: before upgrading an existing install, add the
`claude-opus-5-6` and `claude-sonnet-5-6` rows to `claude-max`, or set `spec_model`.

Shutdown: SIGTERM drains. `FUBALA_DRAIN_SECONDS` (default `120`, `runner.py`, `StoryRunner.stop`) is how long
the current model round may finish before stop.

### Pod mode (optional)

Needs: a Kubernetes cluster, a namespaced ServiceAccount whose Role covers `pods`, `pods/exec`
and `pods/log` (see `CLAUDE.md`), and a worker image registry that the cluster nodes can pull from
on that network. Without the SA token, `in_process` and `verify` run everything in-process; `pod` mode does not
fall back: its runs wait until a pod can be had. Env, read at
call time:

| Variable | Default | Purpose | Source |
|---|---|---|---|
| `FUBALA_WORKER_IMAGE_REPO` | empty (= no pods) | worker image repo without tag; the tag is the `worker_image` setting | `pods.py:278` |
| `FUBALA_STORY_LABEL` | `fubala.dev/story` | label put on worker pods | `pods.py:283`, `pods.py:51` |
| `FUBALA_DEV_NODE_LABEL` | empty (= no toleration or affinity) | node label for the dev node | `pods.py:288` |

## 4. Forge: Gitea or Azure DevOps

PR code goes through a forge interface (`forge.py:111`), and `forge` is `gitea` (the default) or
`azure_devops`. For GitHub and Bitbucket, and a per-forge summary, see `forges.md`.

### Gitea

Installing the temporary Gitea is the owner's job; the minimum Fubala needs:

1. A repo `<owner>/<repo>` with a base branch (`main`), reachable by git from the Fubala machine.
2. A bot (or personal) token with repository write (push branches, open and merge PRs) and
   enough rights on the repo to merge. Save only the token into a file readable by the Fubala
   user, e.g. `<data-dir>/gitea-token` (mode 600). Fubala stores the file's path, never the token
   (`models.py:535`, field `pr_token_file`), and reads it at use.
3. A local clone of the repo; its path is the project `root`.

**How Fubala learns PR state: it polls.** There is no webhook. The land poller sweeps Gitea
(`GET .../pulls/{index}`, `pr.py:351`) no more often than `FUBALA_LAND_POLL_MIN_INTERVAL`
seconds (`runner.py`, `LAND_POLL_MIN_INTERVAL`). Gitea needs no outbound config toward Fubala.

**Branch protection** that fits the merge train (`train.py:1841-1870`): protect the base branch
and enable required status checks. Fubala reads the required contexts from
`GET /repos/{repo}/branch_protections/{branch}` (`pr.py:826`) and merges only when each is
present and `success`. If the protection is unreadable (403/404, checks off, empty list), it falls
back to "every reported context green, and at least one exists". So the repo needs some CI
that reports a status; with no CI, nothing can land through the train. The bot account must be
allowed to merge (a refusal is surfaced as a protected-files error, `pr.py:55`).

**Register the project** (UI, or `POST /api/v1/projects`, `routers/projects.py:412`):

| Field | Value |
|---|---|
| `name` | any |
| `root` | absolute path of the local clone |
| `delivery` | `push` (branch is pushed and a PR opened; default is `merge` into the root checkout, which needs an `origin`: a code story is `done` only after you push the target; without an `origin` it can only be closed as no code) |
| `pr_api_base` | `https://<gitea-host>` (API calls go to `<base>/api/v1/...`) |
| `pr_web_base` | optional public URL for stored PR links |
| `pr_repo` | `<owner>/<repo>` |
| `pr_base_branch` | `main` |
| `pr_token_file` | path to the token file from step 2 |
| `verify_command` | optional per-project verify override |

Tunables (env, read at process start):

| Variable | Default | What it does | Source |
|---|---|---|---|
| `FUBALA_PR_MAX_ATTEMPTS` | `3` | attempts per Gitea call on transient transport errors | `pr.py:35` |
| `FUBALA_PR_BACKOFF_BASE` | `1.0` | exponential backoff base, seconds | `pr.py:36` |
| `FUBALA_PR_RETRY_WINDOW` | `30.0` | cap on total retry sleep, seconds | `pr.py:37` |
| `FUBALA_PR_TIMEOUT` | `30` | per-socket-operation timeout of every Gitea call, seconds | `pr.py:42` |
| `FUBALA_PUSH_MAX_ATTEMPTS` | `3` | attempts for `git push` on transient errors | `workspaces.py:1414` |
| `FUBALA_PUSH_BACKOFF_BASE` | `1.0` | push backoff base, seconds | `workspaces.py:1415` |
| `FUBALA_PUSH_RETRY_WINDOW` | `30.0` | cap on total push retry sleep, seconds | `workspaces.py:1416` |
| `FUBALA_LAND_POLL_MIN_INTERVAL` | `15.0` | minimum spacing of Gitea land-poll sweeps, seconds | `runner.py`, `LAND_POLL_MIN_INTERVAL` |
| `FUBALA_LAND_GREEN_UNMERGED_MIN_DWELL` | `1200.0` | how long a green but unmerged PR waits before the story re-lands (PRs touching `.gitea/` never re-land) | `runner.py`, `LAND_GREEN_UNMERGED_MIN_DWELL` |
| `FUBALA_LAND_LOCK_MAX_HOLD` | `3600.0` | how long a story may hold the per-project land lock before another landing story takes it over, seconds | `runner.py`, `LAND_LOCK_MAX_HOLD` |
| `FUBALA_UNRECOGNIZED_MODEL_HOLD_S` | `900` | probe hold on a Claude Code provider after an unrecognized_model exit on a configured model, seconds; read at each use, not at process start | `runner.py`, `unrecognized_model_hold_seconds` |
| `FUBALA_TRAIN_LAND_MISSING_MIN_DWELL` | `20.0` | how long a "not in main" reading must persist before the train treats it as a verdict | `train.py:92` |

### Azure DevOps

Set `forge=azure_devops` to deliver to Azure DevOps (ADO) instead (`routers/projects.py:48`,
`forge.py:111-118`).

1. **PAT scopes:** Code (Read & write) and Code status (Read). Optional: Build (Read & execute),
   which lets Fubala re-queue a build policy that expired after `main` moved (one `PATCH` per PR,
   evaluation and target head, after the green-unmerged dwell). Without it, or if the re-queue
   fails, the story parks at human_review naming the policy and evaluation: press Queue on the PR.
   Alternative: set the branch policy to 'Build expiration: Never' (`queueOnSourceUpdateOnly:
   true`). Trade-off: the PR is not re-validated against the newer `main` before it merges.
2. **Save the PAT** with `umask 077` to `<data-dir>/ado-pat` (mode 600). Fubala stores only the
   path, in `pr_token_file` (`models.py:535`), and reads it at use.
3. **Field mapping** (UI, or `POST /api/v1/projects`). A copy-ready example with placeholders only:
   [`docs/examples/azure-devops-project.json`](../examples/azure-devops-project.json).

| Field | Value |
|---|---|
| `forge` | `azure_devops` |
| `delivery` | `push` |
| `pr_api_base` | `https://dev.azure.com/<org>` (the org URL) |
| `pr_repo` | `<project>/<repo>` (exactly two parts, no whitespace) |
| `pr_base_branch` | e.g. `main` |
| `pr_token_file` | path to the PAT file, `<data-dir>/ado-pat` |

   The org URL plus `<project>/<repo>` make up the PR URL (`azure_devops.py:96-98`).
   `_check_forge` (`routers/projects.py:428-454`) answers 400 when `delivery` is not `push`, when
   `pr_api_base`, `pr_repo`, `pr_base_branch` or `pr_token_file` is missing, when `pr_repo` is not
   `<project>/<repo>`, or when `merge_train` is on.
4. **Clone origin:** the local clone's `origin` is the ADO HTTPS URL
   `https://dev.azure.com/<org>/<project>/_git/<repo>` with no credentials embedded.
5. **Branch policies on the base branch:** add a build validation that reports status. The merge
   verdict comes from PR statuses and policy evaluations (`azure_devops.py:178-213`), so the
   repo needs a build validation or another policy that reports; without one nothing can land.
6. **Pipeline-file hold:** pipeline files (`azure-pipelines.yml`, `.azuredevops/`) are held for a
   human by an ADO branch policy: a required reviewer with a path filter. ADO enforces this hold,
   not Fubala; it is set up in ADO. Settings: required reviewer = a human or group, path filter
   `/azure-pipelines.yml;/.azuredevops/*`, branch = the base branch. Example only (flags are
   illustrative; Fubala does not run this):

   ```sh
   az repos policy required-reviewer create --branch main --repository-id <repo-id> \
     --required-reviewer-ids <reviewer-id> --path-filter "/azure-pipelines.yml;/.azuredevops/*" \
     --blocking true --enabled true --message "Pipeline files need a human" --org https://dev.azure.com/<org> --project <project>
   ```
7. **Polling only, no webhook.** The land poller works the same as for Gitea.

**Not supported on Azure DevOps:**

- Merge train: rejected with 400 (`routers/projects.py:450-454`).
- Update-branch and re-land of stale PRs: `update_branch` raises `ForgeUnsupported`
  (`azure_devops.py:350-351`).
- Pipeline rerun: `find_latest_workflow_run` and `rerun_workflow_run` raise `ForgeUnsupported`
  (`azure_devops.py:353-357`).
- Job logs: `failed_job_logs` raises `ForgeUnsupported` (`azure_devops.py:359-360`).

## 5. Providers

Add providers and keys on this instance only: UI Providers page, or `POST /api/v1/providers`
(`routers/providers.py:161`, preset list at `GET /providers/presets`, line 127) and
`POST /api/v1/providers/{id}/key` (line 248). Keys are stored in plain text in this instance's database (`providers.py:183`, `providers.py:252`;
`FUBALA_SECRET_KEY_FILE` does not cover them), so protect the DB file. Never copy keys, the DB or the key file from the private instance.
The built-in `echo` provider needs no key and is enough to exercise the pipeline wiring.
Set `spec_model` and `default_model` to models this instance can actually serve.

## 6. MCP per project

MCP is served by the backend at `/mcp` (streamable HTTP, same Bearer auth as `/api/v1`).
Each project gets its own `.mcp.json` pointing at its own instance, with a distinct server name:

```json
{
  "mcpServers": {
    "fubala-work": {
      "type": "http",
      "url": "https://<second-instance-host>:<port>/mcp",
      "headers": { "Authorization": "Bearer <second-instance-token>" }
    }
  }
}
```

Keep `.mcp.json` out of git if it holds a real token. Do not use the private instance's URL.

Alternative (deprecated stdio proxy, `python -m app.mcp`), env read in `mcp.py`:

| Variable | Default | Purpose | Source |
|---|---|---|---|
| `FUBALA_MCP_URL` | empty | full MCP URL; wins when set | `mcp.py:44` |
| `FUBALA_API_URL` | `http://localhost:8000/api/v1` | API base; the MCP URL is derived by replacing the `/api/v1` suffix with `/mcp` | `mcp.py:47` |
| `FUBALA_API_TOKEN` | empty | Bearer token sent to the instance | `mcp.py:53` |

## 7. Smoke checklist

- [ ] `GET /api/v1/health` answers on the new port.
- [ ] Auth: token generated, `api_auth_enabled` on, a remote request without Bearer gets 401.
- [ ] Provider added with a key on this instance; `spec_model` set to a model it serves.
- [ ] `verify_command` set (global or on the project) to something small, e.g. the repo's test command.
- [ ] Project registered per section 4 (Gitea or ADO); the repo has CI or a build validation reporting a status.
- [ ] `.mcp.json` with `fubala-work` connects and lists the project.
- [ ] File one tiny story (e.g. add a line to a docs file). It passes spec, code, verify,
      then a PR appears in the temporary Gitea, goes green and is merged; the story reaches done.
- [ ] The private instance shows nothing of this project, and the reverse.

## 8. Known gaps

Grep over `backend/`, `docker/` and `Dockerfile` (excluding tests, lockfiles, `.venv`) for
the private host name (do not use), registry hosts, `/data/repos` and `gitea-token`:

- private host name (do not use): none found.
- `/data/repos`: none found in code. `docker/entrypoint.sh:4-6` documents that `FUBALA_REPOS`
  clones into `$FUBALA_DATA_DIR/repos/<name>`; that needs `GIT_PUBLIC_HOST` (`entrypoint.sh:19`).
  Impact: the image entrypoint is built for one Gitea host per container; set
  `GIT_PUBLIC_HOST`, `GIT_INTERNAL_URL` and `GITEA_TOKEN_FILE` (`entrypoint.sh:7-12`) per
  instance, or skip `FUBALA_REPOS` and clone by hand.
- `~/.gitea-token`: none found in code (it appears only in `CLAUDE.md` as the coordinator's merge
  token). The token path is a per-project field, `pr_token_file`.
- Registry hosts: none hardcoded. Only the public `ghcr.io/astral-sh/uv:0.13.6` base image
  (`Dockerfile:6`, `docker/worker.Dockerfile:9`) and the PyPI index in `backend/uv.lock`. Impact:
  the image build needs internet access to both. The worker image repo comes from
  `FUBALA_WORKER_IMAGE_REPO`.
- Not code but a dependency on the private setup: `CLAUDE.md` and `.gitea/workflows/` assume
  the house runners (`[self-hosted, amd64]`) and a `ci / test` check. A fresh Gitea has neither,
  so the PR gate has to be provided there (see section 4).
