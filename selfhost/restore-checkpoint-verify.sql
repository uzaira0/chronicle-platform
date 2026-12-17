-- Generated from selfhost/restore-checkpoint-verify.sql.template by scripts/generate-chronicle-contracts.py.
-- Session copies of V11__per_platform_collection_sources.sql's collection rewrite functions.
CREATE OR REPLACE FUNCTION pg_temp.chronicle_collection_source_id_map_v3()
    RETURNS TABLE (platform text, old_id text, new_id text)
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'public'
AS $$
    SELECT * FROM (VALUES
        ('android', 'usage_events', 'android_usage_events'),
        ('android', 'in_app_activity_class', 'android_usage_events_activity_class'),
        ('android', 'device_lifecycle', 'android_device_lifecycle'),
        ('android', 'user_identification', 'android_user_identification'),
        ('android', 'upload_telemetry', 'android_upload_diagnostics'),
        ('android', 'sensor_availability', 'android_sensor_availability'),
        ('android', 'questionnaire', 'android_questionnaire'),
        ('android', 'battery_telemetry', 'android_battery'),
        ('android', 'sensor_accelerometer', 'android_sensor_accelerometer'),
        ('android', 'sensor_gyroscope', 'android_sensor_gyroscope'),
        ('android', 'sensor_magnetometer', 'android_sensor_magnetometer'),
        ('android', 'sensor_gravity', 'android_sensor_gravity'),
        ('android', 'sensor_linear_acceleration', 'android_sensor_linear_acceleration'),
        ('android', 'sensor_rotation_vector', 'android_sensor_rotation_vector'),
        ('android', 'sensor_step_counter', 'android_sensor_step_counter'),
        ('android', 'sensor_light', 'android_sensor_light'),
        ('android', 'sensor_proximity', 'android_sensor_proximity'),
        ('android', 'sensor_significant_motion', 'android_sensor_significant_motion'),
        ('android', 'sensor_tilt_detector', 'android_sensor_tilt_detector'),
        ('android', 'sensor_screen_orientation', 'android_sensor_screen_orientation'),
        ('android', 'interaction_events', 'android_accessibility_interaction'),
        ('android', 'audio_activity', 'android_audio_activity'),
        ('android', 'audio_content', 'android_audio_content'),
        ('android', 'notification_activity', 'android_notification_activity'),
        ('android', 'sleep', 'android_sleep_segments'),
        ('android', 'activity_recognition', 'android_activity_recognition'),
        ('android', 'health_connect', 'android_health_connect'),
        ('android', 'connectivity_state', 'android_connectivity'),
        ('android', 'app_network_usage', 'android_app_network_usage'),
        ('android', 'device_settings', 'android_device_settings'),
        ('android', 'app_inventory', 'android_app_inventory'),
        ('android', 'interaction_content', 'android_accessibility_content'),
        ('android', 'location', 'android_location'),
        ('android', 'communication_log', 'android_call_log'),
        ('android', 'communication_log', 'android_sms_log'),
        ('ios', 'usage_events', 'ios_screen_time'),
        ('ios', 'battery_telemetry', 'ios_battery')
    ) AS mapping(platform, old_id, new_id)
$$;

CREATE OR REPLACE FUNCTION pg_temp.chronicle_collection_source_ids_v3(source_platform text, ids jsonb) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'public'
AS $$
    SELECT CASE WHEN ids IS NULL THEN NULL ELSE COALESCE((
        SELECT jsonb_agg(DISTINCT mapping.new_id ORDER BY mapping.new_id)
        FROM jsonb_array_elements_text(ids) AS old(id)
        JOIN pg_temp.chronicle_collection_source_id_map_v3() AS mapping
          ON mapping.platform = source_platform AND mapping.old_id = old.id
    ), '[]'::jsonb) END
$$;

CREATE OR REPLACE FUNCTION pg_temp.chronicle_collection_source_entry_v3(new_id text, module jsonb) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'public'
AS $$
    SELECT jsonb_build_object(
               'enabled', (module ->> 'enabled')::boolean,
               'required', COALESCE((module ->> 'required')::boolean, false),
               'consentEpoch', COALESCE((module ->> 'consentEpoch')::integer, 1))
        || CASE WHEN new_id IN ('android_battery', 'android_health_connect', 'android_connectivity',
                                'android_app_network_usage', 'android_device_settings')
            THEN jsonb_build_object('collectionCadence', jsonb_build_object(
                'intervalSeconds', COALESCE((module -> 'collectionCadence' ->> 'intervalSeconds')::bigint, 900),
                'jitterSeconds', COALESCE((module -> 'collectionCadence' ->> 'jitterSeconds')::bigint, 0)))
            ELSE '{}'::jsonb END
        || CASE WHEN new_id = 'android_health_connect' AND jsonb_typeof(module -> 'healthConnectRecordTypes') = 'array'
            THEN jsonb_build_object('healthConnectRecordTypes', module -> 'healthConnectRecordTypes')
            ELSE '{}'::jsonb END
        || CASE WHEN new_id LIKE 'android\_sensor\_%' AND new_id <> 'android_sensor_availability'
                 AND jsonb_typeof(module -> 'sensorPolicy') = 'object'
            THEN jsonb_build_object('sensorPolicy', jsonb_build_object(
                -- The sensor of android_sensor_<name>: <name> in lower camel case, as AndroidSensorType spells it.
                'sensors', jsonb_build_array(lower(left(replace(initcap(replace(substr(new_id, 16), '_', ' ')), ' ', ''), 1))
                    || substr(replace(initcap(replace(substr(new_id, 16), '_', ' ')), ' ', ''), 2)),
                'samplingRateHz', COALESCE((module -> 'sensorPolicy' ->> 'samplingRateHz')::integer, 5),
                'dutyCycleActiveSeconds', COALESCE((module -> 'sensorPolicy' ->> 'dutyCycleActiveSeconds')::integer, 30),
                'dutyCyclePeriodSeconds', COALESCE((module -> 'sensorPolicy' ->> 'dutyCyclePeriodSeconds')::integer, 300)))
            ELSE '{}'::jsonb END
        || CASE WHEN new_id = 'android_accessibility_interaction' AND jsonb_typeof(module -> 'interactionPolicy') = 'object'
            THEN jsonb_build_object('interactionPolicy', jsonb_build_object(
                'gridRows', COALESCE((module -> 'interactionPolicy' ->> 'gridRows')::integer, 4),
                'gridCols', COALESCE((module -> 'interactionPolicy' ->> 'gridCols')::integer, 3),
                'captureClicks', COALESCE((module -> 'interactionPolicy' ->> 'captureClicks')::boolean, true),
                'captureScrolls', COALESCE((module -> 'interactionPolicy' ->> 'captureScrolls')::boolean, true),
                'captureElementPosition',
                    COALESCE((module -> 'interactionPolicy' ->> 'captureElementPosition')::boolean, true)))
            ELSE '{}'::jsonb END
$$;

CREATE OR REPLACE FUNCTION pg_temp.chronicle_collection_settings_v3(setting jsonb) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'public'
AS $$
    SELECT CASE
        WHEN setting IS NULL OR jsonb_typeof(setting) <> 'object' OR setting ? 'android' THEN setting
        ELSE jsonb_build_object(
            '@class', 'com.openlattice.chronicle.collection.CollectionSettings',
            'android', jsonb_build_object('sources', COALESCE((
                SELECT jsonb_object_agg(mapping.new_id, pg_temp.chronicle_collection_source_entry_v3(mapping.new_id, module.value))
                FROM jsonb_each(CASE WHEN jsonb_typeof(setting -> 'modules') = 'object'
                                     THEN setting -> 'modules' ELSE '{}'::jsonb END) AS module(old_id, value)
                JOIN pg_temp.chronicle_collection_source_id_map_v3() AS mapping
                  ON mapping.platform = 'android' AND mapping.old_id = module.old_id
                WHERE jsonb_typeof(module.value -> 'enabled') = 'boolean'
            ), '{}'::jsonb)),
            'ios', jsonb_build_object('sources',
                COALESCE((
                    SELECT jsonb_build_object('ios_screen_time', jsonb_build_object(
                        'enabled', (module.value ->> 'enabled')::boolean,
                        'required', COALESCE((module.value ->> 'required')::boolean, false),
                        'consentEpoch', COALESCE((module.value ->> 'consentEpoch')::integer, 1)))
                    FROM jsonb_each(CASE WHEN jsonb_typeof(setting -> 'modules') = 'object'
                                         THEN setting -> 'modules' ELSE '{}'::jsonb END) AS module(old_id, value)
                    WHERE module.old_id = 'usage_events' AND jsonb_typeof(module.value -> 'enabled') = 'boolean'
                ), '{}'::jsonb)),
            'version', 3,
            'settingsVersion', COALESCE((setting ->> 'settingsVersion')::integer, 1))
    END
$$;

CREATE OR REPLACE FUNCTION pg_temp.chronicle_collection_decision_v3(
    study uuid, participant text, evidence_key uuid, acknowledged jsonb, declined jsonb, unavailable jsonb)
    RETURNS TABLE (platform text, build text, acknowledged_modules jsonb, declined_modules jsonb,
                   unavailable_modules jsonb)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'public'
AS $$
    WITH decided AS (
        SELECT CASE WHEN COALESCE(
                   (SELECT key_device.device_type
                    FROM public.api_keys mobile_key
                    JOIN public.devices key_device
                      ON key_device.study_id = mobile_key.study_id
                     AND key_device.random_device_id = mobile_key.random_device_id
                    WHERE mobile_key.key_id = evidence_key),
                   (SELECT 'Ios' FROM public.devices device
                    WHERE device.study_id = study AND device.participant_id = participant
                    HAVING bool_and(device.device_type = 'Ios'))) = 'Ios'
               THEN 'ios' ELSE 'android' END AS platform
    ), mapped AS (
        SELECT decided.platform,
               pg_temp.chronicle_collection_source_ids_v3(decided.platform, acknowledged) AS acknowledged_modules,
               pg_temp.chronicle_collection_source_ids_v3(decided.platform, declined) AS declined_modules,
               pg_temp.chronicle_collection_source_ids_v3(decided.platform, unavailable) AS unavailable_modules
        FROM decided
    )
    SELECT mapped.platform,
           CASE
               WHEN mapped.platform = 'android'
                    AND (mapped.acknowledged_modules || mapped.declined_modules) ?| ARRAY[
                        'android_accessibility_interaction', 'android_audio_activity', 'android_audio_content',
                        'android_notification_activity', 'android_sleep_segments', 'android_activity_recognition',
                        'android_health_connect'] THEN 'research'
               WHEN mapped.platform = 'android' THEN 'open'
               WHEN EXISTS (SELECT 1 FROM jsonb_array_elements_text(mapped.acknowledged_modules || mapped.declined_modules)
                                AS chosen(source_id)
                            WHERE chosen.source_id <> 'ios_screen_time') THEN 'research'
               ELSE 'app_store'
           END,
           mapped.acknowledged_modules, mapped.declined_modules, mapped.unavailable_modules
    FROM mapped
$$;

CREATE OR REPLACE FUNCTION pg_temp.chronicle_collection_receipt_v3(study uuid, enrolling_device uuid, enabled jsonb, required jsonb)
    RETURNS TABLE (enrollment_enabled_modules jsonb, enrollment_required_modules jsonb)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'public'
AS $$
    SELECT CASE WHEN enabled IS NULL THEN enabled
                ELSE pg_temp.chronicle_collection_source_ids_v3(receipt.platform, enabled) END,
           CASE WHEN enabled IS NULL THEN required
                ELSE pg_temp.chronicle_collection_source_ids_v3(receipt.platform, required) END
    FROM (SELECT CASE WHEN (SELECT device.device_type FROM public.devices device
                            WHERE device.study_id = study AND device.random_device_id = enrolling_device) = 'Ios'
                      THEN 'ios' ELSE 'android' END AS platform) receipt
$$;

CREATE OR REPLACE FUNCTION pg_temp.chronicle_collection_ios_battery_record_v3(sample_id text) RETURNS uuid
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'public'
AS $$
    SELECT CASE WHEN sample_id ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                THEN sample_id::uuid
                ELSE md5('ios_battery:' || sample_id)::uuid END
$$;

-- A checkpoint taken after V11 (its acknowledgments name a platform) proves facts against a backup from before V11
-- (they do not) through V11's own rewrite: each acknowledgment, enrollment receipt and published setting of the
-- backup, rewritten as V11 rewrote it in place, must hold the checkpoint's fact. The settings ledger V11 left as
-- issued, and every other protected table, compare as they are.
-- Facts that exist only in V11 form (a decision, receipt or settings revision recorded after the update) cannot be
-- held by such a backup. An update's own rollback (restore.sh made pg_temp.rollback_kept_facts) keeps each of them
-- there for the operator file instead of refusing; any other rollback refuses as before.
DO $$
DECLARE expected record; actual_digest TEXT; pair record;
        captured BIGINT; unresolved_continuity BIGINT; predicate TEXT;
        modern BOOLEAN := to_regclass('public.chronicle_storage_history') IS NOT NULL;
        rewritten BOOLEAN; keeping BOOLEAN; unresolved_rows TEXT;
BEGIN
    rewritten := EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                         WHERE attrelid = to_regclass('chronicle_restore_continuity.participant_collection_acknowledgment')
                           AND attname = 'platform' AND NOT attisdropped)
        AND to_regclass('public.participant_collection_acknowledgment') IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                        WHERE attrelid = to_regclass('public.participant_collection_acknowledgment')
                          AND attname = 'platform' AND NOT attisdropped);
    keeping := rewritten AND to_regclass('pg_temp.rollback_kept_facts') IS NOT NULL;
    IF (SELECT count(*) FROM chronicle_restore_continuity.checkpoint) <> 1 THEN
        RAISE EXCEPTION 'Incomplete continuity checkpoint';
    END IF;
    SELECT * INTO STRICT expected FROM chronicle_restore_continuity.checkpoint
    WHERE contract_version = 8 OR (modern AND contract_version = 9);
    IF expected.withdrawal_receipt_count <> (SELECT count(*) FROM chronicle_restore_continuity.withdrawal_requests) OR
        expected.revoked_api_key_count <> (SELECT count(*) FROM chronicle_restore_continuity.revoked_api_keys) OR
        expected.withdrawn_participant_count <> (SELECT count(*) FROM chronicle_restore_continuity.withdrawn_participants) OR
        expected.deletion_operation_count <> (SELECT count(*) FROM chronicle_restore_continuity.deletion_operations) OR
        expected.source_tombstone_count <> (SELECT count(*) FROM chronicle_restore_continuity.deletion_tombstones) OR
        expected.collection_revision_count <> (SELECT count(*) FROM chronicle_restore_continuity.data_collection_settings_revisions) OR
        expected.published_collection_settings_count <> (SELECT count(*) FROM chronicle_restore_continuity.published_data_collection_settings) OR
        expected.enrollment_invitation_count <> (SELECT count(*) FROM chronicle_restore_continuity.enrollment_invitations) OR
        expected.erased_device_key_tombstone_count <> (SELECT count(*) FROM chronicle_restore_continuity.erased_device_key_tombstones) OR
        expected.restricted_participant_count <> (SELECT count(*) FROM chronicle_restore_continuity.restricted_participants) OR
        expected.archived_study_count <> (SELECT count(*) FROM chronicle_restore_continuity.archived_studies) OR
        expected.purge_cutoff_count <> (SELECT count(*) FROM chronicle_restore_continuity.participant_purge_cutoffs) OR
        expected.collection_acknowledgment_count <> (SELECT count(*) FROM chronicle_restore_continuity.participant_collection_acknowledgment) THEN
        RAISE EXCEPTION 'Incomplete continuity checkpoint counts';
    END IF;
    -- Shape is known even during capture, before the checkpoint row exists. Keep v8 bytes unchanged.
WITH authority_shape AS (
    SELECT CASE count(*) WHEN 0 THEN 8 WHEN 3 THEN 9 END AS version
    FROM pg_catalog.pg_attribute
    WHERE NOT attisdropped AND (
        (attrelid = 'chronicle_restore_continuity.data_collection_settings_revisions'::regclass
         AND attname IN ('receipt_provenance', 'signing_key_id'))
        OR (attrelid = 'chronicle_restore_continuity.participant_purge_cutoffs'::regclass
            AND attname = 'erasure_operation_id'))
), capture_windows(kind, study_id, participant_id, closed_window) AS (
    SELECT 'participant-window', study_id, participant_id, unnest(closed_capture_windows)
    FROM chronicle_restore_continuity.restricted_participants
    UNION ALL
    SELECT 'study-window', study_id, NULL, unnest(closed_capture_windows)
    FROM chronicle_restore_continuity.archived_studies
), acknowledgments AS (
    SELECT acknowledged_at, recorded_at,
           to_jsonb(ack) - 'acknowledged_at' - 'recorded_at' AS fields
    FROM chronicle_restore_continuity.participant_collection_acknowledgment ack
), canonical(line) AS (
    SELECT 'restore-contract|9' FROM authority_shape WHERE version = 9
    UNION ALL
    SELECT concat_ws('|', kind, study_id::text, COALESCE(participant_id, '<null>'),
                     COALESCE(extract(epoch FROM lower(closed_window))::text, '<null>'),
                     COALESCE(extract(epoch FROM upper(closed_window))::text, '<null>'),
                     lower_inc(closed_window), upper_inc(closed_window))
    FROM capture_windows
    UNION ALL
    SELECT concat_ws('|', 'participant-token-key', singleton::text, encode(key_bytes, 'hex'))
    FROM chronicle_restore_continuity.participant_token_key
    UNION ALL
    SELECT concat_ws('|',
        'withdrawal', request_id::text, api_key_id::text, study_id::text,
        participant_id, random_device_id::text, already_withdrawn::text,
        to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
    FROM chronicle_restore_continuity.withdrawal_requests
    UNION ALL
    SELECT concat_ws('|',
        'revoked-key', key_id::text, study_id::text,
        COALESCE(participant_id, '<null>'), COALESCE(random_device_id::text, '<null>'))
    FROM chronicle_restore_continuity.revoked_api_keys
    UNION ALL
    SELECT concat_ws('|', 'withdrawn', study_id::text, participant_id)
    FROM chronicle_restore_continuity.withdrawn_participants
    UNION ALL
    SELECT concat_ws('|',
        'operation', operation_id::text, study_id::text,
        COALESCE(participant_ref, '<null>'), COALESCE(participant_id, '<null>'),
        COALESCE(participant_block_token, '<null>'),
        mode, status, requested_by, idempotency_key::text, registry_version::text,
        COALESCE(to_char(started_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), '<null>'),
        COALESCE(to_char(completed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), '<null>'),
        COALESCE(proof_hash, '<null>'), COALESCE(cancelled_by, '<null>'),
        COALESCE(to_char(cancelled_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), '<null>'))
    FROM chronicle_restore_continuity.deletion_operations
    UNION ALL
    SELECT concat_ws('|',
        'tombstone', operation_id::text, study_ref,
        COALESCE(participant_ref, '<null>'), mode, registry_version::text,
        to_char(completed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        proof_hash)
    FROM chronicle_restore_continuity.deletion_tombstones
    UNION ALL
    SELECT concat_ws('|', 'collection-revision', study_id::text, settings_version::text,
                     setting::text, study_modules::text,
                     to_char(issued_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                     to_jsonb(revision) -> 'receipt_provenance', to_jsonb(revision) -> 'signing_key_id')
    FROM chronicle_restore_continuity.data_collection_settings_revisions revision
    UNION ALL
    SELECT concat_ws('|', 'published-collection-settings', study_id::text,
                     settings_version::text, setting::text, study_modules::text)
    FROM chronicle_restore_continuity.published_data_collection_settings
    UNION ALL
    SELECT concat_ws('|', 'enrollment-invitation', access_code_id::text,
                     encode(token_hash, 'hex'), study_id::text, participant_id, form_kind,
                     COALESCE(resource_id::text, '<null>'), COALESCE(logical_date::text, '<null>'),
                     issuer_type, issued_by,
                     to_char(expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                     COALESCE(to_char(exchanged_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), '<null>'),
                     COALESCE(to_char(revoked_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), '<null>'),
                     to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                     COALESCE(enrollment_attempt_id::text, '<null>'),
                     COALESCE(enrollment_source_device_hash, '<null>'),
                     COALESCE(enrollment_random_device_id::text, '<null>'),
                     COALESCE(enrollment_manifest_digest, '<null>'),
                     COALESCE(enrollment_request_hash, '<null>'),
                     COALESCE(enrollment_proposed_key_hash, '<null>'),
                     COALESCE(to_char(enrollment_replay_expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), '<null>'),
                     COALESCE(enrollment_settings_version::text, '<null>'),
                     COALESCE(enrollment_disclosure_version, '<null>'),
                     COALESCE(enrollment_enabled_modules::text, '<null>'),
                     COALESCE(enrollment_required_modules::text, '<null>'))
    FROM chronicle_restore_continuity.enrollment_invitations
    UNION ALL
    SELECT concat_ws('|', 'erased-device-key', key_hash, kind,
                     to_char(expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
    FROM chronicle_restore_continuity.erased_device_key_tombstones
    UNION ALL
    SELECT concat_ws('|', 'restricted-participant', study_id::text, participant_id, participation_status,
                     COALESCE(to_char(capture_cutoff AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), '<null>'),
                     hard_stop_generation::text,
                     COALESCE(to_char(hard_stopped_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), '<null>'))
    FROM chronicle_restore_continuity.restricted_participants
    UNION ALL
    SELECT concat_ws('|', 'archived-study', study_id::text, lifecycle_status,
                     to_char(collection_closed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
    FROM chronicle_restore_continuity.archived_studies
    UNION ALL
    SELECT concat_ws('|', 'purge-cutoff', study_id::text, participant_block_token,
                     to_char(cutoff AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                     to_jsonb(purge) -> 'erasure_operation_id')
    FROM chronicle_restore_continuity.participant_purge_cutoffs purge
    UNION ALL
    -- Preserve the original shape of checkpoints without signatures. Normalize bytea independently
    -- of the session's bytea_output without changing the caller's settings.
    SELECT concat_ws('|', 'collection-acknowledgment',
                     CASE WHEN fields ->> 'receipt_signature' IS NULL THEN fields
                          ELSE jsonb_set(fields, '{receipt_signature}',
                               to_jsonb(E'\\x' || encode((fields ->> 'receipt_signature')::bytea, 'hex')))
                     END::text,
                     to_char(acknowledged_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                     to_char(recorded_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
    FROM acknowledgments
), digest AS (
    SELECT CASE WHEN (SELECT version FROM authority_shape) IS NOT NULL AND NOT EXISTS (
        SELECT FROM chronicle_restore_continuity.checkpoint CROSS JOIN authority_shape
        WHERE contract_version IS DISTINCT FROM version
    ) THEN encode(
        sha256(convert_to(COALESCE(string_agg(line, E'\n' ORDER BY line), ''), 'UTF8')),
        'hex'
    ) END AS value
    FROM canonical
)
SELECT value INTO actual_digest FROM digest;
    IF actual_digest IS DISTINCT FROM expected.checkpoint_sha256 THEN
        RAISE EXCEPTION 'Corrupt continuity checkpoint digest';
    END IF;
    FOR pair IN SELECT * FROM (VALUES
        ('withdrawal_requests', 'mobile_withdrawal_requests'),
        ('revoked_api_keys', 'api_keys'),
        ('withdrawn_participants', 'study_participants'),
        ('deletion_operations', 'data_deletion_operations'),
        ('deletion_tombstones', 'data_deletion_tombstones'),
        ('data_collection_settings_revisions', 'data_collection_settings_revisions'),
        ('published_data_collection_settings', 'studies'),
        ('enrollment_invitations', 'participant_form_access_codes'),
        ('erased_device_key_tombstones', 'erased_device_key_tombstones'),
        ('participant_purge_cutoffs', 'participant_purge_cutoffs'),
        ('participant_collection_acknowledgment', 'participant_collection_acknowledgment')
    ) AS tables(source_name, target_name) LOOP
        EXECUTE format('SELECT count(*) FROM chronicle_restore_continuity.%I', pair.source_name) INTO captured;
        IF captured = 0 THEN CONTINUE; END IF;
        IF to_regclass('public.' || pair.target_name) IS NULL THEN
            RAISE EXCEPTION 'selected rollback backup predates protected table %', pair.target_name;
        END IF;
        predicate := 'to_jsonb(target) @> to_jsonb(source)';
        IF pair.source_name = 'revoked_api_keys' THEN
            predicate := predicate || CASE WHEN modern THEN ' AND target.is_revoked' ELSE ' AND target.revoked' END;
        ELSIF modern AND pair.source_name = 'withdrawal_requests' THEN
            predicate := '(to_jsonb(target) || jsonb_build_object(''already_withdrawn'', target.is_already_withdrawn)) @> to_jsonb(source)';
        ELSIF modern AND pair.source_name = 'participant_purge_cutoffs' THEN
            predicate := '(to_jsonb(target) || jsonb_build_object(''cutoff'', target.cutoff_at)) @> to_jsonb(source)';
        ELSIF modern AND pair.source_name = 'participant_collection_acknowledgment' THEN
            predicate := '(to_jsonb(target) || jsonb_build_object(''recorded_at'', target.received_at)) @> to_jsonb(source)';
        ELSIF pair.source_name = 'withdrawn_participants' THEN
            predicate := predicate || ' AND target.participation_status = ''NOT_ENROLLED''';
        ELSIF pair.source_name = 'data_collection_settings_revisions' THEN
            predicate := predicate || ' AND target.study_modules = source.study_modules';
        ELSIF pair.source_name = 'published_data_collection_settings' AND rewritten THEN
            predicate := 'target.study_id = source.study_id AND pg_temp.chronicle_collection_settings_v3(target.settings -> ''DataCollection'') = source.setting AND target.modules = source.study_modules';
        ELSIF pair.source_name = 'published_data_collection_settings' THEN
            predicate := 'target.study_id = source.study_id AND target.settings -> ''DataCollection'' = source.setting AND target.modules = source.study_modules';
        ELSIF pair.source_name = 'participant_collection_acknowledgment' AND rewritten THEN
            predicate := '(to_jsonb(target) || (SELECT to_jsonb(decided) FROM pg_temp.chronicle_collection_decision_v3(target.study_id, target.participant_id, target.evidence_api_key_id, target.acknowledged_modules, target.declined_modules, target.unavailable_modules) decided)) @> to_jsonb(source)';
        ELSIF pair.source_name = 'enrollment_invitations' AND rewritten THEN
            predicate := '(to_jsonb(target) || (SELECT to_jsonb(receipt) FROM pg_temp.chronicle_collection_receipt_v3(target.study_id, target.enrollment_random_device_id, target.enrollment_enabled_modules, target.enrollment_required_modules) receipt)) @> to_jsonb(source)';
        END IF;
        unresolved_rows := format('FROM chronicle_restore_continuity.%I source WHERE NOT EXISTS
            (SELECT 1 FROM public.%I target WHERE %s)', pair.source_name, pair.target_name, predicate);
        EXECUTE 'SELECT count(*) ' || unresolved_rows INTO unresolved_continuity;
        IF unresolved_continuity <> 0 AND keeping AND pair.source_name IN ('participant_collection_acknowledgment',
                'enrollment_invitations', 'data_collection_settings_revisions', 'published_data_collection_settings') THEN
            EXECUTE format('INSERT INTO pg_temp.rollback_kept_facts (kind, fact) SELECT %L, to_jsonb(source) ',
                pair.source_name) || unresolved_rows;
        ELSIF unresolved_continuity <> 0 THEN
            RAISE EXCEPTION 'selected rollback backup predates % protected continuity fact(s)', unresolved_continuity;
        END IF;
    END LOOP;
END $$;
DO $$
DECLARE cutoff_column text := CASE WHEN to_regclass('public.chronicle_storage_history') IS NULL
                                  THEN 'capture_cutoff' ELSE 'capture_cutoff_at' END;
        violated boolean;
BEGIN
    EXECUTE format($verify$
    SELECT EXISTS (
        SELECT 1 FROM chronicle_restore_continuity.restricted_participants source
        JOIN public.study_participants target USING (study_id, participant_id)
        WHERE NOT target.closed_capture_windows @> source.closed_capture_windows
           OR target.hard_stop_generation < source.hard_stop_generation
           OR (source.hard_stopped_at IS NOT NULL
               AND (target.hard_stopped_at IS NULL OR target.hard_stopped_at < source.hard_stopped_at))
           OR (source.participation_status IN ('PAUSED', 'COLLECTION_COMPLETED')
               AND target.participation_status IN ('ENROLLED', 'UNKNOWN'))
           OR (source.participation_status = 'COLLECTION_COMPLETED' AND target.participation_status = 'PAUSED')
           OR (source.capture_cutoff IS NOT NULL
               AND target.participation_status IN ('PAUSED', 'COLLECTION_COMPLETED', 'NOT_ENROLLED')
               AND (target.%1$I IS NULL OR target.%1$I > source.capture_cutoff))
    ) OR EXISTS (
        SELECT 1 FROM chronicle_restore_continuity.archived_studies source
        JOIN public.studies target USING (study_id)
        WHERE NOT target.closed_capture_windows @> source.closed_capture_windows
           OR (source.lifecycle_status <> 'ACTIVE' AND (target.lifecycle_status = 'ACTIVE'
               OR target.collection_closed_at IS NULL OR target.collection_closed_at > source.collection_closed_at))
    )
    $verify$, cutoff_column) INTO violated;
    IF violated THEN
        RAISE EXCEPTION 'Post-restore collection restrictions could not be proven';
    END IF;
END $$;
DROP SCHEMA chronicle_restore_continuity CASCADE;
