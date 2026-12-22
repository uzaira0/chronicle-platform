"""A synthetic update from schema V10 that fails after the per-platform sources migration (V11) has committed.

The forward drill's real path (signed bundles, `./chronicle update`, pg_tde, Flyway, the safety dump, restore.sh in
rollback mode) on the records V11 rewrites: 2026.12.4's schema (V10) with the server tests' collection install, one
study's Android and iPhone decisions, enrollment receipts, settings and battery rows. The candidate's verification
fails after V11 committed and after the candidate recorded facts only V11 can hold (a settings revision, rows of two
iOS source tables). The rollback must end with V10 serving, participant ingress open, every 2026.12.4 record as
it was, and those newer facts kept in a named file, not dropped; the update exits non-zero. Then the plain update to
the V11 build runs on the same records.
"""
import json
import subprocess
from collections import Counter
from pathlib import Path
from urllib.request import Request, urlopen

import test_forward_drill as drill
import test_restore_schemas as schemas
from chronicle_ops import release
from chronicle_ops.ingress import fence_path
from chronicle_ops.migrations import migration_hashes, published_migrations
from selfhost_fixture import FIXTURE_POSTGRES_PASSWORD

V10, V11 = 10, 11
# Where docs/UPGRADE-ROLLBACK.md says an update's rollback keeps what the previous release cannot hold.
KEPT_FACTS = Path('operator-receipts/rollback-kept-facts')
IPHONE_PARTICIPANT = 'iphone-participant'
MOTION_RECORD = 'c0000000-0000-4000-8000-000000000011'
BATTERY_RECORD = 'c0000000-0000-4000-8000-000000000012'
# Every 2026.12.4 table whose rows the update or its rollback could change, in a stable order.
RECORD_TABLES = {
    'studies': 'study_id',
    'study_participants': 'study_id, participant_id',
    'devices': 'study_id, random_device_id',
    'api_keys': 'key_id',
    'data_collection_settings_revisions': 'study_id, settings_version',
    'participant_collection_acknowledgment': 'id',
    'participant_form_access_codes': 'access_code_id',
    'battery_telemetry': 'study_id, participant_id, sample_id',
    'connectivity_state_events': 'study_id, participant_id, event_id',
    'health_metrics': 'study_id, participant_id, event_id',
}


class PerPlatformSourcesRollbackDrill(drill.ForwardUpgradeDrill):
    # The base drill's own scenario runs in test_forward_drill.
    test_signed_forward_repair_failure_and_interruption_keep_data = None

    @classmethod
    def apply_deployment_migrations(cls):
        port = cls.docker('port', cls.container, '5432/tcp').decode().strip().split(':')[-1]
        result = subprocess.run(['java', '-cp', cls.classpath, str(Path(__file__).with_name('V10CollectionDrill.java')),
                                 'jdbc:postgresql://127.0.0.1:' + port + '/chronicle', cls.database_user,
                                 FIXTURE_POSTGRES_PASSWORD],
                                check=False, cwd=schemas.ROOT, capture_output=True, text=True, timeout=240)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        cls.records = json.loads(result.stdout.strip().splitlines()[-1])
        print('Historical schema V10 with the collection records of study', cls.records['study'], flush=True)

    def record_state(self):
        return {table: self.sql(f"SELECT COALESCE(json_agg(to_jsonb(t) ORDER BY {order}), '[]') FROM public.{table} t;")
                for table, order in RECORD_TABLES.items()}

    def newer_facts_sql(self):
        """What the V11 candidate records after its migration committed: a settings revision that turns iOS battery
        on, and one row each of ios_motion_activity and ios_battery that no 2026.12.4 row stands for."""
        study, iphone = self.records['study'], self.records['iphone']
        return f"""
            UPDATE public.studies
            SET settings = jsonb_set(settings, '{{DataCollection}}', jsonb_set(
                jsonb_set(settings -> 'DataCollection', '{{settingsVersion}}', '3'),
                '{{ios,sources,ios_battery}}', '{{"enabled": true, "required": false, "consentEpoch": 1}}'))
            WHERE study_id = '{study}';
            INSERT INTO public.ios_motion_activity (study_id, participant_id, random_device_id, record_id, recorded_at,
                timezone, start_date, confidence, stationary, walking, running, automotive, cycling, unknown)
            VALUES ('{study}', '{IPHONE_PARTICIPANT}', '{iphone}', '{MOTION_RECORD}', '2026-12-04T10:00:00-03:00',
                    'America/Santiago', '2026-12-04T09:58:00-03:00', 'high', false, true, false, false, false, false);
            INSERT INTO public.ios_battery (study_id, participant_id, random_device_id, record_id, recorded_at, timezone,
                level, state, low_power_mode)
            VALUES ('{study}', '{IPHONE_PARTICIPANT}', '{iphone}', '{BATTERY_RECORD}', '2026-12-04T10:05:00-03:00',
                    'America/Santiago', 0.41, 'unplugged', false);
        """

    def test_update_failing_after_v11_commits_rolls_back_serving_and_keeps_newer_facts(self):
        first = self.first_version
        second = drill.next_version(first)
        # The updater refuses pre-reset releases. Use supported fixture versions for the
        # signed bundles, while checking both historical SQL inventories byte for byte.
        published = published_migrations(schemas.ROOT)
        inventory = {first: published['2026.12.4'], second: published['2026.12.5']}

        def releases(version, migrations):
            for path in migrations.glob('V*__*.sql'):
                if path.name not in inventory[version]:
                    path.unlink()

        host = self.install_first(first, second, releases)
        for version in (first, second):
            self.assertEqual(inventory[version], migration_hashes(self.sources[version]))
        self.assertEqual(V10, self.schema_version())
        before = self.record_state()
        state = self.work / 'state'
        with self.release_catalog(first, second):
            self.fail_version, self.inject_sql = second, self.newer_facts_sql()
            self.assertEqual(1, self.invoke(host))
            self.fail_version = self.inject_sql = None

            # The first bundle serves again on its own schema, with participant ingress open.
            self.assertEqual(str(host.resolve()), (state / release.OWNER_FILE).read_text().strip())
            self.assertEqual(V10, self.schema_version())
            self.assertFalse(fence_path(state).exists())
            endpoint = self.dc_fixture(host, 'port', 'web', '8080').stdout.strip()
            with urlopen(Request('http://' + endpoint + '/chronicle/v4/study/x/upload', data=b'fixture'),
                         timeout=10) as response:
                self.assertEqual(200, response.status)
            # Every 2026.12.4 record is as it was, V11's rewrite of it undone.
            self.assertEqual(before, self.record_state())

            # The facts only V11 can hold are kept in one file the update named, not dropped.
            kept = sorted((state / KEPT_FACTS).glob('*.json'))
            self.assertEqual(1, len(kept), kept)
            self.assertIn(str(kept[0]), self.last_output)
            facts = json.loads(kept[0].read_text())['facts']
            self.assertEqual(Counter({'data_collection_settings_revisions': 1, 'published_data_collection_settings': 1,
                                      'ios_motion_activity': 1, 'ios_battery': 1}),
                             Counter(fact['kind'] for fact in facts))
            by_kind = {fact['kind']: fact['fact'] for fact in facts}
            self.assertEqual(3, by_kind['data_collection_settings_revisions']['settings_version'])
            self.assertEqual({'enabled': True, 'required': False, 'consentEpoch': 1},
                             by_kind['published_data_collection_settings']['setting']['ios']['sources']['ios_battery'])
            self.assertEqual(MOTION_RECORD, by_kind['ios_motion_activity']['record_id'])
            # The iPhone's 2026.12.4 battery rows are restored in battery_telemetry; only the newer row is kept.
            self.assertEqual(BATTERY_RECORD, by_kind['ios_battery']['record_id'])

            # The plain update on the same records.
            self.assertEqual(0, self.invoke(host))
            self.assertEqual(V11, self.schema_version())
            self.assertEqual('android|research\nios|app_store', self.sql(
                'SELECT platform || \'|\' || build FROM public.participant_collection_acknowledgment ORDER BY platform;'))
            self.assertEqual('2', self.sql(f"SELECT count(*) FROM public.ios_battery WHERE participant_id = '{IPHONE_PARTICIPANT}';"))
            self.assertEqual('0', self.sql(f"SELECT count(*) FROM public.battery_telemetry WHERE participant_id = '{IPHONE_PARTICIPANT}';"))
            self.assertEqual('2|true', self.sql(
                "SELECT (settings -> 'DataCollection' ->> 'settingsVersion') || '|' || (settings -> 'DataCollection' ? 'android') "
                f"FROM public.studies WHERE study_id = '{self.records['study']}';"))
            self.assertEqual(kept, sorted((state / KEPT_FACTS).glob('*.json')))
