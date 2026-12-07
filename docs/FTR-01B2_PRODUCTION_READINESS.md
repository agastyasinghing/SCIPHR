# FTR-01B2-2P — Production Readiness Plan

**Mode:** planning only. Nothing here has been applied to production. Supabase was not contacted and no credentials were read for this document.
**Base checkpoint:** `ftr-01b2-2-additive-schema` @ `3ad00f3c0fd75aaf35e873d6d21f391b25472266` (independent Codex PASS, as reported by the project owner).

**Labels**

| Label | Meaning |
|---|---|
| **LIVE** | Reported by the project owner from their own read-only inspection of the live project. Not re-checked here. |
| **SOURCE** | Read from the repository at the base checkpoint. |
| **LOCAL** | Observed on disposable local PostgreSQL (B2-2 rehearsals and this task). Not evidence about production. |
| **PROPOSED** | Design only. Needs approval. |
| **UNVERIFIED** | Unknown. Must be answered before the step that depends on it. |

## 0. Verdict and order of work

**Production is not ready for the B2 migration.**

1. **Security first (§2).** All 7 public tables have RLS disabled and `anon` and `authenticated` can read, insert, update and delete (**LIVE**). This is independent of B2 and more urgent. New B2 columns would inherit the same table grants.
2. Answer the preflight questions (§3).
3. Back up and prove the backup restores (§4).
4. Build and review the production gate; it does not exist yet (§5).
5. Obtain H12 approval for each write window (§5.3).

### Live facts (LIVE)
PostgreSQL 17.6 · 8,231 fights · 2,615 fighters · 9 prediction logs · 0 non-null `fights.method` · the 32 `fighters` and 7 `fights` legacy columns match the manifest, none missing or unexpected · no migration history entries reported · RLS disabled on all 7 public tables · `anon` and `authenticated` hold SELECT, INSERT, UPDATE, DELETE.

### What was checked locally (LOCAL, PostgreSQL 17.12, synthetic data)
- Every SQL block in this document executed without error.
- With stand-in `anon`/`authenticated` roles: S1 removed all their table privileges; the S2 role could read its four tables and insert a prediction, and was refused DELETE, UPDATE and access to `events`.
- With RLS enabled, B2 `up`, `down`, `up` succeeded as the owner and the §4.2 digests did not change.
- **Not run:** `pg_dump`/`pg_restore` (§4.3–4.4), anything through a pooler or the Data API, and anything on Supabase. These checks say nothing about production's roles or ownership.

## 1. Database access and authentication model (SOURCE)

- **No end-user authentication.** v1 excludes user accounts. Every API endpoint is public.
- **The browser does not use Supabase.** No Supabase client library, URL or key was found in tracked frontend source. The frontend calls the FastAPI backend.
- **The backend connects directly** with SQLAlchemy and psycopg2 using `DATABASE_URL` (`backend/main.py`, `create_engine(database_url, pool_pre_ping=True)`). It does not use `anon` or `authenticated` unless `DATABASE_URL` names them.
- **UNVERIFIED:** which database role `DATABASE_URL` uses, whether that role owns the tables or has `BYPASSRLS`, and whether it is a direct, session-pooler or transaction-pooler connection.

| Caller | `fighters` | `fights` | `odds_history` | `predictions_log` | `events`, `event_fights`, `narrative_outcomes` |
|---|---|---|---|---|---|
| API runtime (`main.py`, `intelligence/`, `fighter_profile/`, `src/`) | SELECT | SELECT | SELECT | SELECT, INSERT | none |
| `scripts/resolve_outcomes.py` | — | — | — | SELECT, UPDATE | none |
| `scripts/seed_scorecard.py` | — | SELECT | — | SELECT, INSERT | none |
| `scripts/migrate_csv.py` | DDL (`create_all`), INSERT, UPDATE | DDL, INSERT | DDL | DDL | DDL |
| `scripts/b2_reconcile.py` | SELECT | SELECT | — | — | — |

Notes:
- `/events` is served from `backend/events/events.json`, not from the `events` table.
- `/historical-scorecard` publishes `predictions_log` rows through the API.
- `/predict` inserts into `predictions_log`; a failed insert is logged and swallowed, so a missing grant would **silently** stop prediction logging.
- `golden_feature_calculator` runs `SELECT * FROM fighters`, so column-level grants are not an option without a code change.
- `value_bet.py` mentions `scripts/fetch_odds.py`, which is not in the repository. **UNVERIFIED:** what, if anything, writes `odds_history`.
- **UNVERIFIED:** consumers outside this repository (notebooks, dashboards, cron jobs, Supabase Edge Functions) and any use of `service_role`.

## 2. RLS and grants remediation (PROPOSED — not applied)

### 2.1 Risk
Anyone holding the project URL and the `anon` key could read, change or delete data through Supabase's Data API, if that API exposes `public`. **UNVERIFIED:** whether the Data API is enabled, where the `anon` key has been shared, and whether anything was already altered. Treat data integrity as unproven until the checks in §2.5.

If the Data API is not needed (nothing in the repository uses it), disabling it or removing `public` from its exposed schemas is a fast containment step in the dashboard. It does not replace the grants fix.

### 2.2 Gate before any change (read-only)
Run as the exact role in the backend's `DATABASE_URL`, then inspect ownership:
```sql
SELECT current_user, session_user;
SELECT rolname, rolsuper, rolbypassrls, rolcreaterole FROM pg_roles WHERE rolname = current_user;
SELECT c.relname, pg_get_userbyid(c.relowner) AS owner, c.relkind, c.relrowsecurity, c.relforcerowsecurity, c.relacl
FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','v','m','S','f') ORDER BY 1;
SELECT grantee, table_name, privilege_type FROM information_schema.role_table_grants
WHERE table_schema = 'public' ORDER BY 1, 2, 3;
SELECT pg_get_userbyid(defaclrole) AS grantor, defaclnamespace::regnamespace, defaclobjtype, defaclacl FROM pg_default_acl;
SELECT p.proname, p.prosecdef, p.proacl FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace;
SELECT * FROM pg_policies WHERE schemaname = 'public';
```
**Stop** if the backend role neither owns the tables nor has `BYPASSRLS`: step S1 would then break the API, and S2 policies must go in with it.

### 2.3 S1 — close public access (smallest change; assumes the backend role owns the tables)
```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
REVOKE ALL ON TABLE public.fighters, public.fights, public.events, public.event_fights,
    public.predictions_log, public.odds_history, public.narrative_outcomes FROM anon, authenticated, PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated, PUBLIC;
ALTER TABLE public.fighters           ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.fights             ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.events             ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.event_fights       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.predictions_log    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.odds_history       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.narrative_outcomes ENABLE ROW LEVEL SECURITY;
-- Replace "postgres" with every role that creates objects in public (see pg_default_acl).
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON TABLES FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon, authenticated;
COMMIT;
```
- No policies are created, so RLS denies every non-owner without `BYPASSRLS`.
- `REVOKE ALL` also removes TRUNCATE, REFERENCES and TRIGGER. RLS does not restrict TRUNCATE, so the revoke is required.
- `FORCE ROW LEVEL SECURITY` is deliberately not used; it would apply to the owner.
- Functions and views in `public` are not covered. Review the §2.2 output; a `SECURITY DEFINER` function or an owner-rights view can bypass this.

### 2.4 S2 — least-privilege backend role (follow-up change, with its own approval)
Create the role without a password in source or chat; set the password out of band.
```sql
BEGIN;
CREATE ROLE sciphr_api LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
GRANT USAGE ON SCHEMA public TO sciphr_api;
GRANT SELECT ON public.fighters, public.fights, public.odds_history TO sciphr_api;
GRANT SELECT, INSERT ON public.predictions_log TO sciphr_api;
GRANT USAGE ON SEQUENCE public.predictions_log_id_seq TO sciphr_api;
CREATE POLICY api_read ON public.fighters        FOR SELECT TO sciphr_api USING (true);
CREATE POLICY api_read ON public.fights          FOR SELECT TO sciphr_api USING (true);
CREATE POLICY api_read ON public.odds_history    FOR SELECT TO sciphr_api USING (true);
CREATE POLICY api_read ON public.predictions_log FOR SELECT TO sciphr_api USING (true);
CREATE POLICY api_log  ON public.predictions_log FOR INSERT TO sciphr_api WITH CHECK (true);
COMMIT;
```
Then point the backend's `DATABASE_URL` at `sciphr_api`. Maintenance scripts keep a separate owner credential that is not deployed with the API. Policies use `true` only, so they create no dependency on any column. **UNVERIFIED:** the sequence name, custom-role login through the Supabase pooler, and the pooler username format.

### 2.5 Verification and rollback
After S1 (and again after S2):
- `has_table_privilege` is false for `anon` and `authenticated` on all 7 tables for SELECT, INSERT, UPDATE, DELETE, TRUNCATE.
- A Data API request with the `anon` key is refused.
- `/health`, `/fighters`, `/fighter/{name}`, `/historical-scorecard` succeed, and one `/predict` adds exactly one `predictions_log` row (check the table; the API hides insert failures).
- Integrity: row counts equal the LIVE facts; run `b2_reconcile` read-only (needs separate approval, since it connects to production) to compare names, dates and winners with the pinned source; review all 9 prediction logs by hand; review Supabase API logs for writes (**UNVERIFIED** retention).
- Rotate keys if the `anon` or `service_role` key may have been exposed.

Rollback if the application breaks: fix the missing grant or policy, or `ALTER TABLE … DISABLE ROW LEVEL SECURITY` for the affected table only. **Do not restore the `anon`/`authenticated` write grants.**

## 3. Production preflight

Every query below is read-only and needs explicit approval to run. Run them inside `BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; … ROLLBACK;` and save the output with a timestamp.

### 3.1 Server, session and pooler
```sql
SELECT version(), current_setting('server_version_num'), current_database(), current_user;
SELECT name, setting FROM pg_settings WHERE name IN ('default_toast_compression','default_transaction_read_only',
  'lock_timeout','statement_timeout','idle_in_transaction_session_timeout','search_path','shared_preload_libraries',
  'max_connections','TimeZone','DateStyle','extra_float_digits') ORDER BY 1;
SELECT pg_is_in_recovery();
SELECT evtname, evtevent, evtenabled FROM pg_event_trigger ORDER BY 1;
SELECT pubname, schemaname, tablename FROM pg_publication_tables WHERE schemaname = 'public';
SELECT slot_name, slot_type, active FROM pg_replication_slots;
```
| Connection | Use for migration | Reason |
|---|---|---|
| Direct | **Preferred** | One backend for the whole transaction; required for dependable `pg_dump`. |
| Session pooler | Acceptable | One backend per client session. |
| Transaction pooler | **Do not use** | The migration is one transaction and would stay on one backend, but the status checks, dumps and session settings around it would not. |

**UNVERIFIED:** which endpoints are available (including IPv4 reachability of the direct one), pooler limits, and platform timeouts that override `statement_timeout`.

### 3.2 Catalog: constraints, indexes, dependencies
```sql
SELECT conrelid::regclass AS tbl, conname, contype, pg_get_constraintdef(oid), convalidated
FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2;
SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1, 2;
SELECT indexrelid::regclass, indisvalid, indisready FROM pg_index
WHERE indrelid IN ('public.fighters'::regclass, 'public.fights'::regclass);
SELECT tgrelid::regclass, tgname, tgenabled, pg_get_triggerdef(oid) FROM pg_trigger
WHERE NOT tgisinternal AND tgrelid IN ('public.fighters'::regclass, 'public.fights'::regclass);
SELECT schemaname, viewname FROM pg_views WHERE schemaname = 'public'
UNION ALL SELECT schemaname, matviewname FROM pg_matviews WHERE schemaname = 'public';
SELECT pg_describe_object(classid, objid, objsubid) AS dependent, refobjid::regclass AS tbl, refobjsubid, deptype
FROM pg_depend WHERE refclassid = 'pg_class'::regclass
AND refobjid IN ('public.fighters'::regclass, 'public.fights'::regclass) ORDER BY 2, 3, 1;
SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace
AND relname IN ('uq_fights_source_fight_url', 'ix_fighters_source_fighter_url');   -- must return no rows
SELECT table_name, column_name, data_type, udt_name, is_nullable, column_default, ordinal_position
FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 7;
```

Expected from `backend/db/models.py` (**SOURCE**); compare, do not assume:

| Table | Indexes expected | Constraints expected |
|---|---|---|
| `fighters` | primary key, unique `ix_fighters_name` | primary key |
| `fights` | primary key, `uq_fight (r_name, b_name, date)`, `ix_fights_r_name`, `ix_fights_b_name`, `ix_fights_date` | primary key, `uq_fight` |

Foreign keys: `event_fights → events`; `predictions_log → events, event_fights`; `odds_history → event_fights`; `narrative_outcomes → predictions_log`. None references `fighters` or `fights`.

**UNVERIFIED:** all live constraints, indexes, triggers, views and dependencies, and the live type of `latest_features` (the manifest accepts `json` or `jsonb`).

### 3.3 Activity and capacity (immediately before a window)
```sql
SELECT pid, usename, application_name, state, xact_start, left(query, 80) FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() ORDER BY xact_start NULLS LAST;
SELECT l.pid, l.relation::regclass, l.mode, l.granted FROM pg_locks l
WHERE l.relation IN ('public.fighters'::regclass, 'public.fights'::regclass);
SELECT relname, pg_size_pretty(pg_total_relation_size(oid)) FROM pg_class
WHERE relnamespace = 'public'::regnamespace AND relkind = 'r';
```

### 3.4 Readiness criteria — all must be true
- [ ] §2 remediation applied and verified.
- [ ] Server is still major version 17; the minor version is recorded.
- [ ] Legacy columns, types and nullability match the manifest (**LIVE** reports names match; types and nullability are to be recorded).
- [ ] No object already uses a B2 column or index name.
- [ ] No unexplained trigger, event trigger, view or publication touches the two tables.
- [ ] No invalid index; no long-running transaction on either table.
- [ ] The migration role owns both tables.
- [ ] Row counts match the LIVE facts, or the difference is explained.
- [ ] Backup restored and rehearsed (§4).
- [ ] Production gate built and reviewed (§5); H12 recorded.

Migration facts (**SOURCE** and **LOCAL**): 28 nullable columns without defaults (15 on `fights`, 13 on `fighters`), 2 indexes, one transaction, `ACCESS EXCLUSIVE` lock with `lock_timeout 5s`; manifest `b2-additive-1`, SHA-256 up `a638e481…46eb16`, down `bf0db74e…eef45`. Reads of both tables block while the lock is held; schedule a quiet window. **UNVERIFIED:** duration on production.

## 4. Backup and restore (PROPOSED)

### 4.1 Freeze
Pause `migrate_csv.py`, `resolve_outcomes.py`, `seed_scorecard.py` and any odds writer. `/predict` can still insert into `predictions_log`; either stop the API for the window or compare that table only up to the baseline maximum `id`.

### 4.2 Baseline checksums
Run in one read-only repeatable-read transaction. The `SET LOCAL` lines make text output comparable between servers.
```sql
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TimeZone = 'UTC';
SET LOCAL DateStyle = 'ISO, YMD';
SET LOCAL extra_float_digits = 1;

SELECT 'fights' AS tbl, count(*), max(id),
       md5(string_agg(md5(ROW(id, r_name, b_name, date, winner, method, weight_class)::text), '' ORDER BY id))
FROM public.fights;

SELECT 'fighters' AS tbl, count(*), max(id),
       md5(string_agg(md5(ROW(id, name, nickname, weight_class, style, is_active, photo_path, weight_lbs, height_cm,
           reach_cm, wins, losses, draws, age, slpm, str_acc, str_def, td_avg, td_acc, td_def, sub_avg, aura_score,
           chaos_contribution, mirage_meter, composite_score, last_computed_at, latest_features, was_red,
           last_fight_date, last_fight_opp, created_at, updated_at)::text), '' ORDER BY id))
FROM public.fighters;

SELECT 'events' AS tbl, count(*), max(id), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.events t
UNION ALL SELECT 'event_fights', count(*), max(id), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.event_fights t
UNION ALL SELECT 'predictions_log', count(*), max(id), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.predictions_log t
UNION ALL SELECT 'odds_history', count(*), max(id), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.odds_history t
UNION ALL SELECT 'narrative_outcomes', count(*), max(id), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.narrative_outcomes t;
ROLLBACK;
```
`fights` and `fighters` list the legacy columns explicitly, so the same query is valid before and after the migration. An empty table yields a NULL digest; that is expected, not a failure.

### 4.3 Dump
- Use a `pg_dump` of major version 17 or later, over the direct (or session) connection.
- Supply the password through an interactive prompt or a protected password file, never on the command line.
```bash
pg_dump --format=custom --schema=public --file=sciphr_public_<UTC>.dump "<connection without password>"
pg_dump --schema-only --schema=public --file=sciphr_schema_<UTC>.sql "<connection without password>"
sha256sum sciphr_public_<UTC>.dump sciphr_schema_<UTC>.sql
```
- Store outside Git, encrypted, in two places. Record size, SHA-256, `pg_dump` version, server version, time and the §4.2 results in a backup manifest.
- Also confirm the platform's own backups exist and note their retention. **UNVERIFIED:** plan tier, automatic backups, point-in-time recovery.
- Roles and platform schemas are not in a `public`-only dump. Record the §2.2 grants output with the backup.

### 4.4 Prove the restore (required before any write)
1. Start a disposable local PostgreSQL 17 on loopback.
2. Create `sciphr_rehearsal_prodcopy`; create empty `anon`, `authenticated` and any other roles the dump names.
3. `pg_restore --exit-on-error --no-owner --dbname=sciphr_rehearsal_prodcopy <dump>`. The dump's `public` schema may collide with the existing one; resolve that in the disposable database only and record how.
4. Run §4.2. Every count and digest must equal the production baseline.
5. With `SCIPHR_TEST_DATABASE_URL` pointing at the restored copy, run `python -m scripts.b2_schema status`, `up`, `down`, `up`. `status` must report `LEGACY` first. The legacy digests must be unchanged after every step.
6. Compare B1 endpoint responses before and after `up`.
7. Delete the restored database and any unencrypted dump copy.

Do not run the rehearsal harness (`b2_schema_rehearsal`) on the copy: it builds its own synthetic database.

### 4.5 Restoring production
Preferred order: (a) `down` through the production gate if only the B2 objects are at fault; (b) platform point-in-time or snapshot restore; (c) restore the dump into a **new** project or database, verify §4.2, then repoint the backend. Do not restore over the live schema in place. Writes made after the backup are lost by (b) and (c); export newer `predictions_log` rows first.

## 5. Production migration gate (PROPOSED — not implemented)

### 5.1 Why a new mechanism is required (SOURCE)
`scripts/b2_schema.py` refuses Supabase by design: hosted hostnames, non-loopback hosts, database names other than `sciphr_test_*`/`sciphr_rehearsal_*`, and any server that cannot read a local nonce file. **Do not relax these guards.** The gate is a separate program, written and reviewed under its own ticket.

### 5.2 Requirements
- Reads its target only from a dedicated variable (for example `SCIPHR_PRODUCTION_DATABASE_URL`); never from `DATABASE_URL` or `backend/.env`.
- Default action is read-only `status`. A write needs an explicit action plus a typed confirmation of the project reference.
- Requires an approval record naming: commit SHA, manifest version and SQL hashes, action (`up` or `down`), backup manifest SHA-256, restore-rehearsal result, approver, and an expiry time. Refuses on any mismatch.
- Keeps the R2 connection rules: no connect overrides, verification and mutation on the same connection, TLS with certificate verification (`sslmode=verify-full`).
- Reuses `load_sql`, `inspect_state` and `object_fingerprint` unchanged.
- Inside the same transaction, under the exclusive lock: compute the §4.2 legacy digests, run the SQL, recompute them, and commit only if they match and the state is as expected.
- No `--allow-data-loss` path in production. Dropping populated B2 columns needs a separate approval and tool change.
- Never prints connection strings. Writes a timestamped log of states and digests.
- Tested on disposable local PostgreSQL, including every refusal path, and reviewed independently.

### 5.3 H12 approval steps
H12 is "authority to run writes against Supabase (backup first)" (B2-A §12). It is **not** granted by this document. Each step needs its own written approval from the project owner; approval of one does not carry to the next.

| Step | Approval to record | Evidence required first |
|---|---|---|
| H12-0 | Run read-only preflight queries | This plan reviewed |
| H12-1 | Apply S1 security changes | §2.2 output; backup of grants and data |
| H12-2 | Create `sciphr_api` and switch the backend | S1 verified |
| H12-3 | Take the pre-migration dump | Freeze plan |
| H12-4 | Apply `up` once, in a named window | Restore rehearsal passed; gate reviewed; readiness list complete |
| H12-5 | Accept the result | Digests equal; state `APPLIED`; endpoint checks |
| H12-R | Run `down` (only if needed) | Reason; comment capture (§6); backup |

Backfill (B2-3 onward) is **outside** all of the above and needs new approval, including final H1 and H2 decisions. Consumer switching stays under H13.

### 5.4 Window procedure (outline)
Freeze → §3 preflight → §4.2 baseline → dump and verify hash → gate `status` (expect `LEGACY`) → H12-4 → gate `up` → gate `status` (expect `APPLIED`) → §4.2 again → endpoint checks including one logged `/predict` → unfreeze → record.
Abort on any refusal, lock timeout or mismatch. The transaction rolls back by itself; do not retry without finding the cause.

`backend/db/models.py` does not map the new columns, so the application needs no deployment with this migration.

## 6. P3 (nonblocking): comment loss on rollback

- **Limitation:** comments on B2 columns or B2 indexes that someone edits or adds after `up` are not compared by `inspect_state`, `object_fingerprint` or the rehearsal snapshot. `down` drops the column or index and the comment with it, while every check reports success.
- **Basis:** **SOURCE** (none of those queries reads `pg_description`) and **LOCAL**: after editing the comment on `fighters.sex` on 17.12, the state stayed `APPLIED` and `down` succeeded.
- **Impact:** documentation text only; no row data, constraint or access change. The migration's own `B2 additive:` comments are meant to disappear.
- **Handling for now:** before any `down`, save the output below with the backup and compare it with the text in the forward SQL.
```sql
SELECT 'column' AS kind, a.attrelid::regclass::text || '.' || a.attname AS object, col_description(a.attrelid, a.attnum) AS comment
FROM pg_attribute a WHERE a.attrelid IN ('public.fighters'::regclass, 'public.fights'::regclass)
AND a.attnum > 0 AND NOT a.attisdropped AND col_description(a.attrelid, a.attnum) IS NOT NULL
UNION ALL
SELECT 'index', c.oid::regclass::text, obj_description(c.oid, 'pg_class') FROM pg_class c
WHERE c.relname IN ('uq_fights_source_fight_url', 'ix_fighters_source_fighter_url')
AND obj_description(c.oid, 'pg_class') IS NOT NULL
ORDER BY 1, 2;
```

## 7. PostgreSQL 17.6 (live) compared with 17.12 (tested)

**No difference between 17.6 and 17.12 has been verified, and no equivalence has either.** B2-2 ran on 17.12 (EDB Windows build) and 16.2, never on 17.6. Release notes for the intervening minor versions were not reviewed for this document.

| Behaviour the runner depends on | Observed on 17.12 (**LOCAL**) | On live 17.6 | If it differs |
|---|---|---|---|
| `attoptions` | every column holds `{pg_attver=<digits>}` | **UNVERIFIED** whether present at all | Absent is accepted. Any other form is refused. |
| Unset `attstattarget` | `NULL` | **UNVERIFIED** | Refused (`:statistics`) |
| `attstorage` / `attcompression` | type default / empty | **UNVERIFIED** | Refused |
| `pg_depend` rows and `pg_describe_object` text for the 2 indexes | `index <name>`, `deptype a` | **UNVERIFIED** | Post-check refuses |
| `pg_indexes.indexdef` text | equals the manifest | **UNVERIFIED** | Refused (`INDEX_CONFLICT`) |
| Platform | Windows, no preloaded libraries, no event triggers created by the tests | Supabase-managed build; extensions, event triggers and default privileges **UNVERIFIED** | Review §3.1 output |

A refusal inside `up` rolls the transaction back, so these differences are expected to block the migration rather than damage data. That is a design expectation, not a test result.

Check after §3.1, with no writes:
```sql
SELECT a.attrelid::regclass, a.attname, a.attoptions, a.attstattarget, a.attstorage, t.typstorage, a.attcompression
FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
WHERE a.attrelid IN ('public.fighters'::regclass, 'public.fights'::regclass) AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY 1, a.attnum;
```
Existing legacy columns show how this server writes these fields. **Recommended before H12-4:** run the migration suite and rehearsal on a disposable 17.6 server, or on a separately authorized non-production Supabase project, which would also cover platform behaviour.

## 8. Open questions

1. Which role and endpoint does the production `DATABASE_URL` use?
2. Is the Data API needed at all? Has the `anon` or `service_role` key been shared?
3. What backups does the Supabase plan provide?
4. Is there any database consumer outside this repository?
5. What writes `odds_history`?
6. Is a short API outage acceptable for the migration window?
7. Final H1 and H2 decisions (needed before any backfill, not before the schema change).
