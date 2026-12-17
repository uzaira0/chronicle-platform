# shellcheck shell=bash
# The privileges of a restored database: one implementation for every script that restores a
# Chronicle dump (docker/restore-chronicle.sh, docker/hetzner/restore-logical.sh,
# docker/hetzner/restore-drill.sh), sourced, never copied.
#
# pg_dump writes every privilege of the database as an ACL entry (relations, sequences,
# functions, the public schema, the database itself) or a DEFAULT ACL entry (ALTER DEFAULT
# PRIVILEGES), each as GRANT/REVOKE statements relative to the object's built-in default; for a
# member of an extension, relative to the privileges it had when the extension was created
# (pg_init_privs), which include what the default privileges in force then granted. pg_restore
# applies them all (when not told to leave privileges out) except the database's own, which it
# applies only with --create; a restore into a database it did not create applies that one with
# apply_backup_database_privileges. So that the result is the backup's, a restore:
#   - checks every role the statements name exists (verify_backup_privilege_roles), before
#     anything changes: roles are cluster-wide and not part of the dump;
#   - creates the backup's extensions while the backup's default privileges are in force
#     (apply_backup_default_privileges, create_backup_extensions), as the source created them:
#     V17 creates pg_stat_statements after init-db-roles.sql's default privileges, and its
#     REVOKE of pg_stat_statements_reset is written relative to what those granted;
#   - then holds no default privileges while pg_restore creates the other objects
#     (reset_target_privileges), so each starts from its built-in default as on the source, and
#     the dump's own ALTER DEFAULT PRIVILEGES restore them at the end;
#   - checks the result (verify_restored_privileges_equal_backup).
#
# A member of an extension keeps the privileges it had when the extension was created unless
# changed later, and pg_dump writes only the changes (relative to pg_init_privs, which it never
# writes): a source that created pg_stat_statements under init-db-roles.sql's default privileges
# (chronicle_app arwd on new tables) and revoked the default INSERT afterwards has views granting
# chronicle_app arwd, and one that revoked it first has views granting rwd, with the same dump. So
# a bundle records the effective privileges of every extension member it was taken with
# (extension_member_acls_copy_sql, run by docker/backup-chronicle.sh and
# docker/hetzner/backup-logical.sh), the restore sets each member's privileges to the record right
# after CREATE EXTENSION (create_backup_extensions) and checks them against it
# (verify_restored_privileges_equal_backup), where the dump's statements for members are left out
# of the statement comparison: they are relative to the source's creation-time privileges, which
# the target's never are. A bundle written before the record existed is restored as before, with
# a warning that its extension members have what the target's default privileges gave them.
#
# The sourcing script defines:
#   privilege_exec [-i] COMMAND...   run COMMAND in the PostgreSQL container with PGHOST, PGUSER
#                                    and PGPASSWORD set for the database owner (-i: with stdin)
#   backup_privilege_sql             print `pg_restore --create --schema-only -f -` of the backup's
#                                    archive (the schema and privileges, no table data)
#   log_ok MESSAGE, log_err MESSAGE
# and may define:
#   backup_extension_member_acls     print the bundle's record of its extension members'
#                                    privileges (extension_member_acls_copy_sql's CSV); status 3
#                                    when the bundle has none (written before it existed)
#   log_warn MESSAGE

BACKUP_PRIVILEGE_STATEMENTS=""
BACKUP_PRIVILEGE_ENTRIES=""          # "<object>; Schema: <schema>" TAB statement, per statement
BACKUP_EXTENSION_STATEMENTS=""
BACKUP_EXTENSION_MEMBER_ACLS=""      # the bundle's record (CSV), when it has one
BACKUP_EXTENSION_MEMBER_ACLS_STATE=absent   # recorded | absent
EXTENSION_MEMBER_ACLS_HEADER='extension,kind,schema,name,arguments,acl'
# The record's file name in a bundle: in docker/backup-chronicle.sh's deployment evidence archive
# under deployment/, in a docker/hetzner/backup-logical.sh bundle beside chronicle.dump.
# shellcheck disable=SC2034 # read by the bundle writers and readers that source this file
EXTENSION_MEMBER_ACLS_FILE='extension-member-acls.csv'

privilege_warn() {
    if declare -F log_warn >/dev/null; then
        log_warn "$1"
    else
        printf 'WARN %s\n' "$1" >&2
    fi
}

# psql as the database owner on <database>, the SQL on stdin.
privilege_sql() { # <database> [psql option...]
    local database="$1"
    shift
    privilege_exec -i psql -X -v ON_ERROR_STOP=1 -qAt -P pager=off -d "$database" "$@"
}

# The privilege statements of pg_dump/pg_restore SQL output on stdin, in its order: the GRANT,
# REVOKE and ALTER DEFAULT PRIVILEGES lines of its ACL and DEFAULT ACL entries (each entry starts
# with a "-- Name: ...; Type: ACL; ..." header), with the SET/RESET SESSION AUTHORIZATION around a
# grant made by a role other than the object's owner. Statements anywhere else (a function body)
# are not privileges of the dump and are not printed.
privilege_statements() {
    privilege_entries | cut -f2-
}

# privilege_statements with the entry each statement belongs to: "<object>; Schema: <schema>"
# (the entry header's name and schema, "TABLE pg_stat_statements; Schema: public"), a tab, the
# statement.
privilege_entries() {
    awk '
        /^-- (Data for )?Name: / {
            acl = ($0 ~ /; Type: (DEFAULT )?ACL; Schema: /)
            key = $0
            sub(/^-- (Data for )?Name: /, "", key)
            sub(/; Owner: .*$/, "", key)
            sub(/; Type: (DEFAULT )?ACL;/, ";", key)
            next
        }
        acl && /^(GRANT|REVOKE|ALTER DEFAULT PRIVILEGES|SET SESSION AUTHORIZATION|RESET SESSION AUTHORIZATION)[ ;]/ { print key "\t" $0 }
    '
}

# Every member of the current database's extensions that has privileges (relations, sequences,
# functions and procedures, types and domains, schemas), plpgsql's left out, with its effective
# ACL (the built-in default when it has none) as aclitem[] text: extension, kind (class, proc,
# type, schema), schema, name, arguments (a function's identity arguments, else empty), acl, and
# for the restore the object as GRANT names it in this session and the entry pg_dump writes its
# ACL under ("<object>; Schema: <schema>", privilege_entries). One definition for the bundle
# writers' record and the restore's comparison with it.
extension_members_select() {
    cat <<'SQL'
SELECT e.extname::text AS extension, m.kind, n.nspname::text AS schema, m.name, m.arguments,
       m.acl::text AS acl, m.object,
       m.dump_object || '; Schema: ' || CASE m.kind WHEN 'schema' THEN '-' ELSE n.nspname::text END AS dump_key
  FROM pg_depend d
  JOIN pg_extension e ON e.oid = d.refobjid
  CROSS JOIN LATERAL (
      SELECT 'class'::text, c.relnamespace, c.relname::text, ''::text,
             coalesce(c.relacl, acldefault(CASE c.relkind WHEN 'S' THEN 's' ELSE 'r' END::"char", c.relowner)),
             CASE c.relkind WHEN 'S' THEN 'SEQUENCE ' ELSE 'TABLE ' END || c.oid::regclass::text,
             CASE c.relkind WHEN 'S' THEN 'SEQUENCE ' ELSE 'TABLE ' END || quote_ident(c.relname)
        FROM pg_class c
       WHERE d.classid = 'pg_class'::regclass AND c.oid = d.objid AND c.relkind IN ('r', 'v', 'm', 'f', 'p', 'S')
      UNION ALL
      SELECT 'proc', p.pronamespace, p.proname::text, pg_get_function_identity_arguments(p.oid),
             coalesce(p.proacl, acldefault('f', p.proowner)),
             CASE p.prokind WHEN 'p' THEN 'PROCEDURE ' ELSE 'FUNCTION ' END || p.oid::regprocedure::text,
             CASE p.prokind WHEN 'p' THEN 'PROCEDURE ' ELSE 'FUNCTION ' END || quote_ident(p.proname)
                 || '(' || pg_get_function_identity_arguments(p.oid) || ')'
        FROM pg_proc p
       WHERE d.classid = 'pg_proc'::regclass AND p.oid = d.objid
      UNION ALL
      SELECT 'type', t.typnamespace, t.typname::text, '', coalesce(t.typacl, acldefault('T', t.typowner)),
             CASE t.typtype WHEN 'd' THEN 'DOMAIN ' ELSE 'TYPE ' END || t.oid::regtype::text,
             'TYPE ' || quote_ident(t.typname)
        FROM pg_type t
       WHERE d.classid = 'pg_type'::regclass AND t.oid = d.objid
      UNION ALL
      SELECT 'schema', s.oid, s.nspname::text, '', coalesce(s.nspacl, acldefault('n', s.nspowner)),
             'SCHEMA ' || quote_ident(s.nspname), 'SCHEMA ' || quote_ident(s.nspname)
        FROM pg_namespace s
       WHERE d.classid = 'pg_namespace'::regclass AND s.oid = d.objid
  ) AS m(kind, namespace, name, arguments, acl, object, dump_object)
  JOIN pg_namespace n ON n.oid = m.namespace
 WHERE d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e' AND e.extname <> 'plpgsql'
SQL
}

# The COPY that prints a bundle's record of its extension members' privileges: CSV with the header
# EXTENSION_MEMBER_ACLS_HEADER, one row per member, in a stable order. <extension> names one the
# bundle's dump leaves out (pg_dump --exclude-extension), whose members are not recorded either.
extension_member_acls_copy_sql() { # [<extension>...]
    local name excluded=""
    for name in "$@"; do
        [[ "$name" =~ ^[a-z_][a-z0-9_]*$ ]] || return 1
        excluded+="${excluded:+, }'${name}'"
    done
    printf 'COPY (SELECT extension, kind, schema, name, arguments, acl FROM (\n%s\n) AS members\n' "$(extension_members_select)"
    printf ' WHERE extension <> ALL (ARRAY[%s]::text[]) ORDER BY 1, 2, 3, 4, 5) TO STDOUT WITH (FORMAT csv, HEADER true);\n' "$excluded"
}

# The CREATE EXTENSION statements of pg_dump/pg_restore SQL output on stdin (its EXTENSION
# entries), in its order.
extension_statements() {
    awk '
        /^-- (Data for )?Name: / { extension = ($0 ~ /; Type: EXTENSION; Schema: /); next }
        extension && /^CREATE EXTENSION / { print }
    '
}

# Reads the backup's privilege statements and CREATE EXTENSION statements once
# (BACKUP_PRIVILEGE_STATEMENTS, BACKUP_EXTENSION_STATEMENTS).
load_backup_privilege_statements() {
    local sql
    if ! sql=$(backup_privilege_sql); then
        log_err "The privileges of the backup's dump could not be read"
        return 1
    fi
    BACKUP_PRIVILEGE_ENTRIES=$(privilege_entries <<<"$sql")
    BACKUP_PRIVILEGE_STATEMENTS=$(cut -f2- <<<"$BACKUP_PRIVILEGE_ENTRIES")
    BACKUP_EXTENSION_STATEMENTS=$(extension_statements <<<"$sql")
    load_backup_extension_member_acls
}

# The bundle's record of its extension members' privileges (BACKUP_EXTENSION_MEMBER_ACLS), when
# the sourcing script reads one (backup_extension_member_acls) and the bundle has it; a bundle
# without one is restored with a warning, once the backup has extensions.
load_backup_extension_member_acls() {
    local record status=0
    BACKUP_EXTENSION_MEMBER_ACLS=""
    BACKUP_EXTENSION_MEMBER_ACLS_STATE=absent
    if declare -F backup_extension_member_acls >/dev/null; then
        record=$(backup_extension_member_acls) || status=$?
        if [ "$status" = 0 ]; then
            if [ "$(head -n 1 <<<"$record")" != "$EXTENSION_MEMBER_ACLS_HEADER" ]; then
                log_err "The backup's record of its extension members' privileges is not one (its first line is not ${EXTENSION_MEMBER_ACLS_HEADER})"
                return 1
            fi
            BACKUP_EXTENSION_MEMBER_ACLS=$record
            BACKUP_EXTENSION_MEMBER_ACLS_STATE=recorded
            return 0
        fi
        if [ "$status" != 3 ]; then
            log_err "The backup's record of its extension members' privileges could not be read"
            return 1
        fi
    fi
    if [ -n "$BACKUP_EXTENSION_STATEMENTS" ]; then
        privilege_warn "The backup carries no record of its extension members' privileges (a bundle written before backups recorded them): the members of its extensions get the privileges this database's default privileges give them at CREATE EXTENSION, which are the source's only if the source's default privileges were the same when it created them"
    fi
}

# The names of the backup's extensions (its CREATE EXTENSION statements), one per line.
backup_extension_names() {
    awk '{ sub(/^CREATE EXTENSION (IF NOT EXISTS )?/, ""); sub(/ .*/, ""); gsub(/"/, ""); print }' \
        <<<"$BACKUP_EXTENSION_STATEMENTS"
}

# psql input that defines, for this session, pg_temp.backup_member_acl (the record),
# pg_temp.backup_extension (the backup's extensions) and pg_temp.target_member (the members of
# those extensions in this database, extension_members_select).
extension_member_acls_setup_sql() {
    printf '%s\n' "CREATE TEMP TABLE backup_member_acl (extension text, kind text, schema text, name text, arguments text, acl text);" \
        "COPY pg_temp.backup_member_acl FROM STDIN WITH (FORMAT csv, HEADER true);"
    printf '%s\n' "$BACKUP_EXTENSION_MEMBER_ACLS" '\.'
    printf '%s\n' "CREATE TEMP TABLE backup_extension (name text);" "COPY pg_temp.backup_extension FROM STDIN;"
    backup_extension_names
    printf '%s\n' '\.'
    printf 'CREATE TEMP VIEW target_member AS SELECT * FROM (\n%s\n) AS members WHERE extension IN (SELECT name FROM pg_temp.backup_extension);\n' \
        "$(extension_members_select)"
}

# The backup's extension members on <database> given the privileges the record holds for them:
# each member whose privileges differ has every grantee's revoked and the record's granted, as the
# owner. Members the record does not name, and named ones the database lacks, are left to
# verify_extension_member_acls.
apply_backup_extension_member_acls() { # <database>
    [ "$BACKUP_EXTENSION_MEMBER_ACLS_STATE" = recorded ] || return 0
    local changed
    if ! changed=$({ extension_member_acls_setup_sql; cat <<'SQL'; } | privilege_sql "$1"
CREATE FUNCTION pg_temp.sorted_acl(acl text) RETURNS text LANGUAGE sql AS $sorted$
  SELECT coalesce(string_agg(item::text, ',' ORDER BY item::text COLLATE "C"), '') FROM unnest(acl::aclitem[]) AS item
$sorted$;
DO $apply$
DECLARE
    member record;
    item record;
BEGIN
    -- aclexplode refuses an empty ACL (an owner who revoked its own privileges too): nullif
    -- makes it NULL, for which aclexplode returns no rows.
    FOR member IN
        SELECT t.object, t.acl::aclitem[] AS current_acl, b.acl::aclitem[] AS backup_acl
          FROM pg_temp.target_member t
          JOIN pg_temp.backup_member_acl b USING (extension, kind, schema, name, arguments)
         WHERE pg_temp.sorted_acl(t.acl) <> pg_temp.sorted_acl(b.acl)
    LOOP
        FOR item IN SELECT DISTINCT grantee FROM aclexplode(nullif(member.current_acl, '{}')) LOOP
            EXECUTE format('REVOKE ALL ON %s FROM %s CASCADE', member.object,
                CASE WHEN item.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(item.grantee)) END);
        END LOOP;
        FOR item IN SELECT grantee, privilege_type, is_grantable FROM aclexplode(nullif(member.backup_acl, '{}')) LOOP
            EXECUTE format('GRANT %s ON %s TO %s%s', item.privilege_type, member.object,
                CASE WHEN item.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(item.grantee)) END,
                CASE WHEN item.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END);
        END LOOP;
    END LOOP;
END
$apply$;
SELECT count(*) FROM pg_temp.target_member t JOIN pg_temp.backup_member_acl b USING (extension, kind, schema, name, arguments)
 WHERE pg_temp.sorted_acl(t.acl) <> pg_temp.sorted_acl(b.acl);
SQL
    ); then
        log_err "The privileges of the backup's extension members could not be set in ${1}"
        return 1
    fi
    log_ok "The backup's extension members in ${1} have the privileges the bundle recorded (${changed:-?} left differing for the check)"
}

# Each of the backup's extension members on <database> has exactly the privileges the record
# holds for it, and the record names every member those extensions have here: one problem per
# line, nothing when they agree.
extension_member_acl_problems() { # <database>
    { extension_member_acls_setup_sql; cat <<'SQL'; } | privilege_sql "$1"
CREATE FUNCTION pg_temp.sorted_acl(acl text) RETURNS text LANGUAGE sql AS $sorted$
  SELECT coalesce(string_agg(item::text, ',' ORDER BY item::text COLLATE "C"), '') FROM unnest(acl::aclitem[]) AS item
$sorted$;
SELECT CASE
           WHEN t.object IS NULL THEN b.kind || ' ' || b.schema || '.' || b.name || '(' || b.arguments || ') of ' || b.extension
               || ' is in the backup''s record but not in this database'
           WHEN b.kind IS NULL THEN t.object || ' of ' || t.extension || ' is not in the backup''s record'
           ELSE t.object || ' grants ' || pg_temp.sorted_acl(t.acl) || ', the backup''s record ' || pg_temp.sorted_acl(b.acl)
       END
  FROM pg_temp.target_member t
  FULL JOIN (SELECT * FROM pg_temp.backup_member_acl WHERE extension IN (SELECT name FROM pg_temp.backup_extension)) b
    ON (b.extension, b.kind, b.schema, b.name, b.arguments) = (t.extension, t.kind, t.schema, t.name, t.arguments)
 WHERE t.object IS NULL OR b.kind IS NULL OR pg_temp.sorted_acl(t.acl) <> pg_temp.sorted_acl(b.acl)
 ORDER BY 1;
SQL
}

# The pg_dump entries ("<object>; Schema: <schema>") of the backup's extension members on
# <database>, one per line.
extension_member_dump_keys() { # <database>
    { extension_member_acls_setup_sql; echo "SELECT dump_key FROM pg_temp.target_member ORDER BY 1;"; } \
        | privilege_sql "$1"
}

# <name> as PostgreSQL writes it as an identifier (quote_ident, the rule pg_dump follows): Study_A
# is "Study_A", study_a stays study_a.
privilege_quote_ident() { # <name>
    privilege_sql postgres -v name="$1" <<<"SELECT quote_ident(:'name');"
}

# The privilege statements on stdin with every " ON DATABASE <from> " made " ON DATABASE <to> "
# (identifiers as quote_ident writes them; taken literally, from the environment, so no character of
# a quoted name is interpreted). Fails when a statement on a database names another one.
map_database_statements() { # <from identifier> <to identifier>
    PRIVILEGE_MAP_FROM=" ON DATABASE $1 " PRIVILEGE_MAP_TO=" ON DATABASE $2 " awk '
        BEGIN { from = ENVIRON["PRIVILEGE_MAP_FROM"]; to = ENVIRON["PRIVILEGE_MAP_TO"] }
        index($0, " ON DATABASE ") {
            i = index($0, from)
            if (i == 0) { other = 1; exit }
            $0 = substr($0, 1, i - 1) to substr($0, i + length(from))
        }
        { print }
        END { exit other }'
}

# The backup's default privileges (its ALTER DEFAULT PRIVILEGES statements) on <database>, in
# dependency order: a statement scoped to a schema <database> does not have yet (one the dump
# creates) is left to pg_restore, which runs every one of them once the dump's schemas exist; it
# cannot change how an extension is created before then, since no extension can be created in a
# schema that does not exist. The database-wide ones and those of existing schemas apply now.
apply_backup_default_privileges() { # <database>
    local statements schemas applicable deferred
    statements=$(awk '/^ALTER DEFAULT PRIVILEGES /' <<<"$BACKUP_PRIVILEGE_STATEMENTS")
    [ -n "$statements" ] || return 0
    if ! schemas=$(privilege_sql "$1" <<<"SELECT quote_ident(nspname) FROM pg_namespace;"); then
        log_err "The schemas of ${1} could not be read"
        return 1
    fi
    if ! applicable=$(python3 -I -c '
import re, sys
ident = r"(?:\"(?:[^\"]|\"\")+\"|[a-z_][a-z0-9_$]*)"
statement = re.compile(r"^ALTER DEFAULT PRIVILEGES FOR ROLE " + ident + r" (?:IN SCHEMA (" + ident + r") )?(?:GRANT|REVOKE) ")
existing = set(sys.argv[1].split("\n"))
for line in sys.stdin:
    match = statement.match(line)
    if match is None:
        sys.exit("unrecognized default-privilege statement: " + line.strip())
    if match.group(1) is None or match.group(1) in existing:
        sys.stdout.write(line)
' "$schemas" <<<"$statements"); then
        log_err "The backup's default privileges could not be read"
        return 1
    fi
    deferred=$(( $(awk 'END { print NR }' <<<"$statements") - $(awk 'NF { n++ } END { print n + 0 }' <<<"$applicable") ))
    if [ -n "$applicable" ] && ! privilege_sql "$1" -1 <<<"$applicable" >/dev/null; then
        log_err "The backup's default privileges could not be applied to ${1}"
        return 1
    fi
    if [ "$deferred" -gt 0 ]; then
        log_ok "The backup's default privileges applied to ${1}; ${deferred} scoped to schemas the dump creates are applied by pg_restore once they exist"
    fi
}

# The backup's extensions on <database> (CREATE EXTENSION IF NOT EXISTS, as the dump has them),
# created under whatever default privileges are in force: apply_backup_default_privileges first;
# then, when the bundle records them, their members get the privileges they had on the source
# (apply_backup_extension_member_acls).
create_backup_extensions() { # <database>
    [ -n "$BACKUP_EXTENSION_STATEMENTS" ] || return 0
    if ! privilege_sql "$1" -1 <<<"$BACKUP_EXTENSION_STATEMENTS" >/dev/null; then
        log_err "The backup's extensions could not be created in ${1}"
        return 1
    fi
    log_ok "The backup's extensions created in ${1} under its default privileges"
    apply_backup_extension_member_acls "$1"
}

# The statements of privilege_entries output on stdin whose entry is not one of <keys> (one per
# line).
without_entries() { # <keys>
    awk -F '\t' 'NR == FNR { if ($0 != "") skip[$0] = 1; next } !($1 in skip) { sub(/^[^\t]*\t/, ""); print }' \
        <(printf '%s\n' "$1") -
}

# The roles the backup's privilege statements grant to, revoke from or grant as, and those its
# record of extension members' privileges names, one per line, PUBLIC left out.
backup_privilege_roles() {
    python3 -I -c '
import re, sys
ident = r"(\"(?:[^\"]|\"\")+\"|[A-Za-z_][A-Za-z0-9_$]*)"
patterns = (" TO " + ident + "(?: WITH GRANT OPTION)?;$", " FROM " + ident + ";$",
            "^ALTER DEFAULT PRIVILEGES FOR ROLE " + ident + " ", "^SET SESSION AUTHORIZATION " + ident + ";$")
names = set()
for line in sys.stdin:
    for pattern in patterns:
        for name in re.findall(pattern, line.rstrip("\n")):
            if name.startswith("\""):
                names.add(name[1:-1].replace("\"\"", "\""))
            elif name.upper() != "PUBLIC":
                names.add(name.lower())
# The record: aclitem[] text, each item grantee=privileges/grantor, a role name in double quotes
# (doubled inside) when it needs them and the item itself array-quoted (backslash escapes) then.
def array_items(text):
    body, items, i = text[1:-1], [], 0
    while i < len(body):
        if body[i] == "\"":
            i, item = i + 1, ""
            while body[i] != "\"":
                if body[i] == "\\":
                    i += 1
                item, i = item + body[i], i + 1
            i += 1
        else:
            end = body.find(",", i)
            end = len(body) if end < 0 else end
            item, i = body[i:end], end
        items.append(item)
        i += 1
    return items
def role(text, i):
    if i < len(text) and text[i] == "\"":
        name, i = "", i + 1
        while True:
            if text[i] == "\"":
                if i + 1 < len(text) and text[i + 1] == "\"":
                    name, i = name + "\"", i + 2
                    continue
                return name, i + 1
            name, i = name + text[i], i + 1
    end = i
    while end < len(text) and text[end] not in "=/":
        end += 1
    return text[i:end], end
if len(sys.argv) > 1 and sys.argv[1]:
    import csv, io
    for row in csv.DictReader(io.StringIO(sys.argv[1])):
        for item in array_items(row["acl"]):
            grantee, i = role(item, 0)
            i = item.index("/", i)
            grantor, _ = role(item, i + 1)
            names.update(name for name in (grantee, grantor) if name)
print("\n".join(sorted(names)))
' "$BACKUP_EXTENSION_MEMBER_ACLS" <<<"$BACKUP_PRIVILEGE_STATEMENTS"
}

# Every role the backup's privileges name exists in this cluster. Run before anything changes:
# pg_restore --exit-on-error stops at the first GRANT to a role the cluster lacks, after the
# target has been replaced.
verify_backup_privilege_roles() {
    local roles role found missing=()
    if ! roles=$(backup_privilege_roles); then
        log_err "The roles named by the backup's privileges could not be read"
        return 1
    fi
    while IFS= read -r role; do
        [ -n "$role" ] || continue
        if ! found=$(privilege_sql postgres -v role="$role" <<<"SELECT count(*) FROM pg_roles WHERE rolname = :'role';"); then
            log_err "Unable to look up role ${role}"
            return 1
        fi
        [ "$found" = 1 ] || missing+=("$role")
    done <<<"$roles"
    if [ "${#missing[@]}" -gt 0 ]; then
        log_err "The backup grants privileges to role(s) ${missing[*]}, which this PostgreSQL cluster does not have: roles are cluster-wide and not part of the dump (chronicle_app and chronicle_admin come from init-db-roles.sql at first initialization). Create them and run the restore again"
        return 1
    fi
    log_ok "Every role the backup's privileges name exists ($(tr '\n' ' ' <<<"$roles" | sed 's/ $//'))"
}

# A target database that was initialized before the restore (its first-start scripts ran
# init-db-roles.sql) back to PostgreSQL's built-in privileges, so the dump's objects are created
# with none and the dump's statements give them exactly the backup's: every default privilege
# scoped to a schema (ALTER DEFAULT PRIVILEGES ... IN SCHEMA) revoked; every database-wide one (no
# IN SCHEMA, which replaces the built-in default for that role and object type rather than adding
# to it) returned to the built-in default: what other roles hold revoked and the built-in
# privileges (acldefault: the owner's, and PUBLIC's EXECUTE on functions and USAGE on types)
# granted back, which removes the entry; the public schema's ACL back to its initial one, the
# database's back to the built-in default. Checks the result.
reset_target_privileges() { # <database>
    if ! privilege_sql "$1" -v target="$1" >/dev/null <<'SQL'
DO $reset$
DECLARE
    entry record;
    grantee_name text;
BEGIN
    FOR entry IN
        SELECT d.defaclrole, d.defaclnamespace, a.grantee,
               CASE d.defaclobjtype WHEN 'r' THEN 'TABLES' WHEN 'S' THEN 'SEQUENCES' WHEN 'f' THEN 'FUNCTIONS'
                                    WHEN 'T' THEN 'TYPES' WHEN 'n' THEN 'SCHEMAS' WHEN 'L' THEN 'LARGE OBJECTS' END AS objects
          FROM pg_default_acl d, LATERAL aclexplode(d.defaclacl) a
         WHERE d.defaclnamespace <> 0
    LOOP
        grantee_name := CASE WHEN entry.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(entry.grantee)) END;
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %s REVOKE ALL ON %s FROM %s',
                       pg_get_userbyid(entry.defaclrole), entry.defaclnamespace::regnamespace, entry.objects, grantee_name);
    END LOOP;
    FOR entry IN
        SELECT d.defaclrole, a.grantee, a.privilege_type,
               CASE d.defaclobjtype WHEN 'r' THEN 'TABLES' WHEN 'S' THEN 'SEQUENCES' WHEN 'f' THEN 'FUNCTIONS'
                                    WHEN 'T' THEN 'TYPES' WHEN 'n' THEN 'SCHEMAS' WHEN 'L' THEN 'LARGE OBJECTS' END AS objects
          FROM pg_default_acl d, LATERAL aclexplode(d.defaclacl) a
         WHERE d.defaclnamespace = 0
           AND (a.grantee, a.privilege_type) NOT IN (
               SELECT b.grantee, b.privilege_type
                 FROM aclexplode(acldefault(CASE d.defaclobjtype WHEN 'S' THEN 's' ELSE d.defaclobjtype END, d.defaclrole)) b)
    LOOP
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I REVOKE %s ON %s FROM %s',
                       pg_get_userbyid(entry.defaclrole), entry.privilege_type, entry.objects,
                       CASE WHEN entry.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(entry.grantee)) END);
    END LOOP;
    FOR entry IN
        SELECT d.defaclrole, b.grantee, b.privilege_type,
               CASE d.defaclobjtype WHEN 'r' THEN 'TABLES' WHEN 'S' THEN 'SEQUENCES' WHEN 'f' THEN 'FUNCTIONS'
                                    WHEN 'T' THEN 'TYPES' WHEN 'n' THEN 'SCHEMAS' WHEN 'L' THEN 'LARGE OBJECTS' END AS objects
          FROM pg_default_acl d,
               LATERAL aclexplode(acldefault(CASE d.defaclobjtype WHEN 'S' THEN 's' ELSE d.defaclobjtype END, d.defaclrole)) b
         WHERE d.defaclnamespace = 0
    LOOP
        EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I GRANT %s ON %s TO %s',
                       pg_get_userbyid(entry.defaclrole), entry.privilege_type, entry.objects,
                       CASE WHEN entry.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(entry.grantee)) END);
    END LOOP;
    FOR entry IN
        SELECT DISTINCT a.grantee FROM pg_namespace n, LATERAL aclexplode(n.nspacl) a
         WHERE n.nspname = 'public'
           AND a.grantee NOT IN (SELECT i.grantee FROM pg_init_privs p, LATERAL aclexplode(p.initprivs) i
                                  WHERE p.classoid = 'pg_namespace'::regclass AND p.objoid = 'public'::regnamespace)
    LOOP
        EXECUTE format('REVOKE ALL ON SCHEMA public FROM %s',
                       CASE WHEN entry.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(entry.grantee)) END);
    END LOOP;
    FOR entry IN
        SELECT DISTINCT a.grantee FROM pg_database d, LATERAL aclexplode(d.datacl) a
         WHERE d.datname = current_database() AND a.grantee <> d.datdba
    LOOP
        EXECUTE format('REVOKE ALL ON DATABASE %I FROM %s', current_database(),
                       CASE WHEN entry.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(entry.grantee)) END);
    END LOOP;
    IF (SELECT datacl IS NOT NULL FROM pg_database WHERE datname = current_database()) THEN
        EXECUTE format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO PUBLIC', current_database());
    END IF;
    IF EXISTS (SELECT 1 FROM pg_default_acl) THEN
        RAISE EXCEPTION 'default privileges remain after the reset';
    END IF;
    IF (SELECT array(SELECT x::text FROM unnest(coalesce(n.nspacl, acldefault('n', n.nspowner))) x ORDER BY 1)
          FROM pg_namespace n WHERE n.nspname = 'public')
       IS DISTINCT FROM
       (SELECT array(SELECT x::text FROM unnest(p.initprivs) x ORDER BY 1)
          FROM pg_init_privs p WHERE p.classoid = 'pg_namespace'::regclass AND p.objoid = 'public'::regnamespace) THEN
        RAISE EXCEPTION 'the public schema''s privileges are not its initial ones after the reset';
    END IF;
    IF (SELECT array(SELECT x::text FROM unnest(coalesce(datacl, acldefault('d', datdba))) x ORDER BY 1)
          FROM pg_database WHERE datname = current_database())
       IS DISTINCT FROM
       (SELECT array(SELECT x::text FROM unnest(acldefault('d', datdba)) x ORDER BY 1)
          FROM pg_database WHERE datname = current_database()) THEN
        RAISE EXCEPTION 'the database''s privileges are not the built-in default after the reset';
    END IF;
END
$reset$;
SQL
    then
        log_err "The privileges ${1} was initialized with could not be reset to PostgreSQL's defaults before the restore"
        return 1
    fi
    log_ok "Default privileges, public schema and database privileges of ${1} reset to PostgreSQL's built-in ones"
}

# The backup database's own privileges (CONNECT, TEMPORARY, CREATE) on <database>: the
# statements pg_restore --create would run. They name the backup's database, <backup database>
# (default <database>), as pg_dump writes it (quote_ident: "Study_A" for Study_A), and are applied
# to <database> (a restore drill's scratch database takes them in its own name).
apply_backup_database_privileges() { # <database> [<backup database>]
    local statements from to
    statements=$(awk '/ ON DATABASE /' <<<"$BACKUP_PRIVILEGE_STATEMENTS")
    if [ -z "$statements" ]; then
        log_ok "The backup's database has PostgreSQL's default database privileges, as ${1} has"
        return 0
    fi
    if ! from=$(privilege_quote_ident "${2:-$1}") || ! to=$(privilege_quote_ident "$1"); then
        log_err "The database names ${2:-$1} and ${1} could not be quoted as identifiers"
        return 1
    fi
    if ! statements=$(map_database_statements "$from" "$to" <<<"$statements"); then
        log_err "The backup's database privileges are those of another database than ${2:-$1}"
        return 1
    fi
    if ! privilege_sql postgres -1 <<<"$statements" >/dev/null; then
        log_err "The backup's database privileges could not be applied to ${1}"
        return 1
    fi
    log_ok "Database privileges of the backup applied to ${1}"
}

# The restored <database>'s privileges are the backup's: the privilege statements pg_dump writes
# for it now are the ones the backup's dump holds, statement for statement. An extension the
# backup's dump leaves out (a Hetzner bundle is taken with --exclude-extension=pg_tde) is left out
# here too: the target's own first start created it. The backup's statements on its own database,
# <backup database> (default <database>), are compared as statements on <database>. Run right
# after pg_restore and apply_backup_database_privileges, before anything else may change them.
verify_restored_privileges_equal_backup() { # <database> [<backup database>]
    local restored live extension exclude=() expected from to
    if ! from=$(privilege_quote_ident "${2:-$1}") || ! to=$(privilege_quote_ident "$1") \
        || ! expected=$(map_database_statements "$from" "$to" <<<"$BACKUP_PRIVILEGE_STATEMENTS"); then
        log_err "The backup's database privileges are not those of ${2:-$1}"
        return 1
    fi
    if ! live=$(privilege_sql "$1" <<<"SELECT extname FROM pg_extension WHERE extname <> 'plpgsql' ORDER BY 1;"); then
        log_err "The extensions of the restored ${1} could not be read"
        return 1
    fi
    while IFS= read -r extension; do
        [ -n "$extension" ] || continue
        awk -v name="$extension" '
            { sub(/^CREATE EXTENSION (IF NOT EXISTS )?/, ""); sub(/ .*/, ""); gsub(/"/, "") }
            $0 == name { found = 1 } END { exit !found }
        ' <<<"$BACKUP_EXTENSION_STATEMENTS" || exclude+=("--exclude-extension=${extension}")
    done <<<"$live"
    if ! restored=$(privilege_exec pg_dump --create --schema-only ${exclude[@]+"${exclude[@]}"} -d "$1"); then
        log_err "The privileges of the restored ${1} could not be read"
        return 1
    fi
    if [ "$BACKUP_EXTENSION_MEMBER_ACLS_STATE" = recorded ]; then
        # The extension members' privileges are checked against the bundle's record; their dump
        # statements, relative to each cluster's creation-time privileges, are left out on both
        # sides.
        local keys problems
        if ! keys=$(extension_member_dump_keys "$1") || ! problems=$(extension_member_acl_problems "$1"); then
            log_err "The privileges of the extension members of the restored ${1} could not be read"
            return 1
        fi
        if [ -n "$problems" ]; then
            log_err "Restore postcondition failed: the extension members of the restored ${1} do not have the privileges the backup recorded: $(tr '\n' ';' <<<"$problems" | sed 's/;$//; s/;/; /g')"
            return 1
        fi
        restored=$(privilege_entries <<<"$restored" | without_entries "$keys")
        if ! expected=$(without_entries "$keys" <<<"$BACKUP_PRIVILEGE_ENTRIES" | map_database_statements "$from" "$to"); then
            log_err "The backup's database privileges are not those of ${2:-$1}"
            return 1
        fi
        log_ok "The extension members of the restored ${1} have the privileges the backup recorded"
    else
        restored=$(privilege_statements <<<"$restored")
    fi
    if [ "$restored" != "$expected" ]; then
        log_err "Restore postcondition failed: the privileges of the restored ${1} are not the backup's"
        diff <(printf '%s\n' "$expected") <(printf '%s\n' "$restored") | sed -n '/^[<>]/p' \
            | sed 's/^</  backup only:  /; s/^>/  restored only:/' >&2 || true
        return 1
    fi
    log_ok "The restored ${1} has the backup's privileges ($(awk 'END { print NR }' <<<"$restored") privilege statements)"
}

# The roles whose privileges <role> can use, as a pg_temp function: the role itself, whose
# has_*_privilege answer already counts what it inherits (memberships with INHERIT), and every role
# it can SET ROLE to (pg_has_role SET), whose own answer counts what that one inherits. A membership
# with both INHERIT and SET disabled gives neither, and is not followed. PUBLIC is itself alone.
# One definition for every check of what a role can do: restore-privileges.sh's runtime-role
# checks and docker/drill-privileges.sh.
usable_roles_sql() {
    cat <<'SQL'
CREATE FUNCTION pg_temp.usable_roles(role_name text) RETURNS TABLE (name text) LANGUAGE sql STABLE AS $usable$
    SELECT role_name
    UNION
    SELECT r.rolname::text FROM pg_roles r
     WHERE lower(role_name) <> 'public' AND pg_has_role(role_name::name, r.oid, 'SET')
$usable$;
SQL
}

# The statistics reset V17 revokes (server V17__index_foreign_keys.sql: EXECUTE on
# pg_stat_statements_reset from PUBLIC, chronicle_app and chronicle_admin), as a pg_temp function
# returning one problem per runtime role that can execute one of the pg_stat_statements
# extension's own pg_stat_statements_reset functions in <database> (a same-named function outside
# the extension is not the reset): itself, through PUBLIC or a role it inherits, or as a role it
# can SET ROLE to (usable_roles_sql; one granted EXECUTE by the backup, such as a monitoring role).
# Not a row of the init-db-roles.sql list: that file does not revoke it.
runtime_reset_violations_sql() {
    usable_roles_sql
    cat <<'SQL'
CREATE FUNCTION pg_temp.runtime_reset_violations() RETURNS TABLE (problem text) LANGUAGE sql AS $violations$
    SELECT runtime.name || CASE WHEN via.name <> runtime.name THEN ' (through ' || via.name || ')' ELSE '' END
           || ' can execute ' || p.oid::regprocedure::text
      FROM unnest(ARRAY['chronicle_app', 'chronicle_admin']) AS runtime(name)
      JOIN pg_roles self ON self.rolname = runtime.name
      CROSS JOIN LATERAL pg_temp.usable_roles(runtime.name) AS via
      JOIN pg_extension e ON e.extname = 'pg_stat_statements'
      JOIN pg_depend d ON d.refclassid = 'pg_extension'::regclass AND d.refobjid = e.oid
                      AND d.classid = 'pg_proc'::regclass AND d.deptype = 'e'
      JOIN pg_proc p ON p.oid = d.objid AND p.proname = 'pg_stat_statements_reset'
     WHERE has_function_privilege(via.name, p.oid, 'EXECUTE')
$violations$;
SQL
}

# No runtime role can reset the statistics of <database> (runtime_reset_violations_sql). The
# restore rehearsal runs this on the dump's schema before anything changes.
verify_runtime_roles_cannot_reset_statistics() { # <phase> <database>
    local violations
    if ! violations=$({ runtime_reset_violations_sql; echo "SELECT string_agg(problem, '; ' ORDER BY problem) FROM pg_temp.runtime_reset_violations();"; } \
            | privilege_sql "$2"); then
        log_err "${1} statistics-reset privilege query failed"
        return 1
    fi
    if [ -n "$violations" ]; then
        log_err "${1} runtime-role privileges are wrong: ${violations}"
        return 1
    fi
    log_ok "${1} no runtime role can execute pg_stat_statements_reset, itself, through a role it inherits or as one it can SET ROLE to"
}

# What the application's runtime role needs and must not have, checked on <database> as it will
# serve, independently of what the backup carried. chronicle_app connects to the database, uses
# the public schema and reads the application's tables: each of the schema anchor tables is read
# with SET ROLE chronicle_app (LIMIT 0: PostgreSQL checks the privilege before it reads a row).
# And every privilege docker/init-db-roles.sql revokes stays revoked, one (kind, object, role,
# privileges) row per revoke, held by the role itself (with what it inherits) or by a role it can
# SET ROLE to (usable_roles_sql), and V17's revoke of pg_stat_statements_reset
# (runtime_reset_violations_sql): CREATE in the public schema, the participant token key, the
# append-only audit trails, withdrawal receipts, the deletion-audit outbox, the settings
# revisions, the restore receipts and the revision recorder. init-db-roles.sql owns the list:
# tests/quality/test_runtime_role_revokes.py fails when a row is missing or one is not revoked
# there. A table or function a schema does not have yet is not checked.
verify_runtime_role_privileges() { # <phase> <database>
    local violations
    if ! violations=$({ runtime_reset_violations_sql; cat <<'SQL'; } | privilege_sql "$2" -v target="$2"
SELECT string_agg(problem, '; ' ORDER BY problem) FROM (
    SELECT 'chronicle_app cannot connect to the database' AS problem
     WHERE NOT has_database_privilege('chronicle_app', :'target', 'CONNECT')
    UNION ALL
    SELECT role_name || ' lacks USAGE on schema public'
      FROM unnest(ARRAY['chronicle_app', 'chronicle_admin']) AS role_name
     WHERE NOT has_schema_privilege(role_name, 'public', 'USAGE')
    UNION ALL
    SELECT 'chronicle_app lacks SELECT on ' || table_name
      FROM unnest(ARRAY['studies', 'study_participants', 'candidates', 'devices', 'android_sensor_data']) AS table_name
     WHERE to_regclass('public.' || table_name) IS NULL
        OR NOT has_table_privilege('chronicle_app', to_regclass('public.' || table_name), 'SELECT')
    UNION ALL
    SELECT forbidden.role_name || CASE WHEN via.name <> forbidden.role_name THEN ' (through ' || via.name || ')' ELSE '' END
           || ' holds one of ' || privileges || ' on ' || kind || ' ' || object_name
      FROM (VALUES
        ('schema', 'public', 'public', 'CREATE'),
        ('schema', 'public', 'chronicle_app', 'CREATE'),
        ('schema', 'public', 'chronicle_admin', 'CREATE'),
        ('table', 'chronicle_participant_token_key', 'public', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN'),
        ('table', 'chronicle_participant_token_key', 'chronicle_app', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN'),
        ('table', 'chronicle_participant_token_key', 'chronicle_admin', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN'),
        ('table', 'participant_token_keys', 'public', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN'),
        ('table', 'participant_token_keys', 'chronicle_app', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN'),
        ('table', 'participant_token_keys', 'chronicle_admin', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN'),
        ('table', 'audit_logs', 'chronicle_app', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'audit_logs', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'audit', 'chronicle_app', 'SELECT,UPDATE,DELETE,TRUNCATE'),
        ('table', 'audit', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'audit_buffer', 'chronicle_app', 'SELECT,UPDATE,DELETE,TRUNCATE'),
        ('table', 'audit_buffer', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'study_settings_audit', 'chronicle_app', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'study_settings_audit', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'participant_collection_acknowledgment', 'chronicle_app', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'participant_collection_acknowledgment', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'mobile_withdrawal_requests', 'chronicle_app', 'UPDATE,DELETE,TRUNCATE'),
        ('table', 'mobile_withdrawal_requests', 'chronicle_admin', 'INSERT,UPDATE,DELETE,TRUNCATE'),
        ('table', 'data_deletion_audit_outbox', 'chronicle_app', 'DELETE,TRUNCATE'),
        ('table', 'data_collection_settings_revisions', 'chronicle_app', 'INSERT,UPDATE,DELETE,TRUNCATE'),
        ('table', 'data_collection_settings_revisions', 'chronicle_admin', 'INSERT,UPDATE,DELETE,TRUNCATE'),
        ('table', 'restore_continuity_reconciliations', 'chronicle_app', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN'),
        ('table', 'restore_continuity_reconciliations', 'chronicle_admin', 'INSERT,UPDATE,DELETE,TRUNCATE'),
        ('function', 'record_data_collection_settings_revision()', 'chronicle_app', 'EXECUTE'),
        ('function', 'record_data_collection_settings_revision()', 'chronicle_admin', 'EXECUTE')
      ) AS forbidden(kind, object_name, role_name, privileges)
      -- The role itself (what it inherits included) and every role it can SET ROLE to
      -- (usable_roles_sql; chronicle_app is NOINHERIT, so a role granted to it with SET is the
      -- second kind) hold what it can use.
      CROSS JOIN LATERAL pg_temp.usable_roles(forbidden.role_name) AS via
     WHERE CASE kind
         WHEN 'schema' THEN has_schema_privilege(via.name, object_name, privileges)
         WHEN 'table' THEN to_regclass('public.' || object_name) IS NOT NULL
                       AND has_table_privilege(via.name, to_regclass('public.' || object_name), privileges)
         WHEN 'function' THEN to_regprocedure('public.' || object_name) IS NOT NULL
                       AND has_function_privilege(via.name, to_regprocedure('public.' || object_name), privileges)
     END
    UNION ALL
    SELECT problem FROM pg_temp.runtime_reset_violations()
) AS found;
SQL
    ); then
        log_err "${1} runtime-role privilege query failed"
        return 1
    fi
    if [ -n "$violations" ]; then
        log_err "${1} runtime-role privileges are wrong: ${violations}"
        return 1
    fi
    if ! privilege_sql "$2" >/dev/null <<'SQL'
BEGIN;
SET LOCAL ROLE chronicle_app;
SELECT FROM public.studies LIMIT 0;
SELECT FROM public.study_participants LIMIT 0;
SELECT FROM public.candidates LIMIT 0;
SELECT FROM public.devices LIMIT 0;
SELECT FROM public.android_sensor_data LIMIT 0;
ROLLBACK;
SQL
    then
        log_err "${1} chronicle_app cannot read the application's tables"
        return 1
    fi
    log_ok "${1} runtime-role privileges verified: chronicle_app reads the application's tables, and what init-db-roles.sql revokes stays revoked"
}
