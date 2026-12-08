# shellcheck shell=bash
# The database half of a Hetzner logical restore: one implementation for
# docker/hetzner/restore-logical.sh (the podman compose stack's postgres service) and
# docker/hetzner/restore-drill.sh (an isolated container), sourced after docker/restore-privileges.sh.
#
# The order is the point. init-db-roles.sql (the roles and the default privileges every first
# start gives them) runs first, so that everything after it is the backup's: the target's
# initialized privileges are reset, the backup's extensions are created under the backup's
# default privileges, the database holds none while pg_restore creates the other objects,
# pg_restore keeps the dump's GRANTs and REVOKEs (its ALTER DEFAULT PRIVILEGES among them), the
# database's own ACL is applied, and the tables move to tde_heap. Only then, after the last step
# that changes the database, is the result compared with the backup, statement for statement, and
# the runtime roles' privileges checked. Running init-db-roles.sql after the dump's privileges
# would grant again what the backup's owner had revoked (ALTER DEFAULT PRIVILEGES ... REVOKE
# INSERT ON TABLES FROM chronicle_app), after the comparison had passed.
#
# The sourcing script defines privilege_exec, backup_privilege_sql, log_ok and log_err
# (docker/restore-privileges.sh) and bundle (the bundle's directory, its SHA256SUMS checked), and has
# run load_backup_privilege_statements and verify_backup_privilege_roles: those two only read, and
# belong before anything is stopped or changed.

# The bundle's record of its extension members' privileges (docker/restore-privileges.sh's
# backup_extension_member_acls hook): docker/hetzner/backup-logical.sh writes it beside
# chronicle.dump and lists it in SHA256SUMS. Status 3 for a bundle written before backups recorded
# it; a record SHA256SUMS does not cover is refused.
backup_extension_member_acls() {
  local record="${bundle:?}/${EXTENSION_MEMBER_ACLS_FILE}"
  [[ -e "$record" ]] || return 3
  if ! grep -Eq "^[0-9a-f]{64} [ *]${EXTENSION_MEMBER_ACLS_FILE//./\\.}\$" "$bundle/SHA256SUMS"; then
    log_err "${record} is not covered by the bundle's SHA256SUMS"
    return 1
  fi
  cat -- "$record"
}

# init-db-roles.sql as the target's first start ran it, from the same mounted file.
initialize_runtime_roles() { # <database>
  if ! privilege_exec env PGOPTIONS='-c client_min_messages=warning' \
      psql -X -q -v ON_ERROR_STOP=1 -d "$1" -f /docker-entrypoint-initdb.d/10-init-db-roles.sql >/dev/null; then
    log_err "init-db-roles.sql failed on ${1}"
    return 1
  fi
  log_ok "Roles initialized on ${1} (init-db-roles.sql), before the backup's privileges"
}

# Every public application table on tde_heap; the restore stops if one is not.
convert_tables_to_tde_heap() { # <database>
  if ! privilege_sql "$1" >/dev/null <<'SQL'
DO $$
DECLARE item record;
BEGIN
  FOR item IN
    SELECT format('%I.%I', n.nspname, c.relname) AS relation_name
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_am a ON a.oid = c.relam
    WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.amname <> 'tde_heap'
  LOOP
    EXECUTE format('ALTER TABLE %s SET ACCESS METHOD tde_heap', item.relation_name);
  END LOOP;
  IF EXISTS (
    SELECT 1 FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_am a ON a.oid = c.relam
    WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.amname <> 'tde_heap'
  ) THEN
    RAISE EXCEPTION 'restored application tables remain outside tde_heap';
  END IF;
END
$$;
SQL
  then
    log_err "The restored tables of ${1} could not be moved to tde_heap"
    return 1
  fi
  log_ok "Every restored public table of ${1} is on tde_heap"
}

# <dump> (the bundle's chronicle.dump) into <database>, with the backup's privileges as the last
# word; <phase> names the runtime-role check.
restore_bundle_database() { # <phase> <database> <dump>
  initialize_runtime_roles "$2" || return 1
  reset_target_privileges "$2" || return 1
  apply_backup_default_privileges "$2" || return 1
  create_backup_extensions "$2" || return 1
  reset_target_privileges "$2" || return 1
  if ! privilege_exec -i pg_restore -d "$2" --exit-on-error --no-owner <"$3"; then
    log_err "pg_restore of ${3} into ${2} failed"
    return 1
  fi
  apply_backup_database_privileges "$2" || return 1
  convert_tables_to_tde_heap "$2" || return 1
  verify_restored_privileges_equal_backup "$2" || return 1
  verify_runtime_role_privileges "$1" "$2" || return 1
}
