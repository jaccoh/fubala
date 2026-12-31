# Forges runbook

Fubala projects can live on four forges. The project field `forge` selects the adapter
(`forge_for`, `backend/app/forge.py:386-402`): `gitea` (the default when unset), `github`,
`bitbucket` or `azure_devops`. Any other value answers 400 (`routers/projects.py:101`, `:818`).

- **Polling only, no webhooks.** Fubala reads PR and check state by polling the forge API. No
  forge needs to reach Fubala.
- **The token lives in a file.** The project stores only the path, in `pr_token_file`. Create the
  file with `umask 077` (mode 600), readable by the Fubala user only. The token never enters the
  DB, logs or LLM context; it is read at use (`forge_errors.py:41-52`) and sent only in an
  Authorization header or a git env var.
- All example configs are bodies for `POST /api/v1/projects`. Everything in `<...>` is a
  placeholder.
- Per-adapter facts are cited as `file:line` in `backend/app/`. Lines are current at the time of
  writing; re-check them after the adapter changes.
- **Live-test status:** Gitea is in daily use. GitHub and Bitbucket are **not yet live-tested**
  (stories 65d6b7cd and 98088cf7 are open). Azure DevOps' first live end-to-end test (15517362) is
  also still open, so treat its notes as source-derived, not field-proven.

Merge settings are not project fields. No project can choose a merge method on any forge today.

## gitea

| | |
|---|---|
| Token kind | A bot (or personal) token with repository write: push branches, open and merge PRs. The bot must be allowed to merge. |
| Token file | `<data-dir>/gitea-token` |
| Push auth | none; the clone's remote already has auth (`forge.py:379-380`) |

| Field | Example |
|---|---|
| `pr_api_base` | `https://<gitea-host>` (a trailing `/api/v1` is stripped, `routers/projects.py:104-110`) |
| `pr_web_base` | optional public URL for stored PR links |
| `pr_repo` | `<owner>/<repo>` |
| `pr_base_branch` | `main` |

- **Merge method:** merge commit (`"Do": "merge"`, `pr.py:780`). Not configurable per project.
- **CI path refusal:** `.gitea/` (`forge.py:304-305`). A PR touching it is never auto-landed; a
  human merges it.
- **`ForgeUnsupported`:** `expired_build_policies` (`forge.py:373-374`) and
  `requeue_policy_evaluation` (`forge.py:376-377`); both are Azure DevOps concepts.
- **Merge train:** allowed (`supports_train = True`, `_check_forge` has no Gitea refusal,
  `routers/projects.py:815-857`). It needs `delivery=push` and the full `pr_*` wiring
  (`routers/projects.py:96`).

```json
{
  "name": "<project-name>",
  "root": "<absolute-path-of-local-clone>",
  "forge": "gitea",
  "delivery": "push",
  "pr_api_base": "https://<gitea-host>",
  "pr_repo": "<owner>/<repo>",
  "pr_base_branch": "main",
  "pr_token_file": "<data-dir>/gitea-token"
}
```

### Two "latest" rows for one check name (Gitea v28.5.0)

A commit can carry a `pending` and a `success` row with the same context, and the pending one
blocks the merge. Read in the source at tag `v28.5.0`:

- **Run statuses.** `createWorkflowCommitStatus` (`services/actions/commit_status.go`) hashes
  `context + "\x00" + workflow file` into `context_hash`, so that two workflows with one name stay
  apart. It reuses the context-only hash only when a row the Actions user made with that hash
  already exists.
- **API statuses.** `POST /statuses/{sha}` (`routers/api/v1/repo/status.go`, `NewCommitStatus`)
  sets no hash, so `NewCommitStatus` (`models/git/commit_status.go`) uses
  `HashCommitStatusContext(context)`, the hash of the context alone.
- **Latest rows.** `GetLatestCommitStatus` (`models/git/commit_status.go`) takes the highest
  index per `context_hash`. A run row and an API row of one context are two groups.
- **Merge check.** `GetPullRequestCommitStatusState` and `MergeRequiredContextsCommitStatus`
  (`services/pull/commit_status.go`) match those rows by context name, so both count.
  `Combine` (`modules/commitstatus/commit_status.go`) is `success` only when all are; the
  refusal is `Not all required status checks successful` (`services/pull/merge.go`, HTTP 405).

So an API success never ends a run's pending row; only that run's own job does. Why the run's job
did not end its row on PR 735 was not established.

What Fubala does about it: a conflict round waits for the old head's CI run before it pushes the
new head (`runner.py`, `_wait_for_old_run`). The land job, when this is all that blocks, merges a
new head with the tested tree (`.gitea/workflows/ci.yml`).

## github

Not yet live-tested.

| | |
|---|---|
| Token kind | A fine-grained personal access token limited to the one repo. |
| Minimum scopes | Repository permissions: Contents read and write (push, branch delete: `github.py:498-510`); Pull requests read and write (open, read, comment, merge, update-branch, close: `github.py:128-195`, `:402-475`); Commit statuses read and Checks read (`github.py:304-335`); Metadata read. Optional: Actions read and write, only for the failed-job rerun (`github.py:513-540`). Branch protection read is best effort: when unreadable the adapter treats every reported check as required (`github.py:243-270`). |
| Token file | `<data-dir>/github-token` |
| Push auth | Basic `x-access-token:<token>` as a git extra header (`github.py:211-217`) |

| Field | Example |
|---|---|
| `pr_api_base` | `https://api.github.com`; GitHub Enterprise: `https://<ghe-host>/api/v3` |
| `pr_web_base` | optional; derived otherwise: `https://github.com` for the public API, else the API base without `/api/v3` (`github.py:39-43`) |
| `pr_repo` | `<owner>/<repo>` (not format-checked by `_check_forge`) |
| `pr_base_branch` | `main` |

- **Merge method:** `merge` (merge commit). The adapter accepts `merge`, `squash` or `rebase`
  (`github.py:21`, `:123-126`), but `forge_for` builds `GitHubForge()` with the default
  (`forge.py:400-402`) and no project field passes another value. **A project cannot choose it.**
  The merge is pinned to the head SHA (`github.py:449`).
- **CI path refusal:** `.github/` (`github.py:219-220`). A PR touching it is never auto-landed.
- **`ForgeUnsupported`:** `failed_job_logs_with_run` (`github.py:396-400`),
  `expired_build_policies` (`github.py:428-429`), `requeue_policy_evaluation`
  (`github.py:431-432`).
- **Merge train:** refused with 400 (`routers/projects.py:819-823`). `_check_forge` does not
  enforce `delivery=push` or the `pr_*` fields for GitHub, but set them: a GitHub project needs
  them to run.

```json
{
  "name": "<project-name>",
  "root": "<absolute-path-of-local-clone>",
  "forge": "github",
  "delivery": "push",
  "pr_api_base": "https://api.github.com",
  "pr_repo": "<owner>/<repo>",
  "pr_base_branch": "main",
  "pr_token_file": "<data-dir>/github-token"
}
```

## bitbucket

Bitbucket Cloud only. Not yet live-tested.

| | |
|---|---|
| Token kind | A repository, project or workspace **access token**, or an **Atlassian API token**. App passwords are not supported. Token-file contents decide the auth: `<user>:<api-token>` is Basic for REST and push; anything else is an access token, Bearer for REST (`bitbucket.py:8-12`, `:36-46`). |
| Minimum scopes | Derived from the endpoints used (`bitbucket.py:247-690`): repository read and write (push, refs, commit statuses, merge-base), pull request read and write (open, diffstat, diff, comments, merge, decline). |
| Token file | `<data-dir>/bitbucket-token` |
| Push auth | Basic, with `x-token-auth:<token>` for an access token (`bitbucket.py:44-46`, `:330-338`) |

| Field | Example |
|---|---|
| `pr_api_base` | `https://api.bitbucket.org` (the adapter appends `/2.0/repositories/...`, `bitbucket.py:49-54`) |
| `pr_web_base` | optional; default `https://bitbucket.org` (`bitbucket.py:30`, `:317-328`) |
| `pr_repo` | `<workspace>/<repo>` (exactly two parts, no whitespace, `routers/projects.py:833-848`) |
| `pr_base_branch` | `main` |

- **Merge method:** merge commit (`"merge_strategy": "merge_commit"`, `bitbucket.py:645`; the
  source branch is kept, `close_source_branch: False`). Not configurable per project.
- **CI path refusal:** `bitbucket-pipelines.yml` (`bitbucket.py:340-341`). A PR touching it is
  never auto-landed.
- **`ForgeUnsupported`:** `required_contexts` (`bitbucket.py:516-517`),
  `failed_job_logs_with_run` (`:519-520`), `failed_job_logs` (`:522-523`),
  `expired_build_policies` (`:550-551`), `requeue_policy_evaluation` (`:553-554`),
  `update_branch` (`:556-559`), `find_latest_workflow_run` (`:561-565`),
  `rerun_workflow_run` (`:567-570`).
- **Merge train:** refused with 400 (`routers/projects.py:850-857`). `delivery=push`, `pr_api_base`,
  `pr_repo`, `pr_base_branch` and `pr_token_file` are required (`routers/projects.py:827-837`).

```json
{
  "name": "<project-name>",
  "root": "<absolute-path-of-local-clone>",
  "forge": "bitbucket",
  "delivery": "push",
  "pr_api_base": "https://api.bitbucket.org",
  "pr_repo": "<workspace>/<repo>",
  "pr_base_branch": "main",
  "pr_token_file": "<data-dir>/bitbucket-token"
}
```

## azure_devops

Setup steps (build validation, policy re-queue, clone origin) are in
`docs/runbooks/second-instance.md` §4. First live end-to-end test still open (15517362).

| | |
|---|---|
| Token kind | A personal access token (PAT) |
| Minimum scopes | Code: Read and Write; Code (status): Read (`azure_devops.py:96-540`). Build: Read and execute is optional. |
| Token file | `<data-dir>/ado-pat` |
| Push auth | Basic with the PAT as password, as a git extra header (`azure_devops.py:725-730`) |

| Field | Example |
|---|---|
| `pr_api_base` | `https://dev.azure.com/<org>` (the org URL) |
| `pr_web_base` | optional; PR links default to `<org-url>/<project>/_git/<repo>/pullrequest/<id>` (`azure_devops.py:111-113`) |
| `pr_repo` | `<project>/<repo>` (exactly two parts, no whitespace) |
| `pr_base_branch` | `main` |

- **Merge method:** squash, with the source branch deleted (`azure_devops.py:493`). Not
  configurable per project.
- **CI path refusal:** `azure-pipelines.yml` and `.azure-pipelines/` (`azure_devops.py:736-737`).
  A PR touching them is never auto-landed. **Discrepancy:** `second-instance.md:193-201` names
  `.azuredevops/` for the ADO branch policy path filter; the code says `.azure-pipelines/`. A
  separate story fixes the runbook.
- **`ForgeUnsupported`:** explicit raises for `all_statuses` (`azure_devops.py:639-640`),
  `update_branch` (`:663-664`), `find_latest_workflow_run` (`:666-667`), `rerun_workflow_run`
  (`:669-670`), `failed_job_logs_with_run` (`:719-720`) and `failed_job_logs` (`:722-723`). Any
  other undefined attribute raises `azure_devops: <op> not implemented yet` through `__getattr__`
  (`:739-745`). The set is also named in `UNSUPPORTED` (`:26-34`).
- **Merge train:** refused with 400 (`routers/projects.py:850-857`). `delivery=push` and all
  `pr_*` fields are required (`routers/projects.py:827-837`).

The same example is in `docs/examples/azure-devops-project.json`:

```json
{
  "name": "<project-name>",
  "root": "<absolute-path-of-local-clone>",
  "forge": "azure_devops",
  "delivery": "push",
  "pr_api_base": "<https://dev.azure.com/org>",
  "pr_repo": "<project>/<repo>",
  "pr_base_branch": "<base-branch>",
  "pr_token_file": "<path-to-pat-file>"
}
```
