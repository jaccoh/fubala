# Public repo audit

Fubala is public on GitHub, so every tracked file and every commit can be read by anyone. This
document lists every private-looking hit found in the tree and in the git history, by file, line
and kind only. Matched text is never written here; the one exception is a history hit of kind
`secret`, which shows its first 4 characters.

- **Date rule (history).** A hit introduced by a commit with a committer date on or before
  2026-11-07 is *probably already public*; a later date is *primary Gitea only*. The word is
  "probable": the rule is date-only and has no ancestry condition. The coordinator confirms the
  exact boundary.
- **This story pushes nothing to GitHub.** The coordinator decides on a push or mirror after the
  merge. History is never rewritten.
- **Not covered.** Private names (people, households, private projects) and private domains other
  than the derived internal domain are NOT covered by the committed patterns. After the merge the
  coordinator runs the scanner with `FUBALA_HYGIENE_EXTRA_PATTERNS` and handles those hits in a
  follow-up story. The command, with and without history:

  ```
  cd backend && FUBALA_HYGIENE_EXTRA_PATTERNS=/path/outside/repo uv run python tests/hygiene_scan.py && FUBALA_HYGIENE_EXTRA_PATTERNS=/path/outside/repo uv run python tests/hygiene_scan.py --history
  ```

  With the external patterns set, the guard test fails on the current tree. This is intended.
- Secrets in history are listed for rotation. The `secret` hits below are, as far as the tree
  shows, fake fixtures for redaction tests; they stay marked `rotate` until the coordinator has
  checked each one.

## Patterns

The scanner is `backend/tests/hygiene_scan.py`; the guard is
`backend/tests/test_public_repo_hygiene.py`; intentional cases are in `public-repo-allowlist.txt`
(`<path-glob> <kind> [<line>]  # reason`).

| kind | pattern |
| --- | --- |
| ip | full IPv4 address in 10/8, 172.16/12, 192.168/16 or 100.64/10, with no digit or dot right before or after |
| email | local part starts with a letter; exempt `example.com/org/net` and domains ending in `.example`, `.test`, `.invalid`, `.localhost` |
| path | `/Users/<name>`; `/home/<name>` except `user` and `fubala` |
| hostname | in-cluster service suffix and `.lan` suffix |
| secret | common token prefixes (GitHub, GitLab, Slack, AWS, `sk-` keys), private-key headers, and `token`/`password`/`secret`/`key` assignments followed by 20 or more base64 or hex characters |
| internal-domain | derived at runtime, never committed: the `REG=` host in the build workflow with its first label dropped, matched case-insensitively. If the file or line is missing, a warning is printed and this kind is skipped |
| external | one regex per line from the file named by `FUBALA_HYGIENE_EXTRA_PATTERNS`; off without the variable |

Self-exempt files: the scanner, the guard test, the allowlist and this document. They hold regex
literals and TEST-NET examples but no matched text, so scanning them would only flag themselves.

## Hits

`replaced` rows were recorded from the tree before the replacement (line numbers are those of the
old file). `allowlisted` rows are the current tree. History rows are from
`git log --all -p`, added lines only, deduplicated by file, kind and value hash, keeping the first
commit that introduced the hit.

| source (tree/history) | commit | date | file | line | kind | status | action |
| --- | --- | --- | --- | --- | --- | --- | --- |
| tree | - | - | backend/tests/test___main__.py | 88 | ip | current | replaced |
| tree | - | - | backend/tests/test___main__.py | 96 | ip | current | replaced |
| tree | - | - | backend/tests/test_auth.py | 103 | ip | current | replaced |
| tree | - | - | backend/tests/test_ci_pod_placement.py | 13 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 130 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 135 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 138 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 142 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 178 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 196 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 204 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 223 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_pod_executor.py | 279 | internal-domain | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 114 | ip | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 118 | ip | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 183 | ip | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 184 | ip | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 205 | ip | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 206 | ip | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 793 | ip | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 802 | ip | current | replaced |
| tree | - | - | backend/tests/test_selfupdate.py | 803 | ip | current | replaced |
| tree | - | - | docker/registry-layer-delta.sh | 3 | internal-domain | current | replaced |
| tree | - | - | docs/runbooks/second-instance.md | 8 | internal-domain | current | replaced |
| tree | - | - | .gitea/workflows/build.yaml | 46 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/build.yaml | 111 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/build.yaml | 129 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/build.yaml | 142 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/build.yaml | 156 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/build.yaml | 177 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/build.yaml | 180 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/build.yaml | 220 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/ci.yml | 53 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/ci.yml | 66 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/ci.yml | 87 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/ci.yml | 307 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/ci.yml | 331 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/ci.yml | 344 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/ci.yml | 369 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/ci.yml | 372 | email | current | allowlisted: CI bot git identity set at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/ci.yml | 372 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/ci.yml | 578 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/test-postgres.yml | 46 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/test-postgres.yml | 59 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/test-postgres.yml | 77 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/worker-image.yaml | 34 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/worker-image.yaml | 47 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | .gitea/workflows/worker-image.yaml | 70 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/worker-image.yaml | 80 | internal-domain | current | allowlisted: runtime hosts; moving them to repo variables needs its own story |
| tree | - | - | .gitea/workflows/worker-image.yaml | 115 | hostname | current | allowlisted: in-cluster service URLs used at runtime; a .gitea change never auto-lands |
| tree | - | - | backend/tests/test_delivery_push.py | 2962 | hostname | current | allowlisted: tests the rewrite from in-cluster URLs to public URLs |
| tree | - | - | backend/tests/test_delivery_push.py | 3037 | hostname | current | allowlisted: tests the rewrite from in-cluster URLs to public URLs |
| tree | - | - | backend/tests/test_delivery_push.py | 3045 | hostname | current | allowlisted: tests the rewrite from in-cluster URLs to public URLs |
| tree | - | - | backend/tests/test_guardrails.py | 11 | secret | current | allowlisted: fake tokens, fixtures for the redaction guardrail tests |
| tree | - | - | backend/tests/test_guardrails.py | 12 | secret | current | allowlisted: fake tokens, fixtures for the redaction guardrail tests |
| tree | - | - | backend/tests/test_guardrails.py | 21 | secret | current | allowlisted: fake tokens, fixtures for the redaction guardrail tests |
| tree | - | - | backend/tests/test_guardrails.py | 23 | secret | current | allowlisted: fake tokens, fixtures for the redaction guardrail tests |
| tree | - | - | backend/tests/test_postmerge_run.py | 129 | secret | current | allowlisted: fake token, fixture for redaction tests |
| tree | - | - | backend/tests/test_project_post_merge_out.py | 90 | secret | current | allowlisted: fake private-key header, fixture for redaction tests |
| tree | - | - | backend/tests/test_repo_secret_canary.py | 35 | secret | current | allowlisted: fake sentinel token, fixture for the canary test |
| tree | - | - | backend/tests/test_repos_model.py | 12 | secret | current | allowlisted: fake token, fixture for redaction tests |
| tree | - | - | backend/tests/test_schedules_pulls.py | 24 | secret | current | allowlisted: fake token, fixture for redaction tests |
| tree | - | - | backend/tests/test_stories.py | 1241 | secret | current | allowlisted: fake provider key, fixture for message-redaction test |
| tree | - | - | backend/tests/test_stories.py | 1256 | secret | current | allowlisted: fake provider key, fixture for message-redaction test |
| history | 9901318b05 | 2026-08-26 | backend/tests/test_guardrails.py | 16 | secret (sk-a…) | probably already public | rotate |
| history | 9901318b05 | 2026-08-26 | backend/tests/test_guardrails.py | 55 | secret (ghp_…) | probably already public | rotate |
| history | 57c7d6e961 | 2026-09-26 | backend/tests/test_auth.py | 106 | ip | probably already public | history only |
| history | fcaf3c164a | 2026-09-28 | backend/tests/test_external_execution.py | 1211 | secret (ghp_…) | probably already public | rotate |
| history | bfe2a1c6ec | 2026-10-16 | backend/tests/test___main__.py | 95 | ip | probably already public | history only |
| history | 29708e03bc | 2026-10-16 | backend/tests/test_selfupdate.py | 289 | ip | probably already public | history only |
| history | 041bedb71e | 2026-10-22 | .gitea/workflows/build.yaml | 60 | hostname | probably already public | history only |
| history | 041bedb71e | 2026-10-22 | .gitea/workflows/build.yaml | 103 | internal-domain | probably already public | history only |
| history | 041bedb71e | 2026-10-22 | CLAUDE.md | 33 | internal-domain | probably already public | history only |
| history | 041bedb71e | 2026-10-22 | docker/entrypoint.sh | 26 | email | probably already public | history only |
| history | 041bedb71e | 2026-10-22 | docker/entrypoint.sh | 35 | internal-domain | probably already public | history only |
| history | 3c40c6146c | 2026-10-23 | .gitea/workflows/ci.yml | 201 | hostname | probably already public | history only |
| history | 3c40c6146c | 2026-10-23 | .gitea/workflows/ci.yml | 204 | email | probably already public | history only |
| history | 3c40c6146c | 2026-10-23 | .gitea/workflows/ci.yml | 305 | internal-domain | probably already public | history only |
| history | 60acccfaa0 | 2026-11-02 | .gitea/workflows/worker-image.yaml | 34 | internal-domain | probably already public | history only |
| history | 60acccfaa0 | 2026-11-02 | .gitea/workflows/worker-image.yaml | 93 | hostname | probably already public | history only |
| history | 8d55f36959 | 2026-11-02 | backend/app/pods.py | 286 | internal-domain | probably already public | history only |
| history | 8d55f36959 | 2026-11-02 | backend/app/settings_store.py | 98 | internal-domain | probably already public | history only |
| history | 8d55f36959 | 2026-11-02 | backend/tests/test_pod_executor.py | 158 | internal-domain | probably already public | history only |
| history | 8698ab4014 | 2026-11-02 | backend/tests/test_stories.py | 1264 | secret (sk-a…) | probably already public | rotate |
| history | 60acccfaa0 | 2026-11-02 | docs/worker-pods-design.md | 16 | internal-domain | probably already public | history only |
| history | 9e34de93e4 | 2026-11-03 | backend/app/mcp.py | 4 | internal-domain | probably already public | history only |
| history | 9e34de93e4 | 2026-11-03 | backend/app/mcp_tools.py | 1718 | internal-domain | probably already public | history only |
| history | d336d679fc | 2026-11-03 | backend/tests/test_delivery_push.py | 2644 | hostname | probably already public | history only |
| history | d336d679fc | 2026-11-03 | backend/tests/test_delivery_push.py | 2674 | internal-domain | probably already public | history only |
| history | 9e34de93e4 | 2026-11-03 | backend/tests/test_mcp_proxy.py | 34 | internal-domain | probably already public | history only |
| history | fce221c31c | 2026-11-09 | backend/tests/test_ci_pod_placement.py | 11 | internal-domain | primary Gitea only | history only |
| history | bf6afe8d82 | 2026-11-11 | backend/tests/test_repos_model.py | 11 | secret (ghp_…) | primary Gitea only | rotate |
| history | affa6248ee | 2026-11-12 | backend/tests/test_repo_secret_canary.py | 34 | secret (BEGI…) | primary Gitea only | rotate |
| history | ae25a357a3 | 2026-11-13 | docs/runbooks/second-instance.md | 8 | internal-domain | primary Gitea only | history only |
| history | 2e1453e9bb | 2026-11-14 | .gitea/workflows/test-postgres.yml | 39 | internal-domain | primary Gitea only | history only |
| history | 2e1453e9bb | 2026-11-14 | .gitea/workflows/test-postgres.yml | 57 | hostname | primary Gitea only | history only |
| history | 38a04124f2 | 2026-11-15 | docker/registry-layer-delta.sh | 3 | internal-domain | primary Gitea only | history only |
| history | 1bbdf2717f | 2026-11-20 | backend/tests/test_schedules_pulls.py | 24 | secret (ghp_…) | primary Gitea only | rotate |
| history | 6a121b4a3a | 2026-11-26 | backend/tests/test_postmerge_run.py | 129 | secret (ghp_…) | primary Gitea only | rotate |
| history | 6a121b4a3a | 2026-11-26 | backend/tests/test_project_post_merge_out.py | 90 | secret (ghp_…) | primary Gitea only | rotate |
