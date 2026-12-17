-- Only for a fresh PG19 cluster. The entrypoint restarts PostgreSQL after this script.
-- Share the backed-up file with the database provider, with a distinct key for WAL.
CREATE EXTENSION IF NOT EXISTS pg_tde;
SELECT pg_tde_add_global_key_provider_file('chronicle_wal', '/var/lib/postgresql/tde-keyring/chronicle-keyring.per');
SELECT pg_tde_create_key_using_global_key_provider('chronicle_wal_key', 'chronicle_wal');
SELECT pg_tde_set_server_key_using_global_key_provider('chronicle_wal_key', 'chronicle_wal');
ALTER SYSTEM SET pg_tde.wal_encrypt = on;
