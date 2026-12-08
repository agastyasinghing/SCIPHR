-- Verbatim from FTR-01B2_PRODUCTION_READINESS.md @ 8283498, section 3.6. Read-only.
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
  JOIN pg_trigger g ON g.tgrelid = t.oid AND g.tgtype & 4 <> 0              
  JOIN pg_proc f ON f.oid = g.tgfoid
  JOIN pg_namespace fn ON fn.oid = f.pronamespace
  JOIN pg_language l ON l.oid = f.prolang
  LEFT JOIN pg_constraint k ON k.oid = g.tgconstraint
  UNION ALL
  SELECT 'rule', r.oid, r.rulename::text, r.ev_enabled::text,
         CASE WHEN r.is_instead THEN 'INSTEAD' ELSE 'ALSO' END, 'STATEMENT', false, pg_get_ruledef(r.oid),
         NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL
  FROM target t
  JOIN pg_rewrite r ON r.ev_class = t.oid AND r.ev_type = '3'                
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
