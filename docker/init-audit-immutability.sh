#!/bin/bash
# init-audit-immutability.sh
# PostgreSQL entrypoint init script: enables pgaudit on a first install.
#
# This script runs automatically during container first-start via
# /docker-entrypoint-initdb.d/ as the postgres superuser.
#
# The audit immutability controls belong to the server's migrations: V1__fresh_schema.sql creates
# prevent_audit_modification(), the triggers on audit and audit_buffer, their row-level security
# policies and the grants that leave chronicle_app INSERT only. At first start no audit table exists
# yet, so this script cannot apply them, and creating the function here made V1's
# CREATE FUNCTION fail on every fresh database ("already exists with same argument types").
# The WAL archive is prepared by the postgres service's wrapper (docker-compose.traefik.yml).

set -euo pipefail

echo "=== Enabling pgaudit ==="

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-'EOSQL'
    CREATE EXTENSION IF NOT EXISTS pgaudit;
EOSQL

echo "=== pgaudit enabled; the audit triggers and grants come from migration V1 ==="
