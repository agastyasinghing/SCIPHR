# H12-2C: independent review package, revision 2 (NOT APPROVED, NOT EXECUTED)

Revision 1 is withdrawn: its scripts committed whenever `do_commit` merely existed, so `do_commit=0` or `false` committed.

## Scope (what this does and does not harden)
- HARDENS: functions that role `postgres` creates later in schema `public` are no longer executable by default by
  `anon`, `authenticated` or PUBLIC. `service_role` keeps EXECUTE there.
- ALSO AFFECTS: statement 1 is global, so later `postgres` functions in `extensions` and every other schema without
  its own grant are callable only by their owner (not by `anon`, `authenticated` or `service_role`).
- NOT HARDENED: `storage` keeps its explicit per-schema grants to anon, authenticated and service_role.
- OUTSIDE THIS CHANGE: `supabase_admin` default privileges. Functions, tables and sequences that `supabase_admin`
  creates in `public` stay open to anon and authenticated. `postgres` cannot alter those defaults.
- Existing functions are not changed. This is not a claim that all future functions are closed to public roles.

## Current state (from a read-only capture)
- `postgres` function default in `public`: postgres, anon, authenticated, service_role. No global entry, so the
  built-in PUBLIC grant applies. A similar `postgres` entry exists in `storage`; none for `extensions`.
- `public` has no functions. Extension functions in `extensions` are owned by `postgres` with explicit PUBLIC grants.

## Proposed change
1. `ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;`
2. `ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated;`

Statement 1 must be global: a per-schema REVOKE cannot remove the built-in PUBLIC default.
No broad PUBLIC grant for `extensions`. If a later install or update needs one, grant the specific function to the
specific role after review.

| future postgres function in | anon / authenticated | service_role |
|---|---|---|
| public | no | yes |
| storage | yes | yes |
| extensions and all other schemas without their own grant | no | no |

## Commit control
Default is rehearsal (ROLLBACK). COMMIT happens only if `do_commit` is exactly the string `1`:
`psql -X "<verified-TLS connection string>" -v do_commit=1 -f h12-2c_apply.sql`

## Side effects
ALTER DEFAULT PRIVILEGES fires event triggers, in rehearsal too. The GraphQL DDL trigger advances its schema-version
sequence, which a rollback does not undo. Per the owner, the PostgREST trigger issues no schema reload for this
command tag (body not reviewed here).

## Tests: test_h12_2c.py, 119 passed (disposable PostgreSQL 17.12, non-superuser postgres)
Verdicts compare the whole default-privilege catalog and every function ACL before and after. For BOTH scripts:
- 35 values of do_commit other than "1" (undefined, empty, 0, false, true, yes, on, 01, 1.0, padded, quoted,
  multi-line, SQL and psql injection attempts): unchanged.
- 13 other invocations (unset form, wrong name, preset internal flag, last-value-wins, -1, AUTOCOMMIT=off,
  ON_ERROR_STOP=0): unchanged.
- 5 invocations whose final value is "1": expected change.
- With do_commit=1: wrong role, wrong database, unexpected starting state, an extra change to an existing function,
  an extra unrelated default change, and a lock held elsewhere: unchanged.
Against the revision 1 scripts the same tests give 77 failures.
The DO block (role, database, state, fingerprint checks) is byte-identical to revision 1; timeouts are unchanged.
Not tested: production, Supabase's extension-install mechanism, event-trigger bodies, statement_timeout expiry.

## Limits for the reviewer
- The scripts check role, database name and starting state, not which server they are connected to.
- They are psql scripts. Verify by catalog; do not create probe functions in production.
- A concurrent function change by someone else makes the script abort (fails safe).

## h12-2c_apply.sql  (sha256 d3f5a9818efcfcfef4331a3a15fc18ef8ac453a5ceabea2ecc2fff23277dbef4)
```sql
-- H12-2C: default privileges for FUTURE functions created by postgres.  NOT APPROVED TO RUN.
-- psql only (uses \set, \if).  Run with -X.  Default is a REHEARSAL that ends in ROLLBACK;
-- COMMITs only when do_commit is exactly the one-character string 1  (-v do_commit=1), with written
-- approval.  Undefined, empty, 0, false, true or anything else rolls back.  The file is never edited.
-- Even a rolled-back run fires the GraphQL DDL event trigger, whose sequence advance persists.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SET LOCAL search_path = pg_catalog;
DO $h12$
DECLARE
  fn_before text; fn_after text; other_before text; other_after text; got text;
  acl CONSTANT text := $q$
    SELECT coalesce(string_agg(n || '=' || a, ' ; ' ORDER BY n), '') FROM (
      SELECT CASE WHEN defaclnamespace = 0 THEN '(global)' ELSE defaclnamespace::regnamespace::text END AS n,
             array_to_string(ARRAY(SELECT x::text FROM unnest(defaclacl) x ORDER BY 1), ',') AS a
      FROM pg_default_acl WHERE defaclrole = 'postgres'::regrole AND defaclobjtype = 'f') s
    WHERE n IN ('(global)', 'public', 'extensions')$q$;
  functions CONSTANT text := $q$
    SELECT md5(coalesce(string_agg(oid::regprocedure::text || coalesce(proacl::text, ''), ',' ORDER BY oid), '')) FROM pg_proc$q$;
  others CONSTANT text := $q$
    SELECT md5(coalesce(string_agg(d::text, ',' ORDER BY d.oid), '')) FROM pg_default_acl d
    WHERE NOT (d.defaclrole = 'postgres'::regrole AND d.defaclobjtype = 'f'
               AND d.defaclnamespace IN (0, 'public'::regnamespace))$q$;
BEGIN
  IF current_user <> 'postgres' OR session_user <> 'postgres' THEN
    RAISE EXCEPTION 'run as postgres, not %', current_user;
  END IF;
  IF current_database() <> 'postgres' THEN RAISE EXCEPTION 'wrong database %', current_database(); END IF;
  EXECUTE acl INTO got;
  IF got <> 'public=anon=X/postgres,authenticated=X/postgres,postgres=X/postgres,service_role=X/postgres' THEN
    RAISE EXCEPTION 'starting default privileges are not the reviewed ones: %', got;
  END IF;
  EXECUTE functions INTO fn_before;  EXECUTE others INTO other_before;

  ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
  ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated;

  EXECUTE acl INTO got;
  IF got <> '(global)=postgres=X/postgres ; public=postgres=X/postgres,service_role=X/postgres' THEN RAISE EXCEPTION 'unexpected result: %', got; END IF;
  EXECUTE functions INTO fn_after;  EXECUTE others INTO other_after;
  IF fn_after <> fn_before THEN RAISE EXCEPTION 'an existing function changed'; END IF;
  IF other_after <> other_before THEN RAISE EXCEPTION 'an unrelated default privilege changed'; END IF;
  RAISE NOTICE 'postconditions passed';
END
$h12$;
SELECT CASE WHEN defaclnamespace = 0 THEN '(global)' ELSE defaclnamespace::regnamespace::text END AS schema, defaclacl
FROM pg_default_acl WHERE defaclrole = 'postgres'::regrole AND defaclobjtype = 'f' ORDER BY 1;
-- :{?x} only says that x exists, so the VALUE is compared, quoted by psql as a literal
\if :{?do_commit}
SELECT :'do_commit' = '1' AS commit_ok \gset
\else
\set commit_ok false
\endif
\if :commit_ok
COMMIT;
\echo COMMITTED
\else
ROLLBACK;
\echo ROLLED BACK (rehearsal)
\endif
```

## h12-2c_undo.sql  (sha256 f8c5a0ccb14abe459aebabf694ca558dad27f85d3f529ede4b44edaa3d68b724)
```sql
-- Undo of H12-2C (re-opens EXECUTE for anon, authenticated and PUBLIC).  NOT APPROVED TO RUN.
-- psql only (uses \set, \if).  Run with -X.  Default is a REHEARSAL that ends in ROLLBACK;
-- COMMITs only when do_commit is exactly the one-character string 1  (-v do_commit=1), with written
-- approval.  Undefined, empty, 0, false, true or anything else rolls back.  The file is never edited.
-- Even a rolled-back run fires the GraphQL DDL event trigger, whose sequence advance persists.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SET LOCAL search_path = pg_catalog;
DO $h12$
DECLARE
  fn_before text; fn_after text; other_before text; other_after text; got text;
  acl CONSTANT text := $q$
    SELECT coalesce(string_agg(n || '=' || a, ' ; ' ORDER BY n), '') FROM (
      SELECT CASE WHEN defaclnamespace = 0 THEN '(global)' ELSE defaclnamespace::regnamespace::text END AS n,
             array_to_string(ARRAY(SELECT x::text FROM unnest(defaclacl) x ORDER BY 1), ',') AS a
      FROM pg_default_acl WHERE defaclrole = 'postgres'::regrole AND defaclobjtype = 'f') s
    WHERE n IN ('(global)', 'public', 'extensions')$q$;
  functions CONSTANT text := $q$
    SELECT md5(coalesce(string_agg(oid::regprocedure::text || coalesce(proacl::text, ''), ',' ORDER BY oid), '')) FROM pg_proc$q$;
  others CONSTANT text := $q$
    SELECT md5(coalesce(string_agg(d::text, ',' ORDER BY d.oid), '')) FROM pg_default_acl d
    WHERE NOT (d.defaclrole = 'postgres'::regrole AND d.defaclobjtype = 'f'
               AND d.defaclnamespace IN (0, 'public'::regnamespace))$q$;
BEGIN
  IF current_user <> 'postgres' OR session_user <> 'postgres' THEN
    RAISE EXCEPTION 'run as postgres, not %', current_user;
  END IF;
  IF current_database() <> 'postgres' THEN RAISE EXCEPTION 'wrong database %', current_database(); END IF;
  EXECUTE acl INTO got;
  IF got <> '(global)=postgres=X/postgres ; public=postgres=X/postgres,service_role=X/postgres' THEN
    RAISE EXCEPTION 'starting default privileges are not the reviewed ones: %', got;
  END IF;
  EXECUTE functions INTO fn_before;  EXECUTE others INTO other_before;

  ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO anon, authenticated;
  ALTER DEFAULT PRIVILEGES FOR ROLE postgres GRANT EXECUTE ON FUNCTIONS TO PUBLIC;

  EXECUTE acl INTO got;
  IF got <> 'public=anon=X/postgres,authenticated=X/postgres,postgres=X/postgres,service_role=X/postgres' THEN RAISE EXCEPTION 'unexpected result: %', got; END IF;
  EXECUTE functions INTO fn_after;  EXECUTE others INTO other_after;
  IF fn_after <> fn_before THEN RAISE EXCEPTION 'an existing function changed'; END IF;
  IF other_after <> other_before THEN RAISE EXCEPTION 'an unrelated default privilege changed'; END IF;
  RAISE NOTICE 'postconditions passed';
END
$h12$;
SELECT CASE WHEN defaclnamespace = 0 THEN '(global)' ELSE defaclnamespace::regnamespace::text END AS schema, defaclacl
FROM pg_default_acl WHERE defaclrole = 'postgres'::regrole AND defaclobjtype = 'f' ORDER BY 1;
-- :{?x} only says that x exists, so the VALUE is compared, quoted by psql as a literal
\if :{?do_commit}
SELECT :'do_commit' = '1' AS commit_ok \gset
\else
\set commit_ok false
\endif
\if :commit_ok
COMMIT;
\echo COMMITTED
\else
ROLLBACK;
\echo ROLLED BACK (rehearsal)
\endif
```
