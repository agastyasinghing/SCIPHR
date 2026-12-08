-- Verbatim from FTR-01B2_PRODUCTION_READINESS.md @ 8283498, section 4.2. Read-only.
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
