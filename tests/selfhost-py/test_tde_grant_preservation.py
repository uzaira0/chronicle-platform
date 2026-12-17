"""Starting db-init must preserve the transaction linking the application grant and its marker."""
import subprocess
import unittest

from test_restore_schemas import ROOT, PgTdeFixture


class BootstrapSQLTests(unittest.TestCase):
    def test_database_default_guard_ignores_session_and_role_overrides(self):
        sql = subprocess.run(['bash', ROOT / 'selfhost/init-tde.sh', '--database-sql', 'study'],
                             capture_output=True, text=True, check=True, timeout=10).stdout
        self.assertEqual(sql.count('ALTER DATABASE'), 1)
        self.assertIn('pg_catalog.pg_db_role_setting', sql)
        self.assertIn('s.setrole = 0', sql)
        self.assertIn('d.datname = current_database()', sql)
        self.assertIn("'default_table_access_method=tde_heap' = ANY(s.setconfig)", sql)
        self.assertIn('\\if :needs_tde_default\nALTER DATABASE "study" SET default_table_access_method '
                      "= 'tde_heap';\n\\endif", sql)


class GrantPreservationTests(PgTdeFixture):
    def test_repeated_start_preserves_grant_and_repairs_wrong_database_default(self):
        def initialize():
            self.docker('exec', '--user', '0', '-e', 'POSTGRES_HOST=127.0.0.1', self.container,
                        'bash', '/selfhost/init-tde.sh')

        self.sql("""
            CREATE ROLE replacement_app;
            BEGIN;
            GRANT CONNECT ON DATABASE chronicle TO replacement_app;
            ALTER DATABASE chronicle SET chronicle.replacement_grant_sha256 = 'test';
            COMMIT;
        """)
        marker = """
            SELECT d.xmin FROM pg_database d JOIN pg_db_role_setting s ON s.setdatabase = d.oid
            WHERE d.datname = current_database() AND s.setrole = 0 AND d.xmin = s.xmin
              AND 'chronicle.replacement_grant_sha256=test' = ANY(s.setconfig);
        """
        original = self.sql(marker)
        self.assertTrue(original)
        initialize()
        self.assertEqual(self.sql(marker), original)
        self.sql("""
            ALTER DATABASE chronicle SET default_table_access_method = 'heap';
            ALTER ROLE chronicle IN DATABASE chronicle SET default_table_access_method = 'tde_heap';
        """)
        initialize()
        self.sql('ALTER ROLE chronicle IN DATABASE chronicle RESET default_table_access_method;')
        self.assertEqual(self.sql('SHOW default_table_access_method;'), 'tde_heap')
