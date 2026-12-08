# FTR-01B2-2P — Production Readiness Plan (revision R6)

**Mode:** planning only. Nothing here has been applied to production. Supabase was not contacted and no credentials were read.
**Base checkpoint:** `ftr-01b2-2-additive-schema` @ `3ad00f3c0fd75aaf35e873d6d21f391b25472266` (B2-2 local migration approved; not reopened here).
**R1:** addresses the review of `6025b64` (4 P1, 1 P2): §2 effective access, §3 role cutover, §5 service recovery, §6 target-bound gate, §4 consistent baseline, §7 approvals.
**R2:** addresses the review of `e4e8522` (1 P1, 2 P2): production `down` data guard (§6.3), complete sequence state (§4.4), smoke-test write authorization (§3.6).
**R3:** addresses the review of `038eb7f` (1 P2): every sequence comparison covers the complete canonical record (§4.4), not only `last_value` and `is_called`.
**R4:** addresses the review of `7b58ec5` (1 P2): T6 also verifies what the `predictions_log.id` default actually computes (§3.6, default guard).
**R5:** addresses the review of `3781622` (1 P2): T6 is refused before the request if an insert trigger or rule could change what the insert does (§3.6, insert-behaviour gate).
**R6:** simplifies that gate: no exceptions for custom triggers or rules. If T6 cannot safely run it is skipped and recorded as incomplete.

**Labels**

| Label | Meaning |
|---|---|
| **LIVE** | Reported by the project owner from their own read-only inspection. Not re-checked here. |
| **SOURCE** | Read from the repository. |
| **LOCAL** | Observed on disposable local PostgreSQL with synthetic data. Not evidence about production. |
| **PROPOSED** | Design only. Needs approval. |
| **UNVERIFIED** | Unknown. Must be answered before the step that depends on it. |

## 0. Verdict, verified facts and phase order

**Production is not ready for the B2 migration, and public access is not contained.**

**LIVE:** PostgreSQL 17.6 · 8,231 fights · 2,615 fighters · 9 prediction logs · 0 non-null `fights.method` · the 32 `fighters` and 7 `fights` legacy columns match the manifest · no migration history entries reported · RLS disabled on all 7 public tables · `anon` and `authenticated` hold SELECT, INSERT, UPDATE, DELETE.

Everything else about production in this document is **UNVERIFIED**.

| Phase | Content | Section |
|---|---|---|
| 1 | Read-only production preflight | §2.2, §3.2, §8 |
| 2 | Data API containment, if appropriate | §2.4 |
| 3 | Security permission remediation | §2.5, §3 |
| 4 | Runtime role cutover | §3 |
| 5 | Security verification | §2.6, §3.6 |
| 6 | Backup and restore rehearsal | §4, §5 |
| 7 | Production runner implementation and review | §6 |
| 8 | Schema migration authorization | §6, §7 |
| 9 | Post-migration acceptance | §7 |

In path B (§3.4), phase 3 is split: replacement access is staged, then phase 4, then the revoke.

### What was checked locally for R1
See §11. In short: the SQL and a snapshot-consistent dump/restore were exercised on PostgreSQL 17.12 with synthetic data. **Restore of production is not proven.**

## 1. Application database access (SOURCE)

- No end-user authentication; every API endpoint is public.
- No Supabase client library, URL or key was found in tracked frontend source. Git history, other repositories and deployed bundles were not searched.
- The backend connects with SQLAlchemy and psycopg2 using `DATABASE_URL`.
- **UNVERIFIED:** the deployed role, its ownership, memberships and attributes, and whether the connection is direct, session-pooled or transaction-pooled.

| Caller | `fighters` | `fights` | `odds_history` | `predictions_log` | `events`, `event_fights`, `narrative_outcomes` |
|---|---|---|---|---|---|
| API runtime (`main.py`, `intelligence/`, `fighter_profile/`, `src/`) | SELECT | SELECT | SELECT | SELECT, INSERT | none |
| `scripts/resolve_outcomes.py` | — | — | — | SELECT, UPDATE | none |
| `scripts/seed_scorecard.py` | — | SELECT | — | SELECT, INSERT | none |
| `scripts/migrate_csv.py` | DDL, INSERT, UPDATE | DDL, INSERT | DDL | DDL | DDL |
| `scripts/b2_reconcile.py` | SELECT | SELECT | — | — | — |

**Failures the API hides** — these decide how smoke tests must be written:
- `/health` runs `SELECT 1` only. It proves a connection, not any table privilege.
- `intelligence/orchestrator.py` `_safe_compute` turns any module exception into a missing result and a log line. A denied `odds_history` query still gives HTTP 200.
- `/predict` catches a failed `predictions_log` insert, logs `predictions_log_insert_failed`, and returns HTTP 200.
- `value_bet` and `sharp_money` query `odds_history` only when the request carries a `fight_id`.
- `golden_feature_calculator` runs `SELECT * FROM fighters`, so column-level grants would need a code change.
- `value_bet.py` mentions `scripts/fetch_odds.py`, which is not in the repository. **UNVERIFIED:** what writes `odds_history`.

## 2. Effective public access (PROPOSED)

### 2.1 Why direct table grants are not enough
Access can also arrive through inherited or `SET ROLE`-able roles, `PUBLIC`, column grants, sequences, views that run with their owner's rights, executable (especially `SECURITY DEFINER`) functions, grants made by a different grantor, and default ACLs of any role that creates objects. Disabled RLS and direct grants (**LIVE**) are the known part; the rest is **UNVERIFIED**.

### 2.2 Inventory (read-only)
Run in `BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; … ROLLBACK;` and keep the output: it is also the rollback record for §2.5.

```sql
-- I1. Roles that anon, authenticated and the API's authenticator can use (inherited or by SET ROLE).
SELECT p.rolname AS starting_role, r.rolname AS reachable_role, pg_has_role(p.oid, r.oid, 'USAGE') AS inherited,
       r.rolsuper, r.rolbypassrls, r.rolcreaterole
FROM pg_roles p JOIN pg_roles r ON pg_has_role(p.oid, r.oid, 'MEMBER')
WHERE p.rolname IN ('anon', 'authenticated', 'authenticator') ORDER BY 1, 2;

SELECT pg_get_userbyid(m.roleid) AS granted_role, pg_get_userbyid(m.member) AS member,
       pg_get_userbyid(m.grantor) AS grantor, m.admin_option, m.inherit_option, m.set_option
FROM pg_auth_members m ORDER BY 1, 2;

-- I2. Effective schema rights.
SELECT r.rolname, n.nspname, has_schema_privilege(r.oid, n.oid, 'USAGE') AS usage,
       has_schema_privilege(r.oid, n.oid, 'CREATE') AS creates
FROM pg_roles r CROSS JOIN pg_namespace n
WHERE EXISTS (SELECT 1 FROM pg_roles p WHERE p.rolname IN ('anon', 'authenticated') AND pg_has_role(p.oid, r.oid, 'MEMBER'))
  AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
  AND has_schema_privilege(r.oid, n.oid, 'USAGE, CREATE') ORDER BY 1, 2;

-- I3. Effective table, view, materialized view, foreign table and column rights, including via PUBLIC.
SELECT r.rolname, c.oid::regclass AS relation, c.relkind, pg_get_userbyid(c.relowner) AS owner, c.relrowsecurity,
       c.reloptions, p.priv, has_table_privilege(r.oid, c.oid, p.priv) AS whole_table
FROM pg_roles r
CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE'), ('REFERENCES'), ('TRIGGER')) AS p(priv)
WHERE EXISTS (SELECT 1 FROM pg_roles s WHERE s.rolname IN ('anon', 'authenticated') AND pg_has_role(s.oid, r.oid, 'MEMBER'))
  AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND has_schema_privilege(r.oid, n.oid, 'USAGE')
  AND (has_table_privilege(r.oid, c.oid, p.priv)
       OR CASE WHEN p.priv IN ('SELECT', 'INSERT', 'UPDATE', 'REFERENCES')
               THEN has_any_column_privilege(r.oid, c.oid, p.priv) ELSE false END)
ORDER BY 1, 2, 7;

-- I4. Effective sequence rights.
SELECT r.rolname, c.oid::regclass AS sequence
FROM pg_roles r CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE EXISTS (SELECT 1 FROM pg_roles s WHERE s.rolname IN ('anon', 'authenticated') AND pg_has_role(s.oid, r.oid, 'MEMBER'))
  AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
  AND CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(r.oid, c.oid, 'USAGE, SELECT, UPDATE') ELSE false END
ORDER BY 1, 2;

-- I5. Executable routines (SECURITY DEFINER first).
SELECT r.rolname, p.oid::regprocedure AS routine, p.prosecdef AS security_definer,
       pg_get_userbyid(p.proowner) AS owner, p.proconfig,
       EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e') AS from_extension
FROM pg_roles r CROSS JOIN pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE EXISTS (SELECT 1 FROM pg_roles s WHERE s.rolname IN ('anon', 'authenticated') AND pg_has_role(s.oid, r.oid, 'MEMBER'))
  AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
  AND has_schema_privilege(r.oid, n.oid, 'USAGE') AND has_function_privilege(r.oid, p.oid, 'EXECUTE')
ORDER BY 3 DESC, 1, 2;

-- I6. Raw ACL entries with their grantor (a REVOKE by one grantor does not remove another grantor's grant).
SELECT 'relation' AS kind, c.oid::regclass::text AS object, pg_get_userbyid(a.grantor) AS grantor,
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee, a.privilege_type, a.is_grantable
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(c.relacl) a
WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
UNION ALL
SELECT 'column', c.oid::regclass::text || '.' || t.attname, pg_get_userbyid(a.grantor),
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END, a.privilege_type, a.is_grantable
FROM pg_attribute t JOIN pg_class c ON c.oid = t.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(t.attacl) a
WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
UNION ALL
SELECT 'schema', n.nspname, pg_get_userbyid(a.grantor),
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END, a.privilege_type, a.is_grantable
FROM pg_namespace n, aclexplode(n.nspacl) a WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
UNION ALL
SELECT 'routine', p.oid::regprocedure::text, pg_get_userbyid(a.grantor),
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END, a.privilege_type, a.is_grantable
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace, aclexplode(p.proacl) a
WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
ORDER BY 1, 2, 4, 5;

-- I7. Default ACLs: global (schema "-") and per schema, for every creator.
SELECT pg_get_userbyid(d.defaclrole) AS creator,
       CASE WHEN d.defaclnamespace = 0 THEN '-' ELSE d.defaclnamespace::regnamespace::text END AS schema,
       d.defaclobjtype, d.defaclacl
FROM pg_default_acl d ORDER BY 1, 2, 3;

-- I8. Every role able to create objects, whether or not it has a default ACL entry.
SELECT r.rolname, n.nspname FROM pg_roles r CROSS JOIN pg_namespace n
WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND has_schema_privilege(r.oid, n.oid, 'CREATE')
ORDER BY 1, 2;

-- I9. Views and routines to read by hand; policies; publications.
SELECT schemaname, viewname AS name, definition FROM pg_views WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
UNION ALL SELECT schemaname, matviewname, definition FROM pg_matviews ORDER BY 1, 2;
SELECT p.oid::regprocedure, p.prosecdef, pg_get_functiondef(p.oid) FROM pg_proc p
WHERE p.pronamespace = 'public'::regnamespace AND p.prokind IN ('f', 'p') ORDER BY p.oid::regprocedure::text;
SELECT * FROM pg_policies ORDER BY schemaname, tablename, policyname;
SELECT pubname, schemaname, tablename FROM pg_publication_tables ORDER BY 1, 2, 3;
```

Outside SQL (**UNVERIFIED**, check in the dashboard): which schemas the Data API exposes, GraphQL, Realtime, Storage policies, Edge Functions, network restrictions, and who holds the `anon`, `service_role` and database credentials.

### 2.3 Resolution register — containment is not declared without it
One row per path found by I1–I9 and the dashboard checks:

| Path | Role(s) | Resolution: revoke / remove membership / alter owner or view / **accept with reason** | Approver | Verified by (query, date) |
|---|---|---|---|---|

**Containment is declared only when every row is resolved and verified.** A `SECURITY DEFINER` routine or an owner-rights view reachable by a public role is an open path until read and decided, even if all table grants are gone. Extension-owned routines may be accepted as a group, with the extension named.

### 2.4 Data API containment (phase 2; separate approval)
If, and only if, nothing legitimate uses the Data API, disable it (or remove application schemas from its exposed list). **Nothing disables it automatically.**
Check for external consumers first: API request logs over an agreed period (by key, path, IP, user agent); the owner's list of apps, scripts, notebooks, BI tools, automations and Edge Functions; deployed frontend bundles and Git history for the project URL or keys. **UNVERIFIED:** log retention; a short retention window cannot prove absence of rare consumers.
Rollback: re-enable. Limits: this does not affect direct database connections, and it does not replace §2.5. **UNVERIFIED:** whether GraphQL, Realtime and Storage are affected.

### 2.5 Revoke (phase 3; run only through path A or B in §3)
Baseline statement set. It must be **extended from the register** before approval.
```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
-- A table-level REVOKE also revokes the matching column privileges of the named roles.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated, PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated, PUBLIC;
ALTER TABLE public.fighters           ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.fights             ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.events             ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.event_fights       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.predictions_log    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.odds_history       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.narrative_outcomes ENABLE ROW LEVEL SECURITY;
-- Repeat for EVERY creating role found by I7/I8 ("postgres" is a placeholder).
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON TABLES FROM anon, authenticated, PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon, authenticated, PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM anon, authenticated;
-- PUBLIC's built-in EXECUTE on new functions is global; a per-schema REVOKE cannot remove it.
ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
COMMIT;
```
Added per register entry, never blanket: `REVOKE role FROM anon|authenticated`; `REVOKE EXECUTE ON FUNCTION … FROM PUBLIC, anon, authenticated`; revokes in other exposed schemas; global default ACL grants shown by I7; view changes (`security_invoker`) or removal; revokes issued as the other grantor.
`FORCE ROW LEVEL SECURITY` is not used. RLS does not restrict TRUNCATE, so the revokes are required. The global function default affects every future function of that role, in all schemas; confirm that is acceptable.

### 2.6 Verification (phase 5)
Re-run I1–I8: no row may remain for a public role unless the register accepts it. With the `anon` key against the Data API (if still enabled), attempt **reads only**: they must be refused. Do not attempt writes, TRUNCATE or RPC calls in production, because one that is wrongly allowed would take effect; prove those denials with `has_table_privilege`/`has_function_privilege` (I3–I5) here and by actual attempts on the restored copy (§5.4). Create nothing in production to test default ACLs; test those on the restored copy (§5.4). Review Supabase logs and all 9 prediction logs for unexplained writes; compare data with the pinned source (`b2_reconcile`, read-only, separately approved). Rotate keys if exposure is possible (separately approved).

## 3. Backend role cutover (PROPOSED)

### 3.1 Facts to establish (phase 1)
1. Read the **deployed** `DATABASE_URL` configuration in the hosting dashboard: role name, host, port, pooler mode. Record no password.
2. Connect with exactly that configuration and run §3.2.
3. Confirm no other service or job uses the same role.

**UNVERIFIED:** pooler username format, custom-role login through the pooler, direct-connection reachability from the host.

### 3.2 Checks, run as the deployed role (read-only)
```sql
SELECT current_user, session_user, inet_server_port();
SELECT rolsuper, rolbypassrls, rolinherit, rolcanlogin, rolconfig FROM pg_roles WHERE rolname = current_user;
SELECT r.rolname FROM pg_roles r WHERE pg_has_role(current_user, r.oid, 'MEMBER') ORDER BY 1;

-- Which required privileges would SURVIVE the revoke (owner, superuser, or a grant to a role other than anon/authenticated/PUBLIC)?
WITH req(obj, priv) AS (VALUES
  ('public.fighters', 'SELECT'), ('public.fights', 'SELECT'), ('public.odds_history', 'SELECT'),
  ('public.predictions_log', 'SELECT'), ('public.predictions_log', 'INSERT'),
  (pg_get_serial_sequence('public.predictions_log', 'id'), 'USAGE'))
SELECT req.obj, req.priv,
  CASE WHEN req.priv = 'USAGE' THEN has_sequence_privilege(req.obj, 'USAGE')
       ELSE has_table_privilege(req.obj, req.priv) END AS has_now,
  (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)
  OR pg_has_role(current_user, c.relowner, 'USAGE')
  OR EXISTS (SELECT 1 FROM aclexplode(c.relacl) a
             WHERE a.privilege_type = req.priv
               AND CASE WHEN a.grantee = 0 THEN false
                        WHEN pg_get_userbyid(a.grantee) IN ('anon', 'authenticated') THEN false
                        ELSE pg_has_role(current_user, a.grantee, 'USAGE') END) AS survives_revoke
FROM req JOIN pg_class c ON c.oid = req.obj::regclass ORDER BY 1, 2;

SELECT has_schema_privilege('public', 'USAGE') AS schema_usage;

-- Is the role subject to RLS once it is enabled?
SELECT c.relname,
  NOT (r.rolsuper OR r.rolbypassrls OR (pg_has_role(current_user, c.relowner, 'USAGE') AND NOT c.relforcerowsecurity)) AS subject_to_rls
FROM pg_class c CROSS JOIN pg_roles r
WHERE r.rolname = current_user AND c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' ORDER BY 1;
```
Notes: `BYPASSRLS` skips policies but **not** grants, so a `BYPASSRLS` role can still lose access. `BYPASSRLS` and superuser are not inherited through membership. `public` schema USAGE that arrives only through `PUBLIC` is not touched by §2.5 but must stay.

### 3.3 Path A — the existing role keeps access
**Entry:** every row `survives_revoke = true`; schema USAGE true; no required table `subject_to_rls = true`; no required privilege depends on membership in `anon`/`authenticated`.
1. Rehearse §2.5 on a local database reproducing the I1–I8 results; run §3.2 and the §3.6 tests there.
2. In an approved window, run §2.5 plus register statements in one transaction.
3. Re-run §3.2 (all still true), then T1–T5 and T7. T6 only under its own approval.

Moving to a least-privilege role later is optional here and uses path B steps 1–3.

### 3.4 Path B — the existing role would lose access
**Entry:** any condition of path A fails. Preparation is additive and happens **before** the revoke.
If the only failing condition is `subject_to_rls` (grants survive), an alternative is to stage the same policies for the **existing** role, with no `DATABASE_URL` change; verify them the same way before the revoke. Without a policy such a role gets **zero rows and no error** (**LOCAL**).

1. **Stage the replacement** (own approval). Password set out of band, never in source or chat.
```sql
BEGIN;
CREATE ROLE sciphr_api LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
GRANT USAGE ON SCHEMA public TO sciphr_api;
GRANT SELECT ON public.fighters, public.fights, public.odds_history TO sciphr_api;
GRANT SELECT, INSERT ON public.predictions_log TO sciphr_api;
GRANT USAGE ON SEQUENCE public.predictions_log_id_seq TO sciphr_api;   -- use the name from §3.2
CREATE POLICY api_read ON public.fighters        FOR SELECT TO sciphr_api USING (true);
CREATE POLICY api_read ON public.fights          FOR SELECT TO sciphr_api USING (true);
CREATE POLICY api_read ON public.odds_history    FOR SELECT TO sciphr_api USING (true);
CREATE POLICY api_read ON public.predictions_log FOR SELECT TO sciphr_api USING (true);
CREATE POLICY api_log  ON public.predictions_log FOR INSERT TO sciphr_api WITH CHECK (true);
COMMIT;
```
Policies are inert until RLS is enabled and depend on no column.

2. **Verify the new role** with its real connection string and pooler mode: §3.2 shows `has_now` and `survives_revoke` true.
3. **Cut over** (phase 4, own approval): change `DATABASE_URL`, restart, run T1–T5 (T6 only under its own approval). The old credential stays unchanged.
4. **Revoke** (phase 3, own approval): run §2.5, then T1–T5 and T7 again (a further T6 needs a further approval). Policies now apply to `sciphr_api`.

Maintenance scripts use a separate owner credential that is not deployed with the API.

*Atomic alternative:* if a window with the API stopped is preferred, run step 1 and §2.5 in one transaction, change `DATABASE_URL`, then start. This shortens exposure but tests the new role only after the revoke.

If public access must be cut before path B is ready, phase 2 (§2.4) is the independent measure.

### 3.5 Abort and rollback
| Trigger | Action |
|---|---|
| §3.1 role cannot be identified, or §3.2 differs between the dashboard configuration and what was tested | Abort before any write |
| Any statement fails or hits `lock_timeout` | The transaction rolls back; do not retry without the cause |
| Path B step 2 fails | Do not cut over; drop the staged policies, grants and role (own approval) |
| T6 fails, or its outcome is unclear | **Do not send a second request** under the same approval. Check the table and logs, then seek a new approval |
| Smoke test fails after cutover, **before** the revoke | Restore the previous `DATABASE_URL`, restart, re-test |
| Smoke test fails **after** the revoke | The previous role may no longer work: do not assume switching back helps. Fix the missing grant or policy for the runtime role; if needed `DISABLE ROW LEVEL SECURITY` on the affected table only, or grant the missing privilege to the previous role from the §2.2 record, then switch back |

Never restore write access for `anon`, `authenticated` or `PUBLIC`. Keep the old credential until phase 5 passes.

### 3.6 Smoke tests (against the deployed runtime role)

| # | Kind | Test | Passes only if |
|---|---|---|---|
| T1 | read-only | Application restart | Logs show `db_connected`, `model_loaded`, `orchestrator_ready`; no permission or RLS error |
| T2 | read-only | Fighter reads (`GET`) | `GET /fighters` returns the expected count (not empty); a known fighter's profile shows stored values |
| T3 | read-only | Fight reads (`GET`) | `GET /fighter/{name}/history` returns known bouts. RLS without a policy returns **zero rows, not an error** |
| T4 | read-only | Odds access, **direct SQL only** | Below. **No `/predict` request and no HTTP endpoint** |
| T5 | read-only | Historical scorecard (`GET`) | `GET /historical-scorecard` `total` equals the owner's `count(*)` |
| T6 | **production write** | One authorized `/predict` | Below |
| T7 | read-only | Public denial | §2.6 |

**T4.** Connect with the deployed runtime configuration. Pick `:fid`, preferably a `fight_id` that has rows (`SELECT fight_id, count(*) FROM public.odds_history GROUP BY 1 ORDER BY 2 DESC LIMIT 5;`, run as the owner and as the runtime role). The two data queries are the ones in `value_bet.py` and `sharp_money.py` (**SOURCE**):
```sql
BEGIN TRANSACTION READ ONLY;
SELECT current_user, has_table_privilege('public.odds_history', 'SELECT') AS can_select,
       row_security_active('public.odds_history') AS rls_applies;
SELECT policyname, roles, cmd, qual FROM pg_policies WHERE schemaname = 'public' AND tablename = 'odds_history';
SELECT count(*) AS visible_rows FROM public.odds_history;
SELECT fighter_name, american_odds, implied_probability, is_opening_line, recorded_at
FROM public.odds_history WHERE fight_id = :fid ORDER BY recorded_at DESC;
SELECT fighter_name, implied_probability, is_opening_line, recorded_at
FROM public.odds_history WHERE fight_id = :fid ORDER BY recorded_at ASC;
ROLLBACK;
```
Passes only if there is no error, `can_select` is true, `visible_rows` equals the owner's count, and the rows for `:fid` equal the owner's. If the table is empty, row visibility cannot be proven: record that, and require `rls_applies = false` or a matching `SELECT` policy.

**Default guard (read-only).** The sequence record shows that the `id` default *depends on* the sequence, not what it *computes*: `nextval(seq) + 1000` leaves every property and dependency unchanged and produces a different id (**LOCAL**).
```sql
BEGIN TRANSACTION READ ONLY;
SET LOCAL search_path = pg_catalog;          -- pg_get_expr then schema-qualifies anything outside pg_catalog
SET LOCAL quote_all_identifiers = off;
SELECT pg_get_expr(d.adbin, d.adrelid) AS default_expression,
       to_regclass('public.predictions_log_id_seq')::oid AS sequence_oid,
       format_type(a.atttypid, a.atttypmod) AS column_type, a.attidentity, a.attgenerated,
       coalesce(
         pg_get_expr(d.adbin, d.adrelid) = 'nextval(''public.predictions_log_id_seq''::regclass)'
         AND a.atttypid = 'pg_catalog.int8'::regtype AND a.attidentity = '' AND a.attgenerated = ''
         AND (SELECT count(*) = 1 AND bool_and(p.refobjid = to_regclass('public.predictions_log_id_seq'))
              FROM pg_depend p
              WHERE p.classid = 'pg_attrdef'::regclass AND p.objid = d.oid
                AND p.refclassid = 'pg_class'::regclass AND p.deptype = 'n'),
         false) AS direct_nextval
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE n.nspname = 'public' AND c.relname = 'predictions_log' AND a.attname = 'id' AND NOT a.attisdropped;
ROLLBACK;
```
- The comparison is **whole-string equality** with the one intended expression, `nextval('public.predictions_log_id_seq'::regclass)`, under the fixed settings above. No substring or pattern matching.
- That constant is the standard. **A captured baseline never defines what is safe:** an unsafe default already present at baseline fails here and cannot be approved. The approved record then adds that nothing changed since approval.
- The dependency condition ties the expression to the OID of `public.predictions_log_id_seq`, so a same-named sequence in another schema does not pass. `sequence_oid` detects a drop-and-recreate within one database; OIDs differ between a database and its restored copy.
- Anything else fails: arithmetic, wrapper functions, casts, `CASE`, another function or sequence, no default, an identity or generated column. If production legitimately differs (for example an identity column), T6 stops and the procedure is revised and reviewed first.
- **The default guard alone is not enough:** insert triggers and rules can change or redirect the insert while it passes. The insert-behaviour gate below is also required.

This check concerns only the T6 smoke test. The B2 migration SQL does not touch `predictions_log`.

**Insert-behaviour gate (read-only).** A `BEFORE INSERT` trigger can change the id, and an `ON INSERT DO INSTEAD` rule can persist no row and write elsewhere, with the default guard still passing (**LOCAL**). Run this **over a connection using exactly the deployed runtime configuration**, because `session_replication_role` decides which objects fire:
```sql
BEGIN TRANSACTION READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL quote_all_identifiers = off;
WITH target AS (
  SELECT c.oid, c.relkind, c.relispartition, c.relowner,
         EXISTS (SELECT 1 FROM pg_inherits h WHERE h.inhparent = c.oid) AS has_children
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'public' AND c.relname = 'predictions_log'
), items AS (
  SELECT 'table' AS kind, t.oid AS object_oid, 'public.predictions_log' AS name, NULL::text AS enabled,
         NULL::text AS timing, NULL::text AS level, false AS builtin_fk_check,
         format('relkind=%s partition=%s children=%s owner=%s', t.relkind, t.relispartition, t.has_children,
                pg_get_userbyid(t.relowner)) AS definition,
         NULL::oid AS function_oid, NULL::text AS function_identity, NULL::text AS function_owner,
         NULL::boolean AS security_definer, NULL::text AS function_settings, NULL::text AS function_language,
         NULL::text AS function_acl, NULL::text AS function_definition
  FROM target t
  UNION ALL
  SELECT 'trigger', g.oid, g.tgname::text, g.tgenabled::text,
         CASE WHEN g.tgtype & 64 <> 0 THEN 'INSTEAD OF' WHEN g.tgtype & 2 <> 0 THEN 'BEFORE' ELSE 'AFTER' END,
         CASE WHEN g.tgtype & 1 <> 0 THEN 'ROW' ELSE 'STATEMENT' END,
         coalesce(g.tgisinternal AND fn.nspname = 'pg_catalog' AND f.proname = 'RI_FKey_check_ins'
                  AND k.contype = 'f' AND k.conrelid = g.tgrelid, false),
         format('internal=%s %s', g.tgisinternal, pg_get_triggerdef(g.oid)),
         f.oid, f.oid::regprocedure::text, pg_get_userbyid(f.proowner)::text, f.prosecdef, f.proconfig::text,
         l.lanname::text, f.proacl::text, pg_get_functiondef(f.oid)
  FROM target t
  JOIN pg_trigger g ON g.tgrelid = t.oid AND g.tgtype & 4 <> 0              -- INSERT triggers only
  JOIN pg_proc f ON f.oid = g.tgfoid
  JOIN pg_namespace fn ON fn.oid = f.pronamespace
  JOIN pg_language l ON l.oid = f.prolang
  LEFT JOIN pg_constraint k ON k.oid = g.tgconstraint
  UNION ALL
  SELECT 'rule', r.oid, r.rulename::text, r.ev_enabled::text,
         CASE WHEN r.is_instead THEN 'INSTEAD' ELSE 'ALSO' END, 'STATEMENT', false, pg_get_ruledef(r.oid),
         NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL
  FROM target t
  JOIN pg_rewrite r ON r.ev_class = t.oid AND r.ev_type = '3'                -- INSERT rules only
), judged AS (
  SELECT i.*, current_setting('session_replication_role') AS replication_role,
         i.kind <> 'table' AND (i.enabled = 'A'
           OR (i.enabled = 'O' AND current_setting('session_replication_role') <> 'replica')
           OR (i.enabled = 'R' AND current_setting('session_replication_role') = 'replica')) AS fires
  FROM items i
)
SELECT j.*,
       (j.fires AND NOT j.builtin_fk_check) AS blocking,
       count(*) FILTER (WHERE j.fires AND NOT j.builtin_fk_check) OVER () AS blocking_count,
       (j.replication_role = 'origin'
        AND count(*) FILTER (WHERE j.kind = 'table' AND j.definition LIKE 'relkind=r partition=f children=f %') OVER () = 1
        AND count(*) FILTER (WHERE j.fires AND NOT j.builtin_fk_check) OVER () = 0) AS gate_clean,
       md5(string_agg(md5(ROW(j.*)::text), '') OVER (ORDER BY j.kind, j.name
             ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)) AS fingerprint
FROM judged j
ORDER BY j.kind, j.name;
ROLLBACK;
```
How to read it:
- Every row carries `gate_clean`, `blocking_count`, `replication_role` and the `fingerprint` of the whole inventory. **No rows, an error, or no `table` row: stop.**
- `fires` follows PostgreSQL: enabled `A` always; `O` unless the mode is `replica`; `R` only in `replica`; `D` never. Disabled objects are listed (so a later change alters the fingerprint) but do not block. Update, delete and truncate objects are not listed.
- The only tolerated internal trigger is the built-in foreign-key insert check of a constraint on this table (`predictions_log` has two foreign keys, **SOURCE**). Any other internal trigger blocks.
- The table must be ordinary and nonpartitioned (not itself a partition) with no child tables, and the mode must be `origin`. Also review `SELECT * FROM pg_db_role_setting` for the runtime role and database, and the deployed connection options.

**Policy — fail closed, no exceptions.** T6 may run only with `gate_clean = true`, which requires all of:
- an ordinary, nonpartitioned table with no child tables;
- `session_replication_role = origin`;
- no firing insert trigger or rewrite rule other than PostgreSQL's built-in foreign-key insert checks, identified as above.

Anything else refuses T6. No review or approval overrides this, whatever the object does. Never drop or disable a production object to make it pass.

**If T6 cannot safely run** (this gate, the sequence preconditions, the default guard or any other precondition fails or cannot be verified): **skip it**, send no request, and record `T6 SKIPPED — prediction write path not validated` with the reason. A skip is not a pass: that validation stays **incomplete** wherever T6 is listed, and the approver of the step concerned sees it as such. A skip does not by itself block the read-only checks or other read-only work.

**Before approving H12-5a:** capture the complete output with `gate_clean = true` and attach it, with its fingerprint, to that one request's approval.

**Immediately before each `POST /predict`:** re-run the gate and the sequence record and default guard. Require `gate_clean = true` and the same fingerprint. **Any difference or unverifiable result: do not send the request. No automatic retries.** Run the gate again after the request; a changed fingerprint makes the T6 result untrusted.

**Limits.** The window must exclude other DDL, function changes and writers: the check and the request are separate, so a change made between them is not prevented (the post-request run only detects one that is still there). Defaults of other columns, check constraints, index expressions and RLS policies can also run code during an insert; this gate does not inspect them (see §5.1 and I9).

**T6 — one request, one approval, one row.** `/predict` is the only endpoint that writes to the database (**SOURCE**; `/predict/simple` does not log).
1. Preconditions: explicit approval for this one request; **no other client can reach `/predict`** (use a non-publicly-routed instance of the same build and runtime configuration, or blocked ingress; **UNVERIFIED** how the host provides this); no other writer. Without this, "exactly one row" cannot be shown.
2. Run the canonical sequence record (§4.2) and record `count(*)` and `max(id)`. For `public.predictions_log_id_seq` **all** of these must hold:
   - `seqincrement = 1` and `seqcache = 1`;
   - `owner` is the expected owning role;
   - `owned_by` and `used_by_default` are both exactly `public.predictions_log.id`;
   - the **whole row** equals the approved record: the §4.4 baseline during phases 8–9, or, for an earlier T6, the record captured and approved with that request's H12-5a.

2a. Run the **default guard** below, immediately before the request. It must return exactly one row with `direct_nextval = true`, and `default_expression` and `sequence_oid` equal to the approved record.

   **If any condition in step 2 or 2a fails, or either query cannot be run: STOP before `POST /predict`.** Only when all hold is the expected id `last_value + 1` if `is_called`, else `last_value`.
3. Send exactly one `POST /predict` **with a `fight_id`**. No automatic retries.
4. Passes only if, as the owner: the count rose by exactly one; the new row has the expected generated id and the requested fighters; the canonical record is unchanged except that this sequence's `last_value`/`is_called` moved by exactly that one value.
5. Logs for the request contain none of: `predictions_log_insert_failed`, `Intelligence module 'value_bet' failed`, `Intelligence module 'sharp_money' failed`, `context build failed`.
6. Record the row id and the decision to keep it or delete it.

The same request exercises the `value_bet` and `sharp_money` paths: with a `fight_id` and a built fighter context they run their queries (**SOURCE**). **The response cannot show a failure:** both fall back to neutral results, and a failed insert still returns HTTP 200. Absence of the log messages is the available evidence; there is no success log line. **UNVERIFIED:** whether statement logging can give positive evidence.

`/health` and an HTTP 200 prove none of T2–T6. A failed insert may still consume a sequence value. The row appears in the public scorecard; deleting it is a separate approved write by the owner (the API role cannot delete), and the sequence does not go back.

## 4. Consistent baseline and backup (PROPOSED)

### 4.1 Write freeze (preferred, defined)
From the baseline until the migration commits or is abandoned:
- API suspended (or otherwise unable to insert), `migrate_csv.py`, `resolve_outcomes.py`, `seed_scorecard.py` and any odds writer stopped;
- no manual or dashboard edits; public access already contained (phases 2–5);
- confirmed with `pg_stat_activity`: no other client transaction writing, and **runtime and maintenance sessions closed**, not merely idle (writers drained). Keep them drained until unfreeze.
- no client may call `nextval` or `setval`. Neither the exported snapshot nor table locks stop a sequence from advancing (§4.4).
- **The only planned write exception is T6** (§3.6), under its own approval, after the post-migration comparisons and before public traffic resumes.

Suspending the API is a configuration change needing approval. `max(id)` is **not** a freeze: a transaction can obtain a lower `id` and commit later, and updates and deletes do not move it.

If the freeze is broken, or any §4.4 comparison differs, discard the baseline and dump and start again.

### 4.2 One snapshot for checksums and dump
Even under a freeze, use one exported snapshot so correspondence does not depend on the freeze. Needs a direct or session connection, not the transaction pooler. The role must own the tables or bypass RLS.

Session A, kept open until the dump finishes:
```sql
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT pg_export_snapshot();
```
Then, still in session A:
```sql
SET LOCAL row_security = off;          -- errors instead of silently returning filtered rows
SET LOCAL TimeZone = 'UTC';
SET LOCAL DateStyle = 'ISO, YMD';
SET LOCAL extra_float_digits = 1;

SELECT 'fights' AS tbl, count(*), md5(string_agg(md5(ROW(id, r_name, b_name, date, winner, method, weight_class)::text), '' ORDER BY id))
FROM public.fights;

SELECT 'fighters' AS tbl, count(*),
       md5(string_agg(md5(ROW(id, name, nickname, weight_class, style, is_active, photo_path, weight_lbs, height_cm,
           reach_cm, wins, losses, draws, age, slpm, str_acc, str_def, td_avg, td_acc, td_def, sub_avg, aura_score,
           chaos_contribution, mirage_meter, composite_score, last_computed_at, latest_features, was_red,
           last_fight_date, last_fight_opp, created_at, updated_at)::text), '' ORDER BY id))
FROM public.fighters;

SELECT 'events' AS tbl, count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.events t
UNION ALL SELECT 'event_fights', count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.event_fights t
UNION ALL SELECT 'predictions_log', count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.predictions_log t
UNION ALL SELECT 'odds_history', count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.odds_history t
UNION ALL SELECT 'narrative_outcomes', count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.narrative_outcomes t;

-- Canonical sequence record (see 4.4). NOT transactional and NOT part of the snapshot.
-- "state" must name every inventoried sequence; names come from the inventory, already quoted by format('%I.%I').
WITH state(sequence, last_value, is_called) AS (
  SELECT 'public.event_fights_id_seq', last_value, is_called FROM public.event_fights_id_seq
  UNION ALL SELECT 'public.events_id_seq', last_value, is_called FROM public.events_id_seq
  UNION ALL SELECT 'public.fighters_id_seq', last_value, is_called FROM public.fighters_id_seq
  UNION ALL SELECT 'public.fights_id_seq', last_value, is_called FROM public.fights_id_seq
  UNION ALL SELECT 'public.narrative_outcomes_id_seq', last_value, is_called FROM public.narrative_outcomes_id_seq
  UNION ALL SELECT 'public.odds_history_id_seq', last_value, is_called FROM public.odds_history_id_seq
  UNION ALL SELECT 'public.predictions_log_id_seq', last_value, is_called FROM public.predictions_log_id_seq
), inventory AS (
  SELECT format('%I.%I', n.nspname, c.relname) AS sequence,
         pg_get_userbyid(c.relowner) AS owner,
         (SELECT string_agg(format('%I.%I.%I', tn.nspname, t.relname, a.attname), ',' ORDER BY 1)
            FROM pg_depend d JOIN pg_class t ON t.oid = d.refobjid JOIN pg_namespace tn ON tn.oid = t.relnamespace
            JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
           WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.refclassid = 'pg_class'::regclass
             AND d.deptype IN ('a', 'i')) AS owned_by,
         (SELECT string_agg(format('%I.%I.%I', tn.nspname, t.relname, a.attname), ','
                            ORDER BY format('%I.%I.%I', tn.nspname, t.relname, a.attname))
            FROM pg_depend d JOIN pg_attrdef f ON f.oid = d.objid
            JOIN pg_class t ON t.oid = f.adrelid JOIN pg_namespace tn ON tn.oid = t.relnamespace
            JOIN pg_attribute a ON a.attrelid = f.adrelid AND a.attnum = f.adnum
           WHERE d.classid = 'pg_attrdef'::regclass AND d.refclassid = 'pg_class'::regclass AND d.refobjid = c.oid)
           AS used_by_default,
         format_type(q.seqtypid, NULL) AS data_type,
         q.seqstart, q.seqincrement, q.seqmin, q.seqmax, q.seqcache, q.seqcycle,
         has_sequence_privilege(c.oid, 'SELECT') AS readable
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_sequence q ON q.seqrelid = c.oid
  WHERE n.nspname = 'public'
     OR c.oid IN (SELECT d.refobjid FROM pg_depend d JOIN pg_attrdef f ON f.oid = d.objid
                  JOIN pg_class t ON t.oid = f.adrelid
                  WHERE d.classid = 'pg_attrdef'::regclass AND d.refclassid = 'pg_class'::regclass
                    AND t.relnamespace = 'public'::regnamespace)
)
SELECT sequence, i.owner, i.owned_by, i.used_by_default, i.data_type, i.seqstart, i.seqincrement, i.seqmin, i.seqmax,
       i.seqcache, i.seqcycle, i.readable, s.last_value, s.is_called
FROM inventory i FULL JOIN state s USING (sequence)
ORDER BY sequence;
```
`fights` and `fighters` list legacy columns explicitly, so the query is valid before and after the migration. An empty table gives a NULL digest.

While session A is open, in another terminal, with the snapshot id it returned:
```bash
pg_dump --snapshot=<id> --format=custom --schema=public --file=sciphr_public_<UTC>.dump "<connection without password>"
pg_dumpall --roles-only --no-role-passwords --file=sciphr_roles_<UTC>.sql -d "<connection without password>"
sha256sum sciphr_public_<UTC>.dump sciphr_roles_<UTC>.sql
```
Then `ROLLBACK` session A. Use client tools of major version 17 or later; supply passwords by prompt or protected password file. Do **not** pass `--no-owner` or `--no-privileges` to `pg_dump`. Roles are cluster-wide and not covered by the snapshot. **UNVERIFIED:** whether Supabase permits `pg_dumpall --roles-only`; if not, rebuild roles from the §5.1 captures.

### 4.3 Proof that the dump matches the approved baseline
The backup manifest records: snapshot id, UTC start and end, project reference, server and client versions, file sizes and SHA-256, §4.2 counts and digests, the **complete canonical sequence record** (every row and every column, §4.4; this is S0), the §3.6 default-guard result (`default_expression`, `sequence_oid`, `direct_nextval = true`), and the §5.1 capture hashes. A baseline whose guard is not true is not approvable. The manifest is hashed; that hash goes into the approval record.
Correspondence is **proven** only when the restored copy (§5.3) reproduces every §4.2 count and digest exactly. A matching file hash alone proves only that the file did not change.

### 4.4 Sequence state
`setval(seq, 42, false)` and `setval(seq, 42, true)` both leave `last_value = 42`, but the next id is 42 in the first case and 43 in the second (**LOCAL**). Never run `setval` or `nextval` on production for any check.

`ALTER SEQUENCE` can change increment, cache, limits, cycle or ownership while `last_value` and `is_called` stay identical (**LOCAL**), so those two values are not a comparison.

**Canonical record.** The last query of §4.2 is the only sequence record used anywhere in this plan: one row per sequence with qualified identity; owning role; associated table and column (`owned_by`, and the column default that draws from it, `used_by_default`); data type; START, INCREMENT, MINVALUE, MAXVALUE, CACHE, CYCLE; `readable`; `last_value`; `is_called`.

**Complete and readable, or stop:**
- A row with no `last_value`/`is_called` is a sequence the query does not read: an unexpected sequence.
- A row with no `owner` is a listed name that is not in the inventory.
- A missing or unreadable listed sequence makes the query **fail**. An error is a stop, never an empty result.
- Every row must have `readable = true`.

Expected from `models.py` (**SOURCE**): 7 sequences, one per table, each owned by and used by that table's `id`, increment 1, cache 1. All **UNVERIFIED** on production. If production differs at S0, explain it and correct the query's `state` list before recording a baseline. Any `seqcache` above 1 means an open session may hold unissued values, which is why sessions must be closed.

**Compare the whole record at every point** (all rows, all columns; writers drained and sessions closed throughout):

| Point | When | Must equal |
|---|---|---|
| S0 | Baseline, before the dump | recorded in the backup manifest |
| S1 | After `pg_dump` finishes | S0 (`pg_dump` reads sequences outside the snapshot) |
| S2 | Restored copy, before any write to it | S0 exactly, including inventory, owners, associations and parameters; each next id must also lie beyond its table's `max(id)` |
| S3 | At approval | S0; the record goes into the approval record |
| S4 | Gate, under the migration lock, **before** the DDL | approval record |
| S5 | Gate, **after** the DDL, before commit | approval record |
| S6 | Acceptance, before T6 and before unfreeze | S5; after T6, the only difference is `last_value`/`is_called` of `predictions_log_id_seq`, by one step |

**Any missing, added, inaccessible or mismatched sequence or property stops the procedure.** Up to S4 that is before any migration write; a failure at S5 rolls the migration transaction back; a failure at S6 blocks T6 and the unfreeze. Sequences are nontransactional and table locks do not hold them: S4 and S5 detect drift but cannot prevent it, and `ALTER SEQUENCE` by another session is also not excluded by those locks. Prevention is the drained writers and sessions. Verification uses `SELECT` only; never `nextval` or `setval` on production.

## 5. Service recovery (PROPOSED)

A data dump alone does not bring the application back: it omits roles and may omit extensions, cross-schema objects, default ACLs and connection configuration.

### 5.1 Capture with every backup
| Item | How |
|---|---|
| Roles, attributes, memberships | `pg_dumpall --roles-only --no-role-passwords`; I1 |
| Per-role and per-database settings | `SELECT * FROM pg_db_role_setting;` with role and database names |
| Owners, table and sequence ACLs | I6; query below |
| Column ACLs | I6 (`column` rows) |
| Schema and routine ACLs, default ACLs | I6, I7 |
| RLS flags and policies | query below; `pg_policies` |
| Views, routines, triggers | I9; `pg_get_triggerdef` |
| Extensions | `SELECT extname, extversion, extnamespace::regnamespace FROM pg_extension ORDER BY 1;` |
| Cross-schema dependencies | query below |
| Connection configuration | Role name, host, port, pooler mode, TLS mode, environment variable **names**, hosting service. Secrets stay in the secret store; record where, not what |
| Platform settings | Exposed schemas, Data API state, network restrictions |

```sql
SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner) AS owner, c.relacl, c.relrowsecurity, c.relforcerowsecurity
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f') ORDER BY 1, 2;
SELECT s.setrole::regrole, d.datname, s.setconfig FROM pg_db_role_setting s LEFT JOIN pg_database d ON d.oid = s.setdatabase;
SELECT extname, extversion, extnamespace::regnamespace FROM pg_extension ORDER BY 1;
-- Objects in public that reference something outside public and pg_catalog (columns, defaults, constraints, policies, views).
SELECT pg_describe_object(d.classid, d.objid, d.objsubid) AS dependent,
       pg_describe_object(d.refclassid, d.refobjid, d.refobjsubid) AS needs, ref.schema AS needs_schema
FROM pg_depend d
CROSS JOIN LATERAL pg_identify_object(d.classid, d.objid, d.objsubid) AS dep
CROSS JOIN LATERAL pg_identify_object(d.refclassid, d.refobjid, d.refobjsubid) AS ref
WHERE ref.schema IS NOT NULL AND ref.schema NOT IN ('public', 'pg_catalog', 'pg_toast', 'information_schema')
  AND (dep.schema = 'public' OR dep.identity LIKE '%public.%') ORDER BY 1, 2;
```
The dependency query will not see references inside function bodies; read those by hand (I9).

### 5.2 Platform backups and recovery point
**UNVERIFIED:** plan tier, daily backup availability and retention, point-in-time recovery (PITR), who may trigger a restore, restore duration, and whether a restore goes to the same project or a new one.
Record before phase 8: recovery point of each option and what is lost with it. For this dump, everything written after the snapshot is lost; under the freeze that is nothing until the API resumes (apart from an authorized T6 row). After resumption, every new `predictions_log` row is at risk: export newer rows before any restore. For PITR or daily backups, state the granularity and age actually available. Also state an acceptable downtime.

### 5.3 Restore into an isolated environment
`--no-owner` is **not** used for the rehearsal: it would make the restoring user own everything, so owner-based access and RLS exemption would no longer resemble production.
1. New disposable PostgreSQL 17 cluster on loopback, no network access to production.
2. Create roles first from the roles file, edited only where needed to run locally (record each edit): platform-only attributes, memberships or `GRANTED BY` clauses that do not exist locally. Set throwaway passwords. The built-in `postgres` role will already exist.
3. Create database `sciphr_rehearsal_prodcopy`; install required extensions in their recorded schemas; create stubs for cross-schema dependencies (§5.1), each listed. In that empty database `DROP SCHEMA public;` so the dump can create it.
4. `pg_restore --exit-on-error --dbname=sciphr_rehearsal_prodcopy <dump>` as a local superuser. Any ownership or grant error stops the rehearsal.
5. Re-apply what the dump does not carry: default ACLs, role and database settings, database-level grants, schema ownership and ACL where different.
6. Run §4.2 (counts, digests, and the complete canonical sequence record: point S2) and the I1–I8 and §5.1 queries; compare with production captures. Explain every difference; an unexplained one fails the rehearsal.

Observed with `pg_dump --schema=public` (**LOCAL**), so check each explicitly:
- **Global default ACLs are not restored.**
- **`PUBLIC`'s USAGE on schema `public` was lost** when the restore recreated the schema.
- An owner-only table ACL stored explicitly on the source came back as `NULL` (the same effective access). Compare normalized entries, not raw `relacl`:
```sql
SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner) AS owner, c.relrowsecurity, c.relforcerowsecurity,
       pg_get_userbyid(a.grantor) AS grantor,
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee, a.privilege_type, a.is_grantable
FROM pg_class c
CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault(CASE WHEN c.relkind = 'S' THEN 's'::"char" ELSE 'r'::"char" END, c.relowner))) a
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
ORDER BY 1, 7, 8;
```

If `--no-owner` is unavoidable (for example a role cannot be created), ownership must be re-applied with explicit `ALTER … OWNER TO` from the capture and re-compared, and the rehearsal records the deviation.

### 5.4 Rehearsal acceptance — all required, in this order
- [ ] Exact baseline counts and digests.
- [ ] The canonical sequence record equals the manifest exactly (S2): same inventory, owners, `owned_by` and `used_by_default`, data type, start, increment, min, max, cache, cycle, `last_value`, `is_called`, all readable. Any difference fails the rehearsal; the cause is explained before a retry from a fresh restore.
- [ ] Equivalent security behaviour: same owners, ACLs, column ACLs, policies, memberships as captured.
- [ ] Backend started with the **actual runtime role name and attributes** against the copy.
- [ ] The §3.6 default guard returns `direct_nextval = true` on the copy, with `default_expression` equal to the manifest (OIDs are not compared across databases).
- [ ] The §3.6 insert-behaviour gate, run on the copy with the runtime role, matches production's capture in verdict, replication mode and every non-built-in definition (OIDs, internal trigger names and the fingerprint differ between databases).
- [ ] T1, T2, T3, T5 (`GET`) and T4 (direct SQL) pass; counts, digests and the canonical sequence record unchanged afterwards.
- [ ] `anon` and `authenticated` are refused for reads, writes, TRUNCATE and sequence use; a role without a policy sees no rows.
- [ ] A table and a function created by the owner give public roles nothing (default ACL test).
- [ ] `b2_schema status` → `LEGACY`; `up`, `down`, `up` succeed with unchanged digests and canonical sequence record; T1–T5 pass after `up`.
- [ ] With one B2 value populated on the copy, `down` refuses and changes nothing; with it cleared, `down` succeeds.
- [ ] Last: one T6-style `/predict` with a `fight_id` (a write to the disposable copy) (after the §3.6 sequence preconditions, default guard and insert-behaviour gate) inserts exactly one row with the expected generated id. If those checks refuse, skip it and record the write path as not validated (§3.6).

The local runner accepts the copy because it is loopback and disposable-named. Do not run `b2_schema_rehearsal` on it (that harness builds synthetic data). Delete the copy and unencrypted dumps afterwards. Store retained dumps encrypted, outside Git, in two places.

### 5.5 Recovering production
Order of preference: (a) `down` through the gate, only if the B2 objects are at fault **and all 28 B2 columns are NULL** (§6.3); (b) platform PITR or snapshot restore; (c) restore into a **new** project or database following §5.3, verify §5.4, then repoint the backend and platform settings. Never restore over the live schema in place. Each is a separate H12 approval.

**Populated B2 data:** once any B2 value exists (for example after a future backfill), the gate's `down` is not an option and no approval makes it one. Removing B2 objects then needs its own explicitly reviewed data-preservation or recovery procedure: what is exported and how it is verified, how it can be reloaded, and who approves it. (b) and (c) also discard B2 values written after their recovery point; account for that in the same review.

**Status: no restore has been performed from a production dump. Recovery is not proven.**

## 6. Production migration gate (PROPOSED — future work, not implemented)

`scripts/b2_schema.py` refuses Supabase by design (hosted names, non-loopback, non-disposable database names, local nonce proof; **SOURCE**). **Those guards are not to be weakened.** The gate is a separate program under its own ticket and review.

### 6.1 Approval record — the gate refuses unless every field matches
| Field | Content |
|---|---|
| Project | Supabase project reference |
| Database identity | Database name and OID; cluster `system_identifier` if readable (**UNVERIFIED**). Restored or cloned databases may share these, so they never replace the project reference and endpoint |
| Role | Exact `current_user` and `session_user` |
| Endpoint and TLS | Host, port, connection type; `sslmode=verify-full`; CA certificate fingerprint |
| Code | Migration commit SHA; manifest version; up and down SQL SHA-256; gate program commit |
| Action and window | `up` or `down`; UTC start and end |
| Evidence | Backup manifest SHA-256; restore rehearsal report SHA-256 |
| Baseline | Row counts, legacy digests, the complete canonical sequence record (§4.4), for `down` the B2 populated-row counts (must be zero), and a hash of the catalog plus security state (columns, constraints, indexes, dependencies, owners, ACLs, policies) |
| Prediction id default | §3.6 default-guard result: `default_expression`, `sequence_oid`, `direct_nextval = true` |
| Prediction insert behaviour | §3.6 gate output (`gate_clean = true`) and fingerprint, replication mode; only for a T6 request |
| Authority | Approver, approval time, expiry, one-time identifier |

### 6.2 Behaviour
- Target only from a dedicated variable (for example `SCIPHR_PRODUCTION_DATABASE_URL`), never `DATABASE_URL` or `backend/.env`. No query-string or connect-argument overrides.
- Default action is read-only `status`. A write also requires typing the project reference.
- Before connecting: record, hashes, commit and window checks.
- One connection, one transaction, direct (preferred) or session mode.
- **Under the lock** (`fighters`, `fights` `ACCESS EXCLUSIVE`; the other five tables locked against writes; `SET LOCAL row_security = off`, so a filtered read errors instead of looking empty). Table locks do **not** hold sequences still. In this order:
  1. Re-check project, endpoint, TLS, database identity and role on this connection.
  2. Check expiry against the server clock; the identifier has not been used.
  3. State is exactly the approved one (`LEGACY` for `up`, `APPLIED` for `down`).
  4. Catalog and security hash, row counts, legacy digests and the **complete canonical sequence record** (S4: inventory, owners, associations, every parameter, `last_value`, `is_called`) equal the approved baseline. **Any drift, missing, extra or unreadable sequence rejects before the DDL.** The §3.6 default guard must also be true and equal the approval record, and the insert-behaviour inventory (read on the gate connection) must show the approved objects and definitions; the runtime replication mode is checked by the §3.6 run, not by the gate connection.
  4a. For `down`: run the B2 data guard (§6.3). **Any non-NULL B2 value rejects, before any destructive SQL.**
  5. Execute only the approved, hash-pinned SQL.
  6. Postconditions: expected state; object fingerprint unchanged; counts, legacy digests and the complete canonical sequence record (S5, compared with the approval record) unchanged; the default guard still true and unchanged; the insert-behaviour inventory unchanged; after `up`, all 28 columns NULL in every row; security state unchanged for existing objects; expiry still valid.
  7. Commit only if all pass; otherwise roll back.
- Reuse `load_sql`, `inspect_state`, `object_fingerprint` and `b2_data_rows` unchanged.
- No `--allow-data-loss` in production.
- Never print connection strings. Write a timestamped record of identities, states and digests.
- Tested on disposable local PostgreSQL, including every refusal path, then reviewed independently.

### 6.3 Production `down` data guard (required)
- Call `b2_data_rows()` from `scripts/b2_schema.py` on the gate's own connection, **after** the exclusive locks are held and in the same transaction as the SQL. It counts rows with any non-NULL value among all 28 manifest columns (15 `fights`, 13 `fighters`).
- Any count above zero: **refuse**. Execute no destructive SQL, roll back, leave the state `APPLIED` and the data intact, and record the refusal (time, action, approval identifier, per-table counts; no row contents).
- **No override:** no `--allow-data-loss` equivalent, no environment switch, and no field of any approval record can bypass it. An approval for `down` authorizes only a data-free `down`.
- `row_security = off` is required: a role subject to RLS would otherwise count zero rows (**LOCAL**).
- An empty string, zero, `false` or a JSON `null` literal in `divisions_fought` is data, not NULL.

The local runner's own `down` keeps its `--allow-data-loss` flag for disposable databases only; it cannot target production.

**UNVERIFIED:** how TLS can be confirmed through a pooler (server-side `pg_stat_ssl` describes only the last hop), and whether a Supabase non-production project is available for testing the gate.

## 7. Approval sequence (H12)

H12 is "authority to run writes against Supabase (backup first)" (B2-A §12). **This document grants none of it.** Each row needs its own written approval from the project owner; none carries to the next.

| ID | Phase | Approves | Writes or changes? | Evidence needed first |
|---|---|---|---|---|
| H12-1 | 1 | Run read-only inventory and role checks | No | This plan reviewed |
| H12-2 | 2 | Disable the Data API | Config | External-consumer check |
| H12-3a | 3 | Stage replacement role, grants, policies (path B) | Write | §3.2 results; local rehearsal |
| H12-3b | 3 | Revoke, enable RLS, default ACLs | Write | Register; path A entry or path B step 3 passed; §2.2 record |
| H12-4 | 4 | Change `DATABASE_URL`, restart | Config | New role verified |
| H12-5a | 5 or 9 | Exactly **one** `POST /predict` with a `fight_id` (T6); one approval per request, no retry | **Write** | No other client can reach `/predict`; §3.6 sequence preconditions met (increment 1, cache 1, owner, association, approved record); default guard true, with its `default_expression` and `sequence_oid` recorded in this approval and re-run immediately before the request; insert-behaviour gate captured with the runtime configuration with `gate_clean = true` (no exceptions), its fingerprint attached, and re-run immediately before the request; a window with no other DDL, function change or writer; before-values recorded; keep-or-delete decision |
| H12-5b | 5 | Delete a test row; rotate keys (each separately) | Write / config | Reason |
| H12-5c | 5 | Declare public access contained | No | Register fully resolved and verified |
| H12-6a | 6 | Write freeze: suspend API and jobs, drain sessions; T6 is the only later exception | Config | Window |
| H12-6b | 6 | Take the dump and captures | No (reads production data) | Storage and handling plan |
| — | 7 | Gate implementation and independent review | Code only | Separate ticket |
| H12-8 | 8 | Apply `up` once, in the recorded window | Write | §5.4 passed on the dump being referenced; complete sequence record equal at S0–S3; approval record (§6.1) |
| H12-9 | 9 | Accept result and lift the freeze | Config | Gate record; state `APPLIED`; digests equal; complete sequence record equal at S4, S5 and S6; T1–T5; then T6 under its own H12-5a, with the final record (only the one-step change of §4.4) and digests (excluding the T6 row); or, if T6 is skipped, `T6 SKIPPED — prediction write path not validated` recorded and the final record and digests unchanged |
| H12-R | any | `down` (data-free only, §6.3), restore, or other recovery | Write | Reason; B2 population counts; comment capture (§9); backup. Populated B2 data needs a separately reviewed procedure, not this approval |

Window for phases 6–9: freeze → baseline and dump from one snapshot → restore and verify that dump → approve → `up` → T1–T5 and comparisons with public traffic still blocked → T6 (own approval) or recorded skip → final comparisons → unfreeze. If the freeze cannot span the restore rehearsal, rehearse the procedure earlier, then repeat dump and verification inside the window; the gate rejects any drift.

**Backfill (B2-3 onward)** needs new decisions and approvals, including final H1 and H2. **Consumer switching** stays under H13.

## 8. Migration preflight (read-only)

```sql
SELECT version(), current_setting('server_version_num'), current_database(), current_user;
SELECT name, setting FROM pg_settings WHERE name IN ('default_toast_compression', 'default_transaction_read_only',
  'lock_timeout', 'statement_timeout', 'idle_in_transaction_session_timeout', 'search_path',
  'shared_preload_libraries', 'max_connections') ORDER BY 1;
SELECT pg_is_in_recovery();
SELECT evtname, evtevent, evtenabled FROM pg_event_trigger ORDER BY 1;
SELECT slot_name, slot_type, active FROM pg_replication_slots;
SELECT conrelid::regclass AS tbl, conname, contype, pg_get_constraintdef(oid), convalidated
FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2;
SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1, 2;
SELECT indexrelid::regclass, indisvalid, indisready FROM pg_index
WHERE indrelid IN ('public.fighters'::regclass, 'public.fights'::regclass);
SELECT tgrelid::regclass, tgname, tgenabled, pg_get_triggerdef(oid) FROM pg_trigger
WHERE NOT tgisinternal AND tgrelid IN ('public.fighters'::regclass, 'public.fights'::regclass);
SELECT pg_describe_object(classid, objid, objsubid) AS dependent, refobjid::regclass AS tbl, refobjsubid, deptype
FROM pg_depend WHERE refclassid = 'pg_class'::regclass
AND refobjid IN ('public.fighters'::regclass, 'public.fights'::regclass) ORDER BY 2, 3, 1;
SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace
AND relname IN ('uq_fights_source_fight_url', 'ix_fighters_source_fighter_url');   -- must return no rows
SELECT table_name, column_name, data_type, udt_name, is_nullable, column_default, ordinal_position
FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 7;
SELECT pid, usename, application_name, state, xact_start, left(query, 80) FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() ORDER BY xact_start NULLS LAST;
SELECT l.pid, l.relation::regclass, l.mode, l.granted FROM pg_locks l
WHERE l.relation IN ('public.fighters'::regclass, 'public.fights'::regclass);
```

| Connection | Migration | Reason |
|---|---|---|
| Direct | Preferred | One backend; works with `pg_dump` and exported snapshots |
| Session pooler | Acceptable | One backend per client session |
| Transaction pooler | Not for migration or backup | Session settings and held snapshots are not dependable |

Expected from `models.py` (**SOURCE**): `fighters` — primary key, unique index `ix_fighters_name`; `fights` — primary key, `uq_fight (r_name, b_name, date)`, `ix_fights_r_name`, `ix_fights_b_name`, `ix_fights_date`. Foreign keys: `event_fights → events`; `predictions_log → events, event_fights`; `odds_history → event_fights`; `narrative_outcomes → predictions_log`.

**Insert behaviour on `predictions_log`:** also run the §3.6 insert-behaviour gate with the deployed runtime configuration, early, so that it is known long in advance whether T6 can run. Include `SELECT * FROM pg_db_role_setting;` and `SELECT rulename, definition FROM pg_rules WHERE schemaname = 'public';`.

**Ready only if:** public access contained (H12-5c); server major version 17; legacy names, types and nullability match the manifest (`latest_features` may be `json` or `jsonb`); no B2 name in use; no unexplained trigger, event trigger, view or publication on the two tables; no invalid index or long transaction; migration role owns both tables; counts equal the baseline; §5.4 passed; gate reviewed.

**Migration facts (SOURCE, LOCAL):** 28 nullable columns without defaults (15 `fights`, 13 `fighters`), 2 indexes, one transaction, `ACCESS EXCLUSIVE` lock, `lock_timeout 5s`; manifest `b2-additive-1`, SHA-256 up `a638e481…46eb16`, down `bf0db74e…eef45`. `models.py` does not map the new columns, so no application deployment is required. **UNVERIFIED:** duration on production.

## 9. P3 (nonblocking): comment loss on rollback

Comments on B2 columns or indexes edited or added after `up` are not compared by `inspect_state`, `object_fingerprint` or the rehearsal snapshot; `down` deletes them while every check reports success. **LOCAL:** after editing the comment on `fighters.sex` on 17.12 the state stayed `APPLIED` and `down` succeeded. Impact: documentation text only. Before any `down`, save:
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

## 10. PostgreSQL 17.6 (live) and 17.12 (tested)

**Neither a difference nor equivalence has been verified.** B2-2 ran on 17.12 (EDB Windows) and 16.2, never on 17.6. Intervening release notes were not reviewed.

| Runner depends on | 17.12 (LOCAL) | 17.6 | If different |
|---|---|---|---|
| `attoptions` | every column `{pg_attver=<digits>}` | UNVERIFIED | Absent is accepted; other forms refused |
| Unset `attstattarget` | `NULL` | UNVERIFIED | Refused |
| `attstorage`, `attcompression` | type default, empty | UNVERIFIED | Refused |
| Dependency rows and text for the 2 indexes | `index <name>`, `deptype a` | UNVERIFIED | Post-check refuses |
| `pg_indexes.indexdef` | equals manifest | UNVERIFIED | Refused |
| Platform | Windows, no preload libraries | Supabase-managed; extensions, event triggers, default ACLs UNVERIFIED | Review §8 |

A refusal inside `up` rolls back, so differences are expected to block rather than damage; that is a design expectation, not a test.
```sql
SELECT a.attrelid::regclass, a.attname, a.attoptions, a.attstattarget, a.attstorage, t.typstorage, a.attcompression
FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
WHERE a.attrelid IN ('public.fighters'::regclass, 'public.fights'::regclass) AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY 1, a.attnum;
```
**Recommended before H12-8:** run the migration suite and rehearsal on 17.6, or on a separately authorized non-production Supabase project.

## 11. Local checks performed (LOCAL)
PostgreSQL 17.12 (EDB Windows), two disposable loopback clusters, synthetic data with stand-in roles.

| Check | Result |
|---|---|
| Read-only SQL blocks | executed without error |
| Inventory | showed an inherited role, a `SECURITY DEFINER` function and an owner-rights view |
| Role check | owner and directly granted role: privileges survive; `BYPASSRLS` role relying on `PUBLIC`: has access now, would not survive, and was refused after the revoke |
| Directly granted non-owner after enabling RLS | no error, **zero rows** |
| Baseline revoke only (§2.5) | removed `anon`'s direct grants; access through an inherited role (table and column) and the `SECURITY DEFINER` function **remained** |
| Default ACL change | a function created afterwards was not executable by `anon` |
| Exported snapshot + `pg_dump --snapshot`, with a write during the backup | restored counts, digests and sequences equal the snapshot baseline; the source had moved on |
| Restore without `--no-owner`, roles from `pg_dumpall --roles-only` | only error: `role "postgres" already exists`; normalized owners, ACLs, RLS flags, column ACLs, policies and memberships equal; gaps listed in §5.3 |
| Restored copy | the API role inserted with a fresh id; `b2_schema` reported `LEGACY` and applied `up` |

**Not run:** anything on Supabase or through a pooler or the Data API; a dump of production; backend start-up or API smoke tests against a restored copy; PITR or platform backups; the production gate (it does not exist). **Production recovery is not proven.**

### R2 checks (one disposable 17.12 cluster, synthetic data)
The production gate does not exist; its `down` guard was exercised through a throwaway local sketch that calls `b2_data_rows()` under the exclusive lock.

| Check | Result |
|---|---|
| Each of the 28 B2 columns populated in turn (including empty string, zero, `false`, JSON `null`) | sketch refused 28/28; no `down` SQL ran; state `APPLIED` and the value intact |
| `b2_data_rows()` as a role subject to RLS | counted **zero** despite data; with `row_security = off` it errored |
| All B2 values NULL | `down` succeeded |
| `setval(42, false)` / `setval(42, true)` | same `last_value`; next ids 42 / 43 |
| §4.4 inventory | the 7 sequences of the §4.2 query, readable; cache 1, increment 1 |
| Dump and restore | digests and both sequence values equal |
| `is_called` flipped on the copy | detected by the §4.2 query; a `last_value`-only comparison did not detect it |
| T4 SQL as a runtime role | rows returned; digests and sequences unchanged; an INSERT inside the read-only transaction was rejected |
| `GET` smoke endpoints and `/predict/simple` | no row written |
| One `/predict` with `fight_id` (real API and orchestrator, **mocked predictor**) | HTTP 200, exactly one row, expected id, no failure logs |
| Same with `odds_history` SELECT revoked | still **HTTP 200** and one row; both module-failure messages logged |
| Same with INSERT revoked | still **HTTP 200**, no row; `predictions_log_insert_failed` logged |

**Not run:** a sequence advancing during a dump; ingress blocking or a non-public instance; the real model in `/predict`; anything on Supabase.

### R3 checks (one disposable 17.12 cluster, synthetic data)
These replace the sequence comparisons reported for R1 and R2 above, which looked at `last_value` and `is_called` only. The canonical query is the one in §4.2.

| Case | Complete record | Two-value comparison |
|---|---|---|
| Exact fixture: dump and restore | equal | — |
| `INCREMENT BY 2` with `CACHE 5` (review reproduction); each alone | detected | missed |
| START, MINVALUE, MAXVALUE, CYCLE, data type | each detected | missed |
| Owning role changed (with its table) | detected | missed |
| `OWNED BY NONE`; owned by another column; default dropped; default added on a second column | each detected | missed |
| Unexpected extra sequence | detected | detected |
| Listed sequence dropped or renamed | query fails (stop) | — |
| Role without SELECT on the sequences | query fails (stop) | — |

With the reproduction applied to the restored copy, `last_value`/`is_called` stayed equal while the next generated id was 44 instead of 43. Drift cases other than that one ran in rolled-back transactions.

**Not run:** the production gate (does not exist), so S4/S5 under a lock are unimplemented and untested; the T6 preconditions as an automated check; drift by a concurrent session; anything on Supabase.

### R4 checks (one disposable 17.12 cluster, synthetic data)
The default-guard query is the one in §3.6. Inserts and `setval` ran on the disposable database only.

| Case | Guard (`direct_nextval`) | Observed |
|---|---|---|
| A. Direct `nextval` | true | predicted id 43, actual 43; unchanged with `search_path = public` and `quote_all_identifiers = on` in the session |
| B. `nextval(seq) + 1000` | false | canonical sequence record unchanged; actual id 1043 |
| C. `* 2`, `+ 0`, `abs`, `coalesce`, `greatest`, `CASE`, integer cast, text-based name, two calls, user function `public.nextval`, constant | false (each) | — |
| D. Default missing | false | — |
| E. Another sequence; same name in another schema | false (each) | — |
| Identity column | false | — |
| F. `+ 1000` already present at baseline | false | equal to its own baseline, still not approvable |
| Sequence dropped and recreated under the same name | true | same expression, different `sequence_oid`, so it differs from an approved record |
| **Limitation:** `BEFORE INSERT` trigger adding 1000 | **true** | actual id 1043; not caught by this guard |

**Not run:** the guard through a pooler; a rule on `predictions_log`; the production gate; anything on Supabase.

### R5 checks (one disposable 17.12 cluster, synthetic data)
The gate is the §3.6 query, run as a non-owner runtime role. Inserts ran on disposable databases only, to show what each object would have done.

| Case | `gate_clean` | Observed effect of an insert |
|---|---|---|
| A. No user triggers or rules (two foreign-key check triggers listed, not blocking) | true | one row, expected id 43 |
| B. `BEFORE INSERT` trigger `NEW.id + 1000` (default guard true) | false | id 1043 |
| C. `ON INSERT DO INSTEAD` rule (default guard true) | false | no `predictions_log` row; one row in another table |
| D. `ON INSERT DO ALSO` rule | false | expected row plus a side-effect row |
| E. Trigger function body changed; additional trigger added | false; fingerprint differs | — |
| F. Rule definition changed | false; fingerprint differs | — |
| G. Disabled trigger or rule; update/delete objects only | true (disabled trigger listed) | — |
| G. Replica-only trigger: `origin` mode / runtime role set to `replica` | true / false | — |
| G. Always-enabled trigger; user constraint trigger | false | — |
| H. Benign trigger, exercised on a restored copy | false | same definitions as source; expected id; only row-count change was `predictions_log` +1 |
| I. Unsafe trigger present in both of two captures | false; identical fingerprints | — |
| `predictions_log` absent | no rows returned (stop) | — |

H compared row counts only (not row contents, other sequences or external effects), on the same cluster, and used a direct insert rather than `/predict`. R6 removed the exception procedure that H was meant to support; such a trigger now simply refuses T6.

**Not run:** the gate through a pooler; partitioned or inherited tables; a C-language trigger; concurrent DDL between check and request; the production gate; anything on Supabase.

### R6 checks (one disposable 17.12 cluster, synthetic data)
One change to the R5 query: child tables are now read from `pg_inherits`. `relhassubclass` stayed set after the only child was dropped, so the gate went on refusing.

| Case | `gate_clean` |
|---|---|
| Ordinary table, only the two built-in foreign-key checks | true |
| Harmless custom trigger; harmless insert rule | false |
| The same trigger disabled | true |
| Mode `replica`; mode `local` (no custom objects) | false |
| Table with a child / child dropped | false / true |
| Partitioned parent; table that is a partition; view; table absent | false (absent: no rows) |

**Not run:** the skip procedure itself (a written step, no code); a pooler; a C-language or non-foreign-key internal trigger; anything on Supabase.

## 12. Open human decisions and unverified prerequisites

1. Which role and endpoint does the deployed `DATABASE_URL` use (decides path A or B)?
2. Is the Data API needed? Who consumes it? Have `anon`, `service_role` or database credentials been shared?
3. Which register entries, if any, may be accepted rather than removed?
4. Is changing the global function default for the creating roles acceptable?
5. Is an API outage acceptable for cutover and for the freeze window?
6. Keep or delete each T6 row? How will public traffic be kept off `/predict` during T6?
7. What platform backup and PITR exist, and what data loss and downtime are acceptable?
8. Does anything outside this repository use the database, including an `odds_history` writer?
9. Who approves each H12 step?
10. Final H1 and H2 (before any backfill, not before the schema change).
