# Fubala docs

- [Install and operate](INSTALL.md): quickstart, providers, MCP and auth, headless Claude Code, security.
- [Reference](reference.md): API table, lifecycle, epics, schedules, review cycles, projects, settings.
- [Process guard rails](process-guard-rails.md): caller identity, the three tiers, scope,
  proposals and veto, the digest, the review cadence and every human-only action.
- [Fubala working rules](mcp-instructions.md): the instructions every MCP client receives.
- [Worker pods: design](worker-pods-design.md): per-run worker pods.
- [Verify evidence: backend suite under pytest-xdist](verify-xdist-evidence.md).
- [Runbook: a second, separate Fubala instance](runbooks/second-instance.md).
- [Postgres move](design/postgres/README.md): the design and the coordinator decisions.
- [Postgres cutover and rollback runbook](design/postgres/cutover.md).
- [Example: Azure DevOps project](examples/azure-devops-project.json).
- [Example: session start hook](examples/fubala-session-start.py): prints the memory start pack in Claude Code.
- [Board screenshot](images/board.png).
