# Postgres cutover and rollback runbook

The coordinator runs this; Fubala does not deploy. Every homelab2 or kubectl-specific name below
is marked "verify against homelab2": it could not be checked from this repo. Every step survives
a restart (see "Restart at each step").

## Preconditions

1. The image carrying the `_migrate` fix (`UPDATE stories SET depends_on='[]' WHERE depends_on IS
   NULL`, `backend/app/main.py`) has booted on SQLite. The rehearsal on live data failed without
   it: 2 of 1266 live stories had `depends_on` NULL (NotNullViolation). Prove it on the live
   database:

   ```
   sqlite3 /data/fubala.db "SELECT count(*) FROM stories WHERE depends_on IS NULL"
   ```

   The result must be `0`. Do not continue otherwise.
2. The Postgres instance is up and accepts connections (namespace `fubala`; verify against
   homelab2).
3. The `FUBALA_DATABASE_URL` Secret is ready, e.g. `postgresql+psycopg://user:pass@host:5432/fubala`
   (Secret name and key: verify against homelab2).
4. The copy tool `backend/tools/sqlite_to_pg.py` is in the image.

## Steps

1. **Drain.** Scale the Deployment to 0 (`kubectl -n fubala scale deploy/fubala --replicas=0`;
   verify against homelab2). SIGTERM drains: no new pickups, the current model round may finish
   for up to `FUBALA_DRAIN_SECONDS` (120 s), uvicorn waits at most 15 s for HTTP requests, and
   stories still in flight get an `interrupted` note. Wait until the pod is gone. The pod's
   `terminationGracePeriodSeconds` is 180 (verify against homelab2).
2. **Final snapshot** with the sqlite3 backup API, from a pod or job that mounts the data volume
   (verify against homelab2):

   ```
   python3 -c "import sqlite3; s=sqlite3.connect('/data/fubala.db'); d=sqlite3.connect('/data/snapshot.db'); s.backup(d); d.close(); s.close()"
   ```

3. **Copy.** The tool truncates the target first, so it can always be re-run:

   ```
   cd backend && uv run python tools/sqlite_to_pg.py --sqlite /data/snapshot.db --pg-url "$FUBALA_DATABASE_URL"
   ```

   Use the plain `postgresql://` form of the URL if the tool rejects the `+psycopg` suffix.
4. **Verify.** Row counts and ordered-row checksums per table, no writes:

   ```
   cd backend && uv run python tools/sqlite_to_pg.py --sqlite /data/snapshot.db --pg-url "$FUBALA_DATABASE_URL" --verify-only
   ```

   Expect all 11 tables OK and 0 MISMATCH.
5. **Flip the URL.** Set `FUBALA_DATABASE_URL` in the Deployment env from the Secret (verify
   against homelab2; commit via a homelab2 PR).
6. **Restart.** Scale back to 1 (`kubectl -n fubala scale deploy/fubala --replicas=1`; verify
   against homelab2). Boot resumes every in-flight story with a `resumed_after_restart` note.
7. **Post-checks.**
   - Health: `curl -fsS https://<fubala host>/api/v1/health` returns OK (host: verify against
     homelab2).
   - Row counts through the API or `psql` match the snapshot (stories, story_events,
     story_notes, projects).
   - One story moves through the pipeline (file a trivial story, watch it leave `backlog`).
   - `self_update_enabled` is still off.

## Restart at each step

- **Before step 1 or during the drain:** nothing has changed. A restart during the drain just
  finishes it; stories get `interrupted` and resume on boot. Re-run the drain.
- **After the drain, before the snapshot:** the SQLite file is the only source of truth and is
  untouched. Redo step 2.
- **During the snapshot:** a partial `snapshot.db` is garbage; delete it and redo step 2. The
  live file is never written by the backup.
- **During the copy or verify:** Postgres holds a partial copy, which nothing reads yet
  (Fubala still points at SQLite). Re-run step 3: the tool truncates first. Then step 4.
- **After a failed verify:** do not flip. Re-run step 3 and 4; if it fails twice, stop and roll
  back (scale back up on SQLite).
- **After the flip, before the restart:** the next boot, however it happens, uses Postgres. If
  anything is wrong, revert the URL (Rollback).
- **During restart or post-checks:** restarts are normal; the boot resumes in-flight stories.
  If the app crash-loops on Postgres, roll back.
- If the pod or node dies at any point before the flip, bringing the Deployment back up on the
  old config returns to SQLite with no data loss.

## Rehearsal results

Done by the coordinator on 14 Nov 07:50Z, on a laptop (Apple M1, local docker `postgres:16-alpine`),
tool from main 1d9951c8. The cluster node is slower than the laptop.

- Snapshot of the live `fubala.db` (sqlite3 backup API inside the pod): 1 s, 164.7 MB.
- Rows: stories 1266, story_events 479224, story_notes 2395, projects 10; 11 tables.
- First run failed: `table stories: IntegrityError: NotNullViolation: null value in column
  "depends_on"` (2 rows). No other NOT NULL column holds NULLs (all tables checked). Hence
  precondition 1.
- After setting those 2 rows to `'[]'`: copy+verify 20.2 s and 20.6 s (two runs; the second
  truncates and gives the same result), `--verify-only` 7.2 s, 11 tables OK, 0 MISMATCH,
  Postgres size 147 MB.

## Downtime budget

Target: under 10 minutes. Budget 3x the laptop times for the cluster node:

| Phase | Time |
|---|---|
| Drain (`FUBALA_DRAIN_SECONDS`, worst case) | 120 s |
| Snapshot (1 s measured) | ~3 s |
| Copy+verify (~20 s measured) | ~62 s |
| Separate verify-only (~7 s measured) | ~22 s |
| Flip, restart, post-checks | ~120 s (estimate, not measured) |
| Total | ~330 s (5.5 min) |

This is under the 10-minute target with margin. Copy+verify already includes a verification
pass, so the extra `--verify-only` run is the conservative case.

## Rollback

1. Scale to 0 (drain as in step 1).
2. Clear `FUBALA_DATABASE_URL` (empty means SQLite) and restart. The SQLite file
   (`/data/fubala.db`) is untouched by the cutover and is used as it was at the drain.

Writes made on Postgres after the flip are lost, because there is no copy back. That is
everything Fubala writes after the restart: new and updated stories, story_events,
story_notes, spec and code rounds with their verdicts, project edits, and settings or provider
keys changed in the UI (they live in the DB). Re-enter those from the board history or notes
if rollback is needed late. The window is short if the post-checks run right after the restart.
