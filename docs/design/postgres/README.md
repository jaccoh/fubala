# Postgres move

Design text of story e4fe2cec (verbatim), followed by the coordinator decisions.

## Goal
Commit a design doc for moving Fubala from SQLite to Postgres to `docs/design/postgres/README.md`. File the ordered build stories as children (listed at the end). No product code changes.

## Context
- brief v14. The relevant owner rules: a bad API call must never crash Fubala, health probes never depend on the DB pool, restarts are normal, stories stay small, fail fast, and Fubala does not deploy.
- The Postgres move is decided (owner, 12 Nov). The instance will be Fubala's own Postgres in namespace `fubala`. The coordinator applies homelab2 and runs the cutover.
- Only file to touch: `docs/design/postgres/README.md` (new; `docs/design/` does not exist yet).
- What the repo shows today:
  - `backend/app/db.py`: `make_engine` hardcodes `sqlite:///{settings.database_path}`. The `_sqlite_pragmas` connect listener sets WAL, synchronous, foreign_keys and busy_timeout. `SQLITE_BUSY_TIMEOUT_S=30`. The pool is 20+57 with `POOL_TIMEOUT_S=5`.
  - `backend/app/config.py`: `database_path: Path`. There is no URL setting.
  - `backend/app/main.py`: `_fk_cleanup` uses `PRAGMA foreign_key_check` and `rowid`. `_migrate` runs about 69 guarded `ALTER TABLE` statements through `inspect().get_columns`.
  - `backend/app/models.py`: about 40 sa_column/JSON/DateTime uses and 6 ALTER strings.
  - `backend/app/selfupdate.py` opens `sqlite3.connect(db_path)`. It is used only by the laptop install.
  - `backend/app/code_graph.py` uses its own separate sqlite file (not Fubala's state).
  - `backend/tests/test_db_wal.py`, `test_migrate_existing_db.py` and `conftest.py` assume SQLite.
- Not in this checkout: homelab2 (`infrastructure/apps/ems/11-postgres.yaml`, `infrastructure/apps/fubala/`) and the ems repo's `tools/ephemeral_pg.sh`.

## Implementation steps
1. Section "Why": the single-writer limit, busy_timeout holding pool slots, and the 12 Nov incident. Say plainly that sessions held across awaits are story 9cd9bfc8's job, not this one.
2. Section "Instance":
   - Compare own instance vs a database on the ems Postgres. Recommend the own instance, for isolation.
   - Give resources, storage class, the k8si sentinel/quiesce backup and `pg_stat_statements`.
   - List the homelab2 manifests needed by name (StatefulSet, Service, Secret, PVC, backup CronJob, CiliumNetworkPolicy backend→pg).
   - Mark every value copied from ems as "verify against homelab2". It is not readable here.
3. Section "Code-change inventory": a table with file:line references grepped from the current tree, covering every item in Context.
   - Add the setting `FUBALA_DATABASE_URL`. SQLite stays the default, so laptop installs and selfupdate are unchanged.
   - Driver: `psycopg[binary]` 3.
   - Type differences: tz-aware datetimes, JSON vs JSONB, booleans, autoincrement sequences.
   - SQLite-only SQL: PRAGMA, rowid, `text()` SQL found by grep.
   - Pool resizing for Postgres `max_connections`.
4. Section "Tests": every test runs on both backends through a URL env var against a throwaway Postgres, following the ems `tools/ephemeral_pg.sh` pattern. CI wiring touches `.gitea/`, which means a human merge.
5. Section "Data move": a one-shot copy tool. It works in FK order, resets sequences, checks row counts plus an ordered-row checksum per table, and is idempotent (truncate, then re-run).
6. Section "Cutover":
   - Steps: drain (SIGTERM contract), take a final copy, verify, flip the URL, restart.
   - Downtime target: under 10 min, measured in a rehearsal on a snapshot.
   - A restart at any step must be safe.
7. Section "Rollback": set the URL back. The SQLite file is kept read-only and untouched. List any writes made on Postgres that would be lost.
8. Section "Build stories": the same ordered list as the children block, plus the coordinator's homelab2 step. That step is not filed, because Fubala does not deploy.

## Risks & edge cases
- homelab2 and ems details cannot be checked from here. The doc must flag them, not invent them.
- The SQLite path must keep working: the laptop install, selfupdate and test fixtures.
- A health probe must not gain a Postgres pool dependency.
- The CI child touches `.gitea/`, so the land job will wait for the coordinator.

## Acceptance checks
- [ ] `docs/design/postgres/README.md` exists and has sections Why, Instance, Code-change inventory (with file references), Tests, Data move (counts and checksums), Cutover (downtime target), Rollback and Build stories.
- [ ] `git diff --stat` against the base shows only files under `docs/design/postgres/`.
- [ ] The children below are filed, each depending on this story.

## Child stories
- 9ca3f917851f4a109742ef380f5cfe7e: Postgres: database_url setting, psycopg 3 driver, dialect-aware make_engine
- 2ddd4c14f5b548fd95c7e9e6eba3935c: Postgres: throwaway Postgres script and dual-backend test fixture
- 9cd6d34a04b34f70bc2fb520de48ed1a: Postgres: port main.py _fk_cleanup and _migrate to both dialects
- b894c501c01a4dab93e8757169f1d9e1: Postgres: model types and raw SQL fixes until the suite is green on Postgres
- 2c8c7311826a45e1a45d59d5a6a3297d: Postgres: run the backend suite on Postgres in CI
- e230ed761ed64a1484fa317e389cfa0e: Postgres: one-shot SQLite to Postgres copy tool with verification
- fb5d720e94134c339d888a3d8cc6f2bb: Postgres: cutover and rollback runbook with measured rehearsal

## Decisions (coordinator, 13 Nov)
Binding.

- Instance: Fubala's own Postgres in namespace `fubala`; `max_connections` 100 (Postgres default, not changed).
- Server engine pool: `pool_size` 10, `max_overflow` 20 (30 per pod; one server pod, worker pods use no DB).
- `POOL_TIMEOUT_S` stays 5. A pool timeout keeps answering 503; health probes stay independent of the pool.
- `pool_pre_ping=True`.
- `connect_timeout` 5 s (set in `connect_args`; it overrides a value in the URL query).
- URL: env `FUBALA_DATABASE_URL`, from a k8s Secret the coordinator renders from the Ansible vault. Empty = today's SQLite path.
- The password is never logged: the URL is logged with the password masked.
- Out of scope for the engine story: the instance manifest, the data copy and the cutover (later children and the coordinator).
