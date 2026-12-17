-- PG18 dumps refer to the historical role in ACLs even with --no-owner.
-- Keep it separate from the offline PG19 owner. Never change a role on an existing volume.
DO $$
BEGIN
    IF current_user <> 'chronicle' THEN
        CREATE ROLE chronicle NOLOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
END $$;

-- Bind the WAL-only keyring before db-init appends the table key. The data-disk
-- guard and storage move still read the original two-field cluster marker.
DO $$
BEGIN
    IF current_setting('server_version_num')::int / 10000 = 19 THEN
        COPY (SELECT btrim(pg_read_file('/etc/hostname'), E'\r\n'), system_identifier,
                     length(contents), encode(sha256(contents), 'hex')
              FROM pg_control_system(), pg_read_binary_file(
                  '/var/lib/postgresql/tde-keyring/chronicle-keyring.per') AS contents)
        TO '/data/db/.chronicle-wal-init' WITH (DELIMITER ' ');
    END IF;
END $$;

-- Only initdb runs this file. A reused volume cannot prove this container created it.
COPY (SELECT btrim(pg_read_file('/etc/hostname'), E'\r\n'), system_identifier
      FROM pg_control_system()) TO '/data/db/.chronicle-init' WITH (DELIMITER ' ');
