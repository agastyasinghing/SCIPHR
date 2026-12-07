# FTR-01B2-2 — Additive Schema Design and Local PostgreSQL Rehearsal

**Ticket:** FTR-01B2-2  **Branch:** `ftr-01b2-2-additive-schema` (from `ffd9bd5`, the Codex-approved B2-1 checkpoint)
**Scope:** schema design + rehearsal on a **disposable local PostgreSQL**. **Supabase was never contacted; no backfill; `backend/db/models.py` unchanged; no consumer reads the new columns.**
**Labels:** **OBSERVED** (executed this session) · **PROPOSED** · **UNRESOLVED**.

## 1. Deliverables

| File | Purpose |
|---|---|
| `backend/db/b2_migration/001_b2_additive_schema.up.sql` | explicit forward migration |
| `backend/db/b2_migration/001_b2_additive_schema.down.sql` | explicit rollback |
| `backend/db/b2_migration/manifest.json` | version `b2-additive-1`, column/index inventory, expected legacy schema, SHA-256 (LF-normalised) of both SQL files |
| `backend/scripts/b2_schema.py` | standalone runner (`status` / `up` / `down`), target guards, catalog state inspection |
| `backend/scripts/b2_schema_rehearsal.py` | local rehearsal harness A–I (creates and drops its own disposable DB) |
| `backend/tests/test_b2_schema_static.py` | 48 tests, no database |
| `backend/tests/test_b2_schema_postgres.py` | 74 tests, **actual PostgreSQL only** |

## 2. Migration approach

The production DB has no Alembic version table and was built by `Base.metadata.create_all`. Imposing Alembic would add a new framework and a new table to production, so this uses **plain, hash-pinned SQL files and a ~250-line runner with no marker table**. State is derived from the live catalog:

| State | Meaning | `up` | `down` |
|---|---|---|---|
| `LEGACY` | no B2 objects, legacy schema matches the manifest exactly | **runs** | refused |
| `APPLIED` | all 28 columns + both indexes present exactly as specified | refused | **runs** |
| `PARTIAL` | some B2 objects present | refused | refused |
| `INCONSISTENT` | missing table, legacy column missing/unknown/changed, B2 column of the wrong type/nullability, index name taken or different | refused | refused |

`up`/`down` each: verify the SQL file against the manifest hash → one transaction → ask the server who it is (`current_database()`, `inet_server_addr()`) → inspect → `LOCK TABLE fighters, fights IN ACCESS EXCLUSIVE MODE` (`lock_timeout 5s`) → **re-inspect under the lock** → execute the SQL → **inspect again inside the transaction** → commit only if the post-state is exactly `APPLIED` (resp. `LEGACY`). Any exception rolls the whole transaction back (PostgreSQL DDL is transactional). The SQL deliberately has no `IF [NOT] EXISTS`, so a conflicting object also fails inside the database itself. `down` additionally refuses if any B2 column holds data unless `--allow-data-loss` is passed.

`Base.metadata.create_all` is used **only** by the rehearsal harness to reproduce the legacy schema; it is never the migration mechanism.

## 3. Exact DDL (forward)

```sql
ALTER TABLE public.fights
    ADD COLUMN source_fight_url        TEXT,
    ADD COLUMN r_source_fighter_url    TEXT,
    ADD COLUMN b_source_fighter_url    TEXT,
    ADD COLUMN result_category         TEXT,
    ADD COLUMN decision_type           TEXT,
    ADD COLUMN finish_round            SMALLINT,
    ADD COLUMN finish_time_seconds     INTEGER,
    ADD COLUMN duration_seconds        INTEGER,
    ADD COLUMN scheduled_rounds        SMALLINT,
    ADD COLUMN scheduled_rounds_flag   TEXT,
    ADD COLUMN division_std            TEXT,
    ADD COLUMN division_basis          TEXT,
    ADD COLUMN bout_sex_tag            CHAR(1),
    ADD COLUMN is_title_bout           BOOLEAN,
    ADD COLUMN source_provenance       TEXT;

ALTER TABLE public.fighters
    ADD COLUMN source_fighter_url      TEXT,
    ADD COLUMN sex                     CHAR(1),
    ADD COLUMN sex_basis               TEXT,
    ADD COLUMN primary_division        TEXT,
    ADD COLUMN primary_division_basis  TEXT,
    ADD COLUMN divisions_fought        JSONB,
    ADD COLUMN height_cm_src           DOUBLE PRECISION,
    ADD COLUMN reach_cm_src            DOUBLE PRECISION,
    ADD COLUMN age_src                 DOUBLE PRECISION,
    ADD COLUMN weight_lbs_src          DOUBLE PRECISION,
    ADD COLUMN career_block_basis      TEXT,
    ADD COLUMN identity_flag           TEXT,
    ADD COLUMN source_provenance       TEXT;

-- UNIQUE over a nullable column: any number of NULLs, no duplicate non-NULL URL.
CREATE UNIQUE INDEX uq_fights_source_fight_url ON public.fights (source_fight_url);
-- NON-unique on purpose: Montserrat Rendon / Montse Rendon are two rows, one source URL.
CREATE INDEX ix_fighters_source_fighter_url ON public.fighters (source_fighter_url);
```
(The file also sets `lock_timeout`/`statement_timeout` with `SET LOCAL` and adds a `COMMENT ON COLUMN … 'B2 additive: …'` for each new column, which documents provenance in the catalog and disappears with the column.)

**Rollback** (`001_b2_additive_schema.down.sql`): `DROP INDEX public.ix_fighters_source_fighter_url; DROP INDEX public.uq_fights_source_fight_url;` then one `ALTER TABLE … DROP COLUMN …` for each of the 13 fighters and 15 fights columns. Nothing else.

### Column and index inventory
- **fights (15, all nullable, no defaults):** `source_fight_url` TEXT · `r_source_fighter_url` TEXT · `b_source_fighter_url` TEXT · `result_category` TEXT · `decision_type` TEXT · `finish_round` SMALLINT · `finish_time_seconds` INTEGER · `duration_seconds` INTEGER · `scheduled_rounds` SMALLINT · `scheduled_rounds_flag` TEXT · `division_std` TEXT · `division_basis` TEXT · `bout_sex_tag` CHAR(1) · `is_title_bout` BOOLEAN · `source_provenance` TEXT
- **fighters (13, all nullable, no defaults):** `source_fighter_url` TEXT · `sex` CHAR(1) · `sex_basis` TEXT · `primary_division` TEXT · `primary_division_basis` TEXT · `divisions_fought` **JSONB** · `height_cm_src`, `reach_cm_src`, `age_src`, `weight_lbs_src` DOUBLE PRECISION (NULL = missing in source) · `career_block_basis` TEXT · `identity_flag` TEXT · `source_provenance` TEXT
- **Indexes:** `uq_fights_source_fight_url` — **UNIQUE** on `fights(source_fight_url)` (any number of NULLs, no duplicate non-NULL). `ix_fighters_source_fighter_url` — **NON-unique** on `fighters(source_fighter_url)`; a unique constraint is forbidden because Montserrat/Montse Rendon share one URL.
- **Not included (by decision):** `result_detail` (H8); no CHECK/NOT NULL/DEFAULT/FK; no change to `fights.method`, `latest_features`, any `weight_class`, any physical or career-stat column, any intelligence score.

CHAR(1) was kept from B2-A §8; TEXT is used for all label columns so new basis labels never need DDL. Value-domain validation (e.g. `result_category` ∈ the six categories) stays in the backfill tool, not in CHECK constraints (see §9).

## 4. Environment isolation (OBSERVED, tested)

- Target comes **only** from `SCIPHR_TEST_DATABASE_URL`. The runner never reads `DATABASE_URL` (other than refusing a target equal to it) or `backend/.env`; with the variable unset it refuses rather than falling back.
- `validate_target_url` refuses: unspecified/blank, anything containing `supabase`, `pooler`, `amazonaws`, `neon.tech`, `render.com`, `railway`, …, any non-PostgreSQL driver, any host other than `127.0.0.1`/`localhost`/`::1` (including `127.0.0.1.evil.com`), and any database not named `sciphr_test_*`/`sciphr_rehearsal_*` (so `postgres`, `sciphr`, empty and upper-case names are refused). 15 parametrised refusals + equal-to-`DATABASE_URL` + CLI exit 1 without connecting.
- **Second line of defence:** after connecting, the runner asks the server (`current_database()`, `inet_server_addr()`) and refuses a database that is not disposable-named or a non-loopback server (tested against the maintenance database).
- The harness may `CREATE`/`DROP DATABASE` only for names matching the disposable pattern, on a loopback server (`validate_admin_url`). No database was left behind (`pg_database` afterwards: `postgres, template0, template1`).

## 5. Local PostgreSQL used (OBSERVED)

No PostgreSQL was installed on this machine. I ran a **real PostgreSQL 16.2** (`x86_64-pc-mingw64`) from the `pgserver` PyPI package, installed in a scratch virtualenv **outside the repo** (not a project dependency), bound to `127.0.0.1` on an ephemeral port with its data directory in the session scratchpad. SQLAlchemy 2.0.41 + psycopg2 from the project venv connected to it over TCP. Supabase's PostgreSQL major version was not checked; only 16.2 was exercised.

## 6. Rehearsal results (OBSERVED, real PostgreSQL 16.2)

`python -m scripts.b2_schema_rehearsal` creates `sciphr_rehearsal_<hex>`, builds the legacy schema with `create_all`, seeds synthetic data (7 fighters incl. Bruno Silva, both Rendon rows, a zero-stat Pico; 8 fights; 1 event, 1 event_fight, 1 prediction), then runs A–I. **All checks passed** (exit 0):

| Step | Result |
|---|---|
| A–C legacy schema, seed, baseline | counts fighters 7 · fights 8 · events 1 · event_fights 1 · predictions_log 1 · odds_history 0 · narrative_outcomes 0; column defs (incl. ordinal and `attnum`), indexes, constraints, per-row md5 over legacy columns, `xmin`/`ctid` captured |
| D forward | `LEGACY → APPLIED` |
| E verify | columns added = exactly the 15 + 13; indexes added = exactly the 2; **0** indexes/constraints removed, changed or added elsewhere; all 28 new columns nullable with no default; **0** legacy column definitions changed; row counts equal; per-row legacy checksums **identical**; `xmin` and `ctid` **identical for every row (no row was rewritten)**; the 5 other tables byte-identical |
| E behaviour (in a rolled-back transaction) | many NULL `source_fight_url` accepted; duplicate non-NULL `source_fight_url` **rejected**; the two Rendon rows **share** one `source_fighter_url`; JSONB and CHAR(1) round-trip; CHAR(1) rejects 2 characters |
| G rollback | `APPLIED → LEGACY` |
| H verify | full snapshot **identical** to baseline (columns, ordinals, `attnum`, defaults, indexes, constraints, counts); per-row checksums, `xmin`/`ctid` and every table digest identical |
| I reapply | `LEGACY → APPLIED`; logical schema, indexes and constraints identical to the first apply |

**Pre/post-schema comparison:** `fights` 7 → 22 columns, 5 → 6 indexes; `fighters` 32 → 45 columns, 2 → 3 indexes; every other table unchanged. Baseline table digests of the last run (sha256 of per-row legacy md5s): `fights acfb669a…8aad` (stable across runs), `fighters cac70fe0…df90` (varies per run because `created_at` defaults to `now()`); digests before the migration equal digests after the rollback in every run.

**One real PostgreSQL behaviour, recorded rather than hidden:** PostgreSQL never reuses a dropped column's `attnum`. After `up → down → up` the B2 columns exist with higher internal column numbers than the first time. Legacy columns are unaffected and the logical schema is identical; this is why step I compares relative order, and why `ordinal_position` of the B2 columns can differ between a first apply and a re-apply.

## 7. Tests executed (OBSERVED)

| Suite | Count | Backend |
|---|---|---|
| `test_b2_schema_postgres.py` (full rehearsal, forward, rollback, determinism, 14 fail-closed cases, atomicity, backend compatibility, CLI) | **24 passed** | **real PostgreSQL 16.2 only** (skipped unless `SCIPHR_TEST_DATABASE_URL` is set) |
| `test_b2_schema_static.py` (guards, SQL↔manifest consistency, hash pins, isolation greps) | 32 passed | none (no database) |
| `test_b2_reconcile.py` (B2-1, unchanged) | 121 passed | SQLite and in-memory (some real files; **not** PostgreSQL) |
| profile tests | 446 passed | SQLite |
| prediction isolation | 25 passed | no database |
| **Full backend suite** | **900 passed** with `SCIPHR_TEST_DATABASE_URL` set · **876 passed + 24 skipped** without it | |

Fail-closed cases (all on PostgreSQL, each asserts the schema snapshot is unchanged): second application · rollback of an unapplied migration · missing table · wrong legacy column type · unknown extra legacy column · missing legacy column · conflicting pre-existing B2 column with a different type (and rollback refuses to "clean up" someone else's column) · conflicting `NOT NULL DEFAULT` column · conflicting index name · index name taken by a table · partial migration (up **and** down refused) · SQL failing midway (`SELECT 1/0` appended → whole transaction rolled back) · post-verification failure (unexpected extra column → rolled back) · rollback with B2 data refused without `--allow-data-loss` · wrong target environment (server-side database name check) · CLI status/up/up/down/down exit codes.

**Backend compatibility (F):** against the migrated PostgreSQL schema the real `GoldenFeatureCalculator.get_latest_fighter_stats` (`SELECT * FROM fighters`) and the real FastAPI endpoints `/fighters`, `/fighter/{name}` and `/fighter/{name}/history` (7 requests, including Bruno Silva, Rendon, Pico) return **byte-identical JSON** before the migration, after it, and after the rollback. The predictor/orchestrator are mocks in this test (as in the B1 tests); `/predict` was not exercised against PostgreSQL, but no prediction source file mentions any new column (static test) and the 25 prediction-isolation tests pass.

## 8. Execution plan and rollback procedure (PROPOSED — for a later, separately approved step)

1. Independent Codex review of this branch. Human approval of H12 (write authority) and of the production gate below.
2. **Production gate (not implemented here):** this runner cannot target Supabase. A separate, explicit, reviewed mechanism is required, e.g. a distinct environment variable plus a typed confirmation of the project ref, a mandatory `status` run first, and refusal unless a backup manifest file is supplied.
3. Take a full backup (`pg_dump`) and record the §6 snapshot + per-row checksums for production **before** anything runs; confirm the live legacy schema passes the runner's preflight (`status`, read-only). If production differs from the manifest the runner refuses; resolve that before proceeding (see §9, `latest_features` json vs jsonb).
4. `python -m scripts.b2_schema up` against the approved target in a quiet window (metadata-only `ADD COLUMN`, no rewrite; the two indexes build over ~8k/2.6k rows; `ACCESS EXCLUSIVE` lock for well under a second, bounded by `lock_timeout 5s`).
5. Re-take the snapshot and checksums; they must equal the baseline on all legacy columns.
6. **Rollback:** `python -m scripts.b2_schema down` (refuses if any B2 column has data unless `--allow-data-loss`, to be used only after a backup), or restore the backup. Verify the snapshot equals the pre-migration baseline.

## 9. Production prerequisites and unresolved decisions

- **UNRESOLVED — real production schema not yet compared.** The manifest's legacy expectations come from `create_all` on PostgreSQL. B2-A described `latest_features` as JSONB while `models.py` declares `JSON` (rendered as `json`); the preflight accepts either, but production's actual type, column set and index set have not been inspected (and must not be inspected from this task).
- **UNRESOLVED — PostgreSQL version/pooler.** Only 16.2 tested. Supabase's pooler mode (session vs transaction) affects `LOCK`/`SET LOCAL`; a transaction-scoped connection is required.
- **UNRESOLVED — CHECK constraints** on value domains (result category, sex, bases). Left out so the migration stays purely additive and nullable; validation lives in the backfill tool. Revisit before B2-3 if desired.
- **UNRESOLVED — `models.py`:** deliberately unchanged because production does not yet have the columns; adding mapped columns is a post-migration step (otherwise `create_all`-based tests and any ORM `SELECT` would reference missing columns).
- **UNRESOLVED — H12/H1/H2 final sign-off** carried from B2-1; H1 (Bruno Silva held) and H2 (Rendon rows kept, shared URL) are schema-compatible as designed (non-unique fighter URL index; per-bout URLs on `fights`).
- **Remaining requirements for B2-3 (fights backfill):** approval of this schema; production gate and backup (§8); a backfill tool that reuses `b2_reconcile` payload builders, runs only when the reconcile report is `migration_ready` and its payload hash matches, writes only the 15 new `fights` columns by primary key with row-count assertions in one transaction, and is idempotent; pre/post checksums of every legacy column; consumers remain unchanged (H13 separate).


---

## 10. R1 — migration safety corrections (FTR-01B2-2-R1)

Codex's independent verdict on `20d38b1` was BLOCKED on two P1 findings; the schema shape, SQL files and manifest SHA pins are **unchanged** (28 nullable columns, 2 indexes, same hashes). Both findings were reproduced first on disposable local databases (no Supabase).

### 10.1 P1-A — effective target validation
**Reproductions (all confirmed before the fix):** (1) `DATABASE_URL=…@127.0.0.1/…/sciphr_test_x` and `SCIPHR_TEST_DATABASE_URL=…@localhost/…/sciphr_test_x` are the same database; the guard compared raw host strings and allowed it. (2) `validate_admin_url("postgresql://postgres:@127.0.0.1:…/postgres?host=127.0.0.2")` was accepted, and the harness ran `CREATE DATABASE` before checking where the connection really went. Also, `apply_forward(engine)` / `apply_rollback(engine)` trusted a caller-supplied Engine.
**Root causes:** the protection compared URL text, not identity; query parameters were ignored; and the guards lived in the CLI/harness front doors instead of in the mutation functions.
**Corrected behaviour (three independent layers, all enforced inside the mutation entry points):**
1. **URL hygiene.** *Any* query parameter (and any `?`) is refused (libpq `host`, `hostaddr`, `service`, `options`, `sslmode`, …), as is a multi-host authority, a non-loopback host, a non-PostgreSQL driver, a hosted-looking string, or a database name outside `sciphr_test_*`/`sciphr_rehearsal_*`. Protected URLs (`DATABASE_URL`, `SCIPHR_PROTECTED_DATABASE_URL`) are compared by **normalised identity** — every spelling of the local machine (`localhost`, any `127.x.x.x`, `[::1]`, case-insensitive) is one host class — plus effective port (default 5432) and database. An unparseable protected URL fails closed.
2. **Effective identity, before any mutation.** The first statement of every transaction asks the server `current_database()` and `inet_server_addr()`; the database must be disposable-named and the accepting address `127.0.0.1`/`::1`. The harness runs the same check on the maintenance connection **before** `CREATE`/`DROP DATABASE`, on the engine actually passed in (also re-validating its URL and the target database name against the protected set).
3. **Locality proof (tunnels and port-forwards).** A URL saying `127.0.0.1` is not evidence: an SSH tunnel to a production server also arrives from loopback, and even `inet_server_addr()` is then the *remote* host's loopback. So the runner writes a random nonce into a private local temp directory and has the server read it back with `pg_read_file()`. A server that does not share this machine's filesystem cannot, and is refused (`cannot prove the database server runs on this machine`); the nonce file is deleted afterwards.
`apply_forward`, `apply_rollback`, `status`, `_run`, `create_disposable_db`, `drop_disposable_db` all enforce this themselves (new keyword `environ=` makes it testable); the CLI is only a thin wrapper.

### 10.2 P1-B — rollback deleted objects it did not own
**Reproduction (confirmed):** after `up`, an independent index, a CHECK constraint and a DEFAULT were added on `fighters.sex` (B2 data left NULL). `status` still said `APPLIED` and `down` succeeded; PostgreSQL silently dropped the index and constraint (`DROP COLUMN` removes dependent indexes and constraints even without `CASCADE`).
**Root cause:** state inspection checked column types/nullability and the two manifest indexes only; it never looked at what else hangs off the B2 columns, and the NULL-data guard cannot see structure.
**Corrected behaviour:**
- `inspect_state` now reads the catalogs for every B2 column: **`pg_depend`** + `pg_describe_object` (indexes, constraints, views/rules, triggers, extended statistics, sequences, FKs, publication column lists, …) and **`pg_attribute`/`pg_attrdef`** (default expression, identity, generated, ACL, per-column options, inheritance). The only *owned* dependents are the manifest's two indexes, each on its one column. Anything else becomes `UNOWNED_DEPENDENCY:<table>.<col>:<object>` or `UNOWNED_COLUMN_ATTRIBUTE:<table>.<col>:<attr>` and the state is **`INCONSISTENT`**, so both `up` and `down` refuse with the exact reason.
- This check runs under the existing `ACCESS EXCLUSIVE` lock, again immediately before the SQL executes. `--allow-data-loss` is evaluated *after* the state check and only concerns populated B2 values; it can never override ownership. No `CASCADE`, no cleanup.
- **Defence in depth:** an object fingerprint (every non-B2 index, constraint, trigger, default and view around the two tables) is taken under the lock and must be identical after the SQL runs; otherwise the transaction is rolled back (`would create or delete an object outside the B2 manifest`).
- Unrelated objects on *legacy* columns are not blocking and survive an up/down round-trip.

### 10.3 Tests (all PostgreSQL tests run on real PostgreSQL 16.2, disposable local database)
- **P1-A (PostgreSQL):** protected `127.0.0.1` vs requested `localhost` refused by CLI and by direct API; 6 spelling pairs (incl. `[::1]`, `127.0.0.2`, upper-case) refused; alternate protected variable and unparseable protected URL refused, a genuinely different database allowed; direct `apply_forward`/`apply_rollback(allow_data_loss=True)`/`status` on a protected target refused with the schema unchanged; 6 query-parameter overrides refused before any connection (incl. `host=127.0.0.2`); harness `CREATE` and `DROP` refused with a host-override engine, with a non-loopback effective server address, and with an unprovable locality — in each case the set of `sciphr_*` databases is unchanged; wrong-nonce server refused; nonce files cleaned up; the legitimate verified local disposable database is allowed.
- **P1-A (static, no DB):** 7 query/multi-host URLs, 6 host spellings, port/database differences, hostile engines refused without connecting, structural check that every mutation entry point calls the guards.
- **P1-B (PostgreSQL):** the required cases **A** extra index, **B** CHECK, **C** DEFAULT, **D** all three, **E** unexpected dependencies on other B2 columns (index, unique index, view, cross-column CHECK, multi-column index mixing legacy+B2, trigger `UPDATE OF`, extended statistics) — 11 cases × `--allow-data-loss` on/off = 22 runs: rollback is **refused** every time, all 28 B2 columns remain, independent objects and every row value are byte-identical afterwards, and the reason names the object. **F** clean rollback succeeds, snapshot and per-row checksums (incl. `xmin`/`ctid`) equal the baseline, reapplication succeeds. Also: exact reason strings, exactly two owned dependents on a clean schema, populated-data protection preserved, unrelated legacy objects unaffected, fingerprint guard rolls back an unexpected implicit change.
- **Counts:** `test_b2_schema_postgres.py` **74 passed** (24 before; +50) — all on real PostgreSQL; `test_b2_schema_static.py` 48 (+16); B2 reconciliation 121; profile 446; prediction isolation 25. **Full backend suite: 966 passed** with `SCIPHR_TEST_DATABASE_URL` set (Codex baseline 900; +66); **892 passed + 74 skipped** without it. No failures. Warnings: the 2 pre-existing FastAPI `on_event` deprecation warnings.
- **Rehearsal A–I re-run:** passed. Forward `LEGACY→APPLIED`; exactly the 2 manifest indexes as dependents; legacy row checksums and `xmin`/`ctid` identical after forward and after rollback; schema identical to baseline after rollback; reapply logically identical. No database left behind (`pg_database`: `postgres, template0, template1`).

### 10.4 Residual limitations (stated, not hidden)
- The locality proof needs a role that may call `pg_read_file` (superuser or `pg_read_server_files`). That is true of local sandboxes and false for hosted databases, which is intended. A sandbox in a **container with a separate filesystem** (e.g. Docker without a shared mount) is refused too; there is deliberately no override.
- The proof shows the server shares this machine's filesystem; it does not prove the database is *disposable*. That rests on the `sciphr_test_*`/`sciphr_rehearsal_*` name, the protected-URL comparison, and the fact that only a local server can pass.
- Only the two protected variables are compared; a protected target defined elsewhere (e.g. only in `backend/.env`, which the runner deliberately never reads) is covered by the locality proof but not by identity comparison.
- Only PostgreSQL 16.2 exercised. The production apply gate, backup procedure, Supabase schema comparison and H12 sign-off remain open (§8–9).
- **Supabase and production were never contacted.** All connections were to a throw-away PostgreSQL on 127.0.0.1 with a scratchpad data directory; `DATABASE_URL`/`backend/.env` were not read; the production hash pins, `models.py`, predictor, calculator, `backend/intelligence/*`, B1 endpoints and `requirements-prod.txt` are untouched.

---

## 11. R2 — connection binding and PostgreSQL 17 compatibility (FTR-01B2-2-R2)

Both P1 findings are fixed and verified on real PostgreSQL **17.12 and 16.2**. Schema SQL, manifest and hash pins are unchanged. Everything below is OBSERVED on disposable local servers unless stated.

### 11.1 P1-A — verified connection and mutation connection
**Reproduced first (16.2):** an alternating `NullPool` engine verified on 127.0.0.1 and ran `CREATE DATABASE` on 127.0.0.2. An engine with `connect_args={"dbname": <protected>}` was accepted by `status`, and also by `apply_forward` and `apply_rollback`, which both committed on the protected stand-in database (wider than the review finding).
**Corrected behaviour:**
1. `verify_connect_path`: an Engine whose connect path is overridden (`connect_args`, `creator`, custom pool creator, `do_connect` hook) is refused before it connects. It reads SQLAlchemy 2.0 internals and fails closed if their layout changes.
2. `verify_bound_connection`: on the live connection, libpq `dbname`/`host`/`port`/`hostaddr`/`options` and `current_database()` must match the validated URL; server address and nonce proof as before; the effective (port, database) is compared with `DATABASE_URL` and `SCIPHR_PROTECTED_DATABASE_URL`.
3. `create_disposable_db` / `drop_disposable_db` use ONE connection for verification and mutation. `_run` and `status` bind their own connection. The harness's schema build, seed and behaviour checks do the same.

### 11.2 P1-B — PostgreSQL 17 `attoptions`
**Server used:** EDB `postgresql-17.12-3-windows-x64-binaries.zip`, SHA-256 `6ae2465747d38647b156ad2465b16a3e463e88e4b22bd8e154333144c7b04ef4` (matches the publisher's `.sha256` file); `PostgreSQL 17.12, msvc-19.44`, no preloaded libraries.
**Reproduced:** 43 of the 91 PostgreSQL tests failed before the change. Every column, legacy and B2, carried `attoptions = {pg_attver=<digits>}`.
**Catalog behaviour:** the [PostgreSQL 17 documentation](https://www.postgresql.org/docs/17/catalog-pg-attribute.html) says internal `pg_` options cannot be set via DDL and `pg_attver` is the only one. On 17.12, `ALTER COLUMN ... SET (pg_attver=...)` and `RESET (pg_attver)` are accepted **without error** but leave the stored value unchanged; `SET (pg_other=1)` is rejected; user options (`n_distinct`, `n_distinct_inherited`) are stored beside `pg_attver`.
**Corrected behaviour (`has_unowned_options`):** tolerated only when the server is major version 17 AND `attoptions` is exactly one element matching `pg_attver=[0-9]+`. Any other value, any additional element, or the same entry on another major version is refused. All other ownership checks are unchanged. PostgreSQL 18+ is unverified and stays strict.

### 11.3 Results (identical on 17.12 and 16.2)
| Run | Result |
|---|---|
| `test_b2_schema_static.py` | 64 passed |
| `test_b2_schema_postgres.py` | 98 passed, none skipped |
| `test_b2_reconcile.py` / `test_profile_isolation.py` | 121 / 25 passed |
| Rollback dependency and ownership regressions (`-k` subset) | 32 passed |
| Full backend suite, with / without test database | 1006 passed / 908 passed + 98 skipped |
| Rehearsal A-I | passed; `LEGACY→APPLIED→LEGACY→APPLIED`; legacy checksums and `xmin`/`ctid` identical |

No `sciphr_*` database was left on either server. The index + CHECK + DEFAULT case refuses rollback with and without `--allow-data-loss`, and the independent objects survive.
Alternating-address tests need `listen_addresses=127.0.0.1,127.0.0.2`; the one that connects to 127.0.0.2 skips otherwise.

### 11.4 Limitations
- `CREATE`/`DROP DATABASE` cannot run in a transaction, so a local statement-level proxy that switches backends between statements on one client connection is not detected.
- Per-column statistics target, storage mode and compression were not checked in R2; closed in R3 (§12).
- The production gate, backup procedure, Supabase schema/version comparison and H12 sign-off remain open (§8–9). Supabase and production were never contacted.

---

## 12. R3 — column settings protected during rollback (FTR-01B2-2-R3)

**Finding (P2), reproduced on 16.2 and 17.12:** after `up`, `SET STATISTICS 42`, `SET STORAGE PLAIN` or `SET COMPRESSION pglz` on a B2 column left the state `APPLIED`, and `down` dropped the column with the setting.

**Observed clean values for all 28 columns after `ADD COLUMN`:**

| `pg_attribute` | 16.2 | 17.12 |
|---|---|---|
| `attstattarget` | `-1` | `NULL` |
| `attstorage` | the column type's `pg_type.typstorage` (`x` for text, jsonb, char(1); `p` for the rest) | same |
| `attcompression` | empty | empty |

**Corrected behaviour (`changed_column_settings`):** any other value yields `UNOWNED_COLUMN_ATTRIBUTE:<table>.<column>:statistics|storage|compression` and state `INCONSISTENT`, under the same exclusive lock as the other ownership checks, so `up` and `down` refuse. `--allow-data-loss` does not override it. A setting returned to its default is clean again. Settings on legacy columns do not block.

**Results (OBSERVED, identical counts on 16.2 and 17.12):** static 78 · PostgreSQL schema 109 (none skipped) · reconciliation 121 · profile isolation 25 · rollback/ownership subset 43 · full backend **1031 passed** with the test database, 922 passed + 109 skipped without · rehearsal A-I passed. Coverage: statistics on all 28 columns; storage and compression on the 19 text, jsonb and char(1) columns (the other types accept neither). No `sciphr_*` database left on either server.

**Limitations:** the storage and compression tests use `PLAIN` and `pglz`; other values are covered by the no-database predicate tests only. A column or index comment edited after `up` is not compared and would be lost on rollback. Other limitations in §11.4 still apply. Supabase and production were never contacted.
