-- Verbatim from FTR-01B2_PRODUCTION_READINESS.md @ 8283498, section 3.6. Read-only.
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
