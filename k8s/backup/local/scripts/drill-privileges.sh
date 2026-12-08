# shellcheck shell=bash
# The privileges of a restore drill's scratch database: what the restore drills
# (docker/restore-drill.sh, docker/quarterly-restore-drill.sh, k8s/backup/local/scripts/restore-drill.sh)
# and the DR test's restore (tests/security/backup-dr-test.sh) add to docker/restore-privileges.sh,
# sourced after it. The Kubernetes drill's ConfigMap carries both files as generated copies in
# k8s/backup/local/scripts/: after changing either, run python3 scripts/generate-k8s-restore-helpers.py.
#
# A drill restores the backup into a database named differently from the one the backup was taken
# of, so the backup's own database privileges (CONNECT, TEMPORARY, CREATE: pg_dump writes them as
# GRANT/REVOKE ... ON DATABASE <source>) are taken onto the scratch database:
# read_backup_source_database names the source for apply_backup_database_privileges and
# verify_restored_privileges_equal_backup. Matching privilege statements do not make matching
# privileges: a role on the target that inherits another role's grants or can SET ROLE to it, or a
# predefined role such as pg_read_all_data, holds more than the backup's ACLs give it.
# verify_effective_privileges then checks, for every role the backup's privileges name, the runtime
# roles and PUBLIC, that what each can actually use on every database, schema, relation and
# function of the scratch database and every column of its relations (has_*_privilege and
# has_column_privilege of the role and of every role it is a member of) is exactly what the
# restored ACLs grant it or PUBLIC: EXECUTE on V17's pg_stat_statements_reset included. A superuser bypasses every ACL and is reported, not compared;
# chronicle_app and chronicle_admin must not be one. A Chronicle backup's tables are tde_heap, which
# pg_tde refuses to create without a principal key: set_drill_tde_key gives the scratch database a
# throwaway one.
#
# Uses what restore-privileges.sh uses (privilege_exec, backup_privilege_sql, log_ok, log_err) and
# BACKUP_PRIVILEGE_STATEMENTS, BACKUP_EXTENSION_STATEMENTS, backup_privilege_roles,
# privilege_quote_ident and map_database_statements from it.

# The roles chronicle's init-db-roles.sql creates on every deployment: the application's runtime roles.
DRILL_RUNTIME_ROLES=(chronicle_app chronicle_admin)

# The database the backup was taken of (the CREATE DATABASE of backup_privilege_sql), as
# PostgreSQL stores its name, in DRILL_SOURCE_DATABASE: apply_backup_database_privileges and
# verify_restored_privileges_equal_backup take the backup's database privileges from it onto the
# scratch database with it as their second argument. Checked before the scratch database is
# created: each of those privileges is on that database. A backup without database privileges
# needs no name (DRILL_SOURCE_DATABASE empty).
DRILL_SOURCE_DATABASE=""
read_backup_source_database() {
    local sql statements from
    statements=$(awk '/ ON DATABASE /' <<<"$BACKUP_PRIVILEGE_STATEMENTS")
    [ -n "$statements" ] || return 0
    if ! sql=$(backup_privilege_sql) || ! DRILL_SOURCE_DATABASE=$(python3 -I -c '
import re, sys
ident = r"(\"(?:[^\"]|\"\")+\"|[A-Za-z_][A-Za-z0-9_$]*)"
created = re.findall(r"^CREATE DATABASE " + ident + r" ", sys.stdin.read(), re.M)
if len(created) != 1:
    sys.exit(1)
token = created[0]
print(token[1:-1].replace("\"\"", "\"") if token.startswith("\"") else token.lower())
' <<<"$sql"); then
        log_err "The backup does not name the one database it was taken of"
        return 1
    fi
    if ! from=$(privilege_quote_ident "$DRILL_SOURCE_DATABASE") \
        || ! map_database_statements "$from" "$from" <<<"$statements" >/dev/null; then
        log_err "The backup's database privileges are not all on its database ${DRILL_SOURCE_DATABASE}"
        return 1
    fi
    log_ok "The backup's database privileges are those of its database ${DRILL_SOURCE_DATABASE}"
}

# The scratch resources of a Docker drill, in the PostgreSQL container it drills: a work directory
# (the staged dump, DRILL_DUMP, and the scratch database's keyring, DRILL_KEYRING) and the scratch
# database, DRILL_DB. Several drills can run at once on one cluster, so each run creates its own
# under a random name, exclusively (mkdir, CREATE DATABASE), with a new name on a collision, and
# DRILL_WORKDIR and DRILL_DB are set only once this run has created them: release_drill_resources
# removes those and nothing else, so a refused or failed run never removes another run's. The
# caller defines CONTAINER, DB_USER and drill_sql <database> <sql> (psql there as the database
# owner, through postgres_exec).
DRILL_WORKDIR=""
DRILL_DUMP=""
DRILL_KEYRING=""
DRILL_DB=""
# Set when the scratch database could not be dropped: the database and the work directory, which
# holds its key, are kept for the operator, and release_drill_resources does nothing more.
DRILL_KEPT=""

# COMMAND in the PostgreSQL container as DB_USER over TCP with the container's password, as
# backup-chronicle.sh connects (pg_hba-ssl.conf asks every connection for it). -i: with stdin.
# shellcheck disable=SC2016 # expanded by the container's shell
DRILL_POSTGRES_ENV='export PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is unavailable}" PGHOST=127.0.0.1 PGUSER="$1"; shift; exec "$@"'
postgres_exec() { # [-i] <command...>
    local stdin=()
    if [ "${1:-}" = -i ]; then
        stdin=(-i)
        shift
    fi
    docker exec ${stdin[@]+"${stdin[@]}"} "$CONTAINER" sh -euc "$DRILL_POSTGRES_ENV" \
        chronicle-postgres-command "$DB_USER" "$@"
}

# <word...> as one shell command line an operator can paste: each word that is not plain is
# single-quoted.
drill_shell_words() { # <word...>
    local word quoted=()
    for word in "$@"; do
        if [[ "$word" =~ ^[A-Za-z0-9_./:=@%+,-]+$ ]]; then
            quoted+=("$word")
        else
            quoted+=("'${word//\'/\'\\\'\'}'")
        fi
    done
    printf '%s' "${quoted[*]}"
}

drill_random_name() {
    od -An -N8 -tx1 /dev/urandom | tr -d ' \n'
}

# A work directory of this run's own in the container (created by the server's OS user, postgres,
# which writes the keyring there), and <host file> streamed into it as the dump (never over an
# existing file).
stage_drill_dump() { # <host file>
    local attempt directory
    for attempt in 1 2 3 4 5; do
        directory=/tmp/chronicle-drill-$(drill_random_name)
        if docker exec -u postgres "$CONTAINER" mkdir -m 0700 "$directory" 2>/dev/null; then
            DRILL_WORKDIR=$directory
            break
        fi
        if ! docker exec "$CONTAINER" test -e "$directory" 2>/dev/null; then
            log_err "A drill work directory could not be created in ${CONTAINER}"
            return 1
        fi
        log "Drill work directory ${directory} exists (attempt ${attempt}); choosing another name"
    done
    if [ -z "$DRILL_WORKDIR" ]; then
        log_err "No unused drill work directory name in ${CONTAINER} after 5 attempts"
        return 1
    fi
    DRILL_DUMP=$DRILL_WORKDIR/database.dump
    # shellcheck disable=SC2034 # the drills pass it to set_drill_tde_key
    DRILL_KEYRING=$DRILL_WORKDIR/keyring.per
    # shellcheck disable=SC2016 # expanded by the container's shell
    if ! docker exec -i -u postgres "$CONTAINER" sh -euc 'umask 077; set -C; cat >"$1"' stage-drill-dump "$DRILL_DUMP" <"$1"; then
        log_err "The dump could not be staged at ${DRILL_DUMP}"
        return 1
    fi
}

# A scratch database of this run's own, owned by <owner>: CREATE DATABASE under a random name,
# another name when one already exists.
create_drill_database() { # <owner>
    local attempt name output
    for attempt in 1 2 3 4 5; do
        name=chronicle_drill_$(drill_random_name)
        if output=$(drill_sql postgres "CREATE DATABASE ${name} OWNER ${1};" 2>&1); then
            DRILL_DB=$name
            log_ok "Drill database ${DRILL_DB} created"
            return 0
        fi
        if ! grep -q 'already exists' <<<"$output"; then
            log_err "The drill database could not be created: ${output}"
            return 1
        fi
        log "Database ${name} exists (attempt ${attempt}); choosing another name"
    done
    log_err "No unused drill database name after 5 attempts"
    return 1
}

# Removes what this run created: its scratch database, then, once that is dropped, its work
# directory (the scratch database's key is in it). When the DROP fails (a connection to the
# database remains, say), both are kept: the database stays readable with its key, the operator is
# told both names and the command that finishes the cleanup (the same DROP, then the removal), and
# release_drill_resources returns nonzero now and on every later call, so the drill fails.
release_drill_resources() {
    local output finish
    [ -z "$DRILL_KEPT" ] || return 1
    if [ -n "$DRILL_DB" ]; then
        if output=$(drill_sql postgres "DROP DATABASE IF EXISTS ${DRILL_DB};" 2>&1); then
            log "Drill database ${DRILL_DB} dropped"
            DRILL_DB=""
        else
            DRILL_KEPT=1
            finish=$(drill_shell_words docker exec "$CONTAINER" sh -euc "$DRILL_POSTGRES_ENV" \
                chronicle-postgres-command "$DB_USER" psql -X -v ON_ERROR_STOP=1 -d postgres \
                -c "DROP DATABASE IF EXISTS ${DRILL_DB};")
            if [ -n "$DRILL_WORKDIR" ]; then
                finish+=" && $(drill_shell_words docker exec -u root "$CONTAINER" rm -rf -- "$DRILL_WORKDIR")"
            fi
            log_err "Drill database ${DRILL_DB} could not be dropped: ${output}"
            log_err "Kept in container ${CONTAINER}: database ${DRILL_DB} and work directory ${DRILL_WORKDIR:-(none)}, which holds its key. Once nothing is connected to ${DRILL_DB}, finish the cleanup with this command:"
            printf '%s\n' "$finish" >&2
            return 1
        fi
    fi
    if [ -n "$DRILL_WORKDIR" ]; then
        if docker exec -u root "$CONTAINER" rm -rf -- "$DRILL_WORKDIR" 2>/dev/null; then
            DRILL_WORKDIR=""
        else
            log_err "Drill work directory ${DRILL_WORKDIR} could not be removed from ${CONTAINER}"
            return 1
        fi
    fi
}

# Gives <database> a principal key of its own (a file key provider at <keyring file>, inside the
# PostgreSQL server's filesystem) when the backup creates pg_tde, so pg_restore can create its
# tde_heap tables there. Creates pg_tde under whatever default privileges are in force, as
# migrate-tde.sh does on a restore: apply_backup_default_privileges first. The keyring file is the
# caller's to remove after the database is dropped.
set_drill_tde_key() { # <database> <keyring file>
    grep -E '^CREATE EXTENSION (IF NOT EXISTS )?pg_tde ' >/dev/null <<<"$BACKUP_EXTENSION_STATEMENTS" || return 0
    if ! privilege_sql "$1" -v keyring="$2" >/dev/null <<'SQL'
CREATE EXTENSION IF NOT EXISTS pg_tde WITH SCHEMA public;
SELECT pg_tde_add_database_key_provider_file('chronicle-drill', :'keyring');
SELECT pg_tde_create_key_using_database_key_provider('chronicle-drill-key', 'chronicle-drill');
SELECT pg_tde_set_key_using_database_key_provider('chronicle-drill-key', 'chronicle-drill');
SQL
    then
        log_err "A principal key for ${1} could not be set"
        return 1
    fi
    log_ok "${1} has a principal key of its own for the backup's tde_heap tables"
}

# What each relevant role can do on every object of the current database, against what the ACLs
# grant it: one line per privilege where they differ ("mismatch|<role>|<privilege>|<kind> <object>|
# <effective>|<granted>"), the roles left out as superusers ("superuser|<roles>"), the checked
# roles holding EXECUTE on pg_stat_statements_reset ("reset|<roles>"), the number of checks
# ("checked|<n>"), and every privilege a checked role holds ("held|<role>|<privilege>|<kind>
# <object>"), to compare with another database's. psql variable roles: the role names, one per line.
# BEGIN effective-privileges.sql
DRILL_EFFECTIVE_PRIVILEGES_SQL=$(cat <<'SQL'
WITH named AS (
    SELECT r.oid, r.rolname, r.rolsuper FROM pg_roles r
     WHERE r.rolname = ANY (string_to_array(:'roles', E'\n'))
), relevant AS (
    SELECT 'PUBLIC'::text AS label, 'public'::text AS role_name, 0::oid AS role_oid
    UNION ALL
    SELECT quote_ident(rolname), rolname, oid FROM named WHERE NOT rolsuper
), objects AS (
    SELECT 'database'::text AS kind, quote_ident(d.datname) AS object_name, d.oid AS object_oid, 0::int2 AS column_number,
           coalesce(d.datacl, acldefault('d', d.datdba)) AS acl, ARRAY['CREATE', 'CONNECT', 'TEMPORARY'] AS privileges
      FROM pg_database d WHERE d.datname = current_database()
    UNION ALL
    SELECT 'schema', quote_ident(n.nspname), n.oid, 0, coalesce(n.nspacl, acldefault('n', n.nspowner)), ARRAY['USAGE', 'CREATE']
      FROM pg_namespace n WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT CASE c.relkind WHEN 'S' THEN 'sequence' ELSE 'table' END, c.oid::regclass::text, c.oid, 0,
           coalesce(c.relacl, acldefault(CASE c.relkind WHEN 'S' THEN 's' ELSE 'r' END::"char", c.relowner)),
           CASE WHEN c.relkind = 'S' THEN ARRAY['USAGE', 'SELECT', 'UPDATE']
                ELSE ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
                     || CASE WHEN current_setting('server_version_num')::int >= 170000 THEN ARRAY['MAINTAIN'] ELSE ARRAY[]::text[] END
           END
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    -- Each column of those relations: a column privilege is granted by the column's own ACL or by
    -- the relation's (has_column_privilege counts either), so a role can read one column it was
    -- granted alone, or through a role it is a member of, while its table-level result is false.
    SELECT 'column', c.oid::regclass::text || '.' || quote_ident(a.attname), c.oid, a.attnum,
           coalesce(a.attacl, '{}'::aclitem[]) || coalesce(c.relacl, acldefault('r', c.relowner)),
           ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
     WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'function', p.oid::regprocedure::text, p.oid, 0, coalesce(p.proacl, acldefault('f', p.proowner)), ARRAY['EXECUTE']
      FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
), usable AS (
    -- What a role can use: its own privileges (with those it inherits) and those of every role it
    -- can SET ROLE to (pg_has_role MEMBER; chronicle_app is NOINHERIT, so a role granted to it is
    -- of this kind).
    SELECT r.label, r.role_name AS via FROM relevant r
    UNION
    SELECT r.label, m.rolname FROM relevant r JOIN pg_roles m
        ON CASE WHEN r.role_oid = 0 THEN false ELSE pg_has_role(r.role_oid, m.oid, 'MEMBER') END
), checked AS (
    SELECT r.label, o.kind, o.object_name, privilege,
           EXISTS (SELECT 1 FROM usable u WHERE u.label = r.label AND CASE o.kind
               WHEN 'database' THEN has_database_privilege(u.via, o.object_oid, privilege)
               WHEN 'schema' THEN has_schema_privilege(u.via, o.object_oid, privilege)
               WHEN 'table' THEN has_table_privilege(u.via, o.object_oid, privilege)
               WHEN 'sequence' THEN has_sequence_privilege(u.via, o.object_oid, privilege)
               WHEN 'column' THEN has_column_privilege(u.via, o.object_oid, o.column_number::int2, privilege)
               ELSE has_function_privilege(u.via, o.object_oid, privilege)
           END) AS effective,
           EXISTS (SELECT 1 FROM aclexplode(o.acl) a
                    WHERE a.privilege_type = privilege AND a.grantee IN (0, r.role_oid)) AS granted
      FROM relevant r CROSS JOIN objects o CROSS JOIN LATERAL unnest(o.privileges) AS privilege
)
SELECT line FROM (
    SELECT 1 AS part, 'mismatch|' || label || '|' || privilege || '|' || kind || ' ' || object_name || '|'
           || effective || '|' || granted AS line
      FROM checked WHERE effective IS DISTINCT FROM granted
    UNION ALL
    SELECT 2, 'superuser|' || coalesce(string_agg(quote_ident(rolname), ' ' ORDER BY rolname), '') FROM named WHERE rolsuper
    UNION ALL
    SELECT 3, 'reset|' || coalesce(string_agg(label || ' on ' || object_name, ', ' ORDER BY label, object_name), '')
      FROM checked WHERE kind = 'function' AND object_name LIKE '%pg_stat_statements_reset(%' AND effective
    UNION ALL
    SELECT 4, 'checked|' || count(*) FROM checked
    UNION ALL
    SELECT 5, 'held|' || label || '|' || privilege || '|' || kind || ' ' || object_name FROM checked WHERE effective
) AS report ORDER BY part, line COLLATE "C";
SQL
)
# END effective-privileges.sql

# On <database>, every role the backup's privileges name, the runtime roles and PUBLIC can do
# exactly what the restored ACLs grant them: no more through role membership, a predefined role or
# PUBLIC, no less. Run after verify_restored_privileges_equal_backup, which made those ACLs the
# backup's.
# The roles whose effective privileges a drill compares, one per line: every role the backup's
# privileges name, and the runtime roles.
drill_relevant_roles() {
    local roles
    if ! roles=$(backup_privilege_roles); then
        log_err "The roles named by the backup's privileges could not be read"
        return 1
    fi
    printf '%s\n' "$roles" "${DRILL_RUNTIME_ROLES[@]}" | awk 'NF && !seen[$0]++'
}

verify_effective_privileges() { # <database>
    local roles report mismatches superusers reset checked role
    roles=$(drill_relevant_roles) || return 1
    if ! report=$(privilege_sql "$1" -v roles="$roles" <<<"$DRILL_EFFECTIVE_PRIVILEGES_SQL"); then
        log_err "The effective privileges on ${1} could not be read"
        return 1
    fi
    mismatches=$(awk -F'|' '$1 == "mismatch" {
        printf "  %s %s %s on %s, which the backup'"'"'s privileges %s\n", $2, ($5 == "true" ? "holds" : "lacks"), $3, $4,
               ($6 == "true" ? "grant" : "do not grant")
    }' <<<"$report")
    superusers=$(awk -F'|' '$1 == "superuser" { print $2 }' <<<"$report")
    reset=$(awk -F'|' '$1 == "reset" { print $2 }' <<<"$report")
    checked=$(awk -F'|' '$1 == "checked" { print $2 }' <<<"$report")
    for role in "${DRILL_RUNTIME_ROLES[@]}"; do
        if [[ " ${superusers} " == *" ${role} "* ]]; then
            log_err "${role} is a superuser on this cluster: it bypasses every privilege the backup restores"
            return 1
        fi
    done
    if [ -n "$mismatches" ]; then
        log_err "The effective privileges on ${1} are not the backup's:"
        printf '%s\n' "$mismatches" >&2
        return 1
    fi
    log_ok "Effective privileges on ${1} are the backup's for PUBLIC and $(awk 'NF' <<<"$roles" | grep -vxF -f <(tr ' ' '\n' <<<"$superusers" | awk 'NF') | tr '\n' ' ' | sed 's/ $//') (${checked} checks; superusers, which bypass privileges: ${superusers:-none}); EXECUTE on pg_stat_statements_reset: ${reset:-none of them}"
}
