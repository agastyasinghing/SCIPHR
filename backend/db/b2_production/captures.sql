-- Verbatim from FTR-01B2_PRODUCTION_READINESS.md @ 8283498, sections 2.2, 5.1 and 8. Read-only metadata captures.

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
