#!/usr/bin/env bash
# Shared responses for operator schema-verifier transport fixtures. The database's ledger is at
# SCHEMA_EXPECTED_MAX with SCHEMA_EXPECTED_ROWS applied migrations; its deletion-quarantine policies
# are the 31 of V1 below V11 and 38 from V11 on unless SCHEMA_FIXTURE_POLICIES says otherwise; the
# foreign keys without an index are SCHEMA_FIXTURE_MISSING_FK; pg_stat_statements is installed
# unless SCHEMA_FIXTURE_NO_STATEMENTS=1.
schema_query_fixture() {
  case "$1" in
    'SELECT 1') printf '1\n' ;;
    'SELECT current_database()') printf '%s\n' "${SCHEMA_FIXTURE_DATABASE:-chronicle}" ;;
    *"to_regclass('public.flyway_schema_history')"*) printf 't\n' ;;
    *'FROM flyway_schema_history WHERE NOT success'*) printf '0\n' ;;
    *'MAX(version::int)'*"type = 'BASELINE'"*) printf '0\n' ;;
    *'MAX(version::int)'*) printf '%s\n' "${SCHEMA_EXPECTED_MAX:?}" ;;
    *"type = 'SQL'"*) printf '%s\n' "${SCHEMA_EXPECTED_ROWS:?}" ;;
    *'relrowsecurity'*) printf 'true/true\n' ;;
    *"has_table_privilege('chronicle_app', 'public.mobile_withdrawal_requests', 'INSERT')"*) printf 't\n' ;;
    *"has_table_privilege('chronicle_admin', 'public.restore_continuity_reconciliations', 'SELECT')"*) printf 't\n' ;;
    *'has_table_privilege'*|*'has_schema_privilege'*|*'has_function_privilege'*) printf 'f\n' ;;
    *'FROM pg_policies'*) printf '%s\n' "${SCHEMA_FIXTURE_POLICIES:-$(( SCHEMA_EXPECTED_MAX >= 11 ? 38 : 31 ))}" ;;
    *'FROM pg_trigger'*) printf '1\n' ;;
    *"to_regclass('public.pg_stat_statements')"*)
      [[ "${SCHEMA_FIXTURE_NO_STATEMENTS:-0}" == 1 ]] && printf 'f\n' || printf 't\n' ;;
    *"to_regclass('public."*) printf 't\n' ;;
    *'FROM pg_constraint'*) printf '%s' "${SCHEMA_FIXTURE_MISSING_FK:-}" ;;
    *'FROM pg_stat_statements'*) printf '1|2|0.500|2|8|0\n' ;;
    'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)'*) printf '[{"Plan":{"Node Type":"Index Scan"},"Execution Time":0.5}]\n' ;;
    *) printf 'unexpected schema query\n' >&2; return 95 ;;
  esac
}
export -f schema_query_fixture
