-- Every privilege of the current database as sorted text lines, for tests that compare a database
-- before a backup with its restore: each public relation's ACL (tables, sequences, views and the
-- rest), each public function's ACL, every pg_default_acl row, the public schema's ACL and the
-- database's own. An ACL is compared as the privileges it grants: NULL is the built-in default
-- (acldefault), which an explicit owner-only ACL equals and pg_dump writes nothing for, and its
-- items are sorted.
CREATE FUNCTION pg_temp.acl_text(acl aclitem[]) RETURNS text LANGUAGE sql AS
  'SELECT coalesce(string_agg(item::text, '','' ORDER BY item::text COLLATE "C"), ''none'') FROM unnest(acl) AS item';
SELECT line FROM (
  SELECT 'relation ' || c.relname || ' ' || c.relkind::text || ' '
         || pg_temp.acl_text(coalesce(c.relacl, acldefault(CASE c.relkind WHEN 'S' THEN 's' ELSE 'r' END::"char", c.relowner))) AS line
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'
  UNION ALL
  SELECT 'function ' || p.oid::regprocedure::text || ' ' || pg_temp.acl_text(coalesce(p.proacl, acldefault('f', p.proowner)))
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'
  UNION ALL
  SELECT 'default ' || pg_get_userbyid(d.defaclrole) || ' ' || coalesce(d.defaclnamespace::regnamespace::text, '-')
         || ' ' || d.defaclobjtype::text || ' ' || pg_temp.acl_text(d.defaclacl)
    FROM pg_default_acl d
  UNION ALL
  SELECT 'schema public ' || pg_temp.acl_text(coalesce(nspacl, acldefault('n', nspowner))) FROM pg_namespace WHERE nspname = 'public'
  UNION ALL
  SELECT 'database ' || pg_temp.acl_text(coalesce(datacl, acldefault('d', datdba))) FROM pg_database WHERE datname = current_database()
) AS privileges ORDER BY line COLLATE "C";
