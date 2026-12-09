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
