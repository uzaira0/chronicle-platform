SET plpgsql.check_asserts = on;
SET timezone = 'UTC';
\if :{?profile}
SELECT (p->>'devices')::int AS devices, (p->>'days')::int AS days, (p->>'events_per_day')::int AS batch
FROM (VALUES (:'profile'::jsonb)) input(p) \gset
\else
\set devices 10
\set days 30
\set batch 197
\endif
CREATE TEMP TABLE workload AS SELECT :devices * :days AS receipts, :batch AS batch, :devices * :days * :batch AS rows;
\if :{?fresh}
SELECT pg_database_size(current_database()) AS initial_bytes \gset
INSERT INTO studies(study_id,title) VALUES ('00000000-0000-0000-0000-000000000001','Usage measurement');
WITH created AS (
    INSERT INTO candidates(candidate_id) SELECT gen_random_uuid() FROM generate_series(1,:devices) RETURNING candidate_id
)
INSERT INTO study_participants(study_id,participant_id,candidate_id,participation_status)
SELECT study_id,'participant-'||row_number() OVER (),candidate_id,'ENROLLED' FROM studies CROSS JOIN created;
INSERT INTO devices(study_id,participant_id,random_device_id,device_type,source_device)
SELECT study_id,participant_id,md5(participant_id)::uuid,'Android','{}' FROM study_participants ORDER BY participant_id;
\set provenance 2
\else
\set provenance 1
INSERT INTO studies VALUES ('00000000-0000-0000-0000-000000000001','{}');
INSERT INTO study_participants (study_id,participant_id)
SELECT study_id,'participant-'||i FROM studies CROSS JOIN generate_series(1,:devices) i;
INSERT INTO devices (study_id,participant_id,random_device_id)
SELECT study_id,participant_id,md5(participant_id)::uuid FROM study_participants ORDER BY participant_id;
\endif
SET ROLE chronicle_app;
SET app.authorized_studies = '00000000-0000-0000-0000-000000000001';
INSERT INTO streams (study_id,study_key,participant_id,device_id,source_id)
SELECT study_id,study_key,participant_id,device_id,source_id
FROM devices JOIN studies USING(study_id) CROSS JOIN sources WHERE name='android_usage_events' ORDER BY device_id;
INSERT INTO builds (platform,distribution,version,build_number) VALUES ('android','direct','test','102');
INSERT INTO uploads (received_at,device_id,records_sent,records_stored,records_duplicate,records_rejected,body_bytes,wire_bytes,family,outcome)
SELECT timestamptz '2026-06-01' + day_no * interval '1 day',device_id,:batch,:batch,0,0,0,0,23,1
FROM devices CROSS JOIN generate_series(1,:days) day_no ORDER BY day_no,device_id;
RESET ROLE;

-- Synthetic readings in device-day order.
CREATE TEMP TABLE sample AS
WITH events AS (
    SELECT u.*,s.stream_id,s.study_id,s.participant_id,d.random_device_id,i,
\if :{?profile}
           received_at - interval '1 day' + interval '400 seconds' * i + device_id * interval '37 milliseconds' AS ts,
           (:'profile'::jsonb->'pattern')->((i-1)%jsonb_array_length(:'profile'::jsonb->'pattern')) AS widths,
           md5('forward-'||upload_id||':'||i) AS h
\else
           received_at - interval '1 day' + interval '400 seconds' * i AS ts,
           md5(upload_id||':'||i) AS h
\endif
    FROM uploads u JOIN streams s USING(device_id) JOIN devices d USING(device_id)
    CROSS JOIN generate_series(1,:batch) i
)
SELECT *, (left(h,12)||'4'||substr(h,14,3)||'8'||substr(h,18))::uuid::text AS client_id,
\if :{?profile}
       (lpad(to_hex((extract(epoch FROM ts)*1000)::bigint),12,'0')||'7'||left(h,3)||'8'||right(h,15))::uuid AS record_id,
       rpad('org.study.app'||i,(widths->>0)::int,'x') AS package,
       rpad('study.MainActivity'||i,(widths->>1)::int,'y') AS activity,
       CASE WHEN (widths->>2)::int > 2032 THEN
           (SELECT left(string_agg(md5(h||n),'' ORDER BY n),(widths->>2)::int)
            FROM generate_series(1,ceil((widths->>2)::int/32.0)::int) n)
       ELSE rpad('App'||i,(widths->>2)::int,'z') END AS label
\else
       (lpad(to_hex((extract(epoch FROM ts)*1000)::bigint),12,'0')||'70008000000000000000')::uuid AS record_id,
       'org.study.app'||(i%37) AS package, CASE WHEN i%4<>0 THEN 'study.MainActivity' END AS activity,
       CASE WHEN i%5=0 THEN repeat('測',45) ELSE 'Café' END AS label
\endif
FROM events;
\if :{?profile}
DO $$
BEGIN
    ASSERT (SELECT count(DISTINCT record_id)=count(*) AND bool_and(
        octet_length(package)=(widths->>0)::int AND
        (octet_length(activity) IS NOT DISTINCT FROM (widths->>1)::int) AND
        octet_length(label)=(widths->>2)::int) FROM sample);
END $$;
\endif
GRANT SELECT ON sample TO chronicle_app;

\if :{?fresh}
\else
CHECKPOINT;
SELECT pg_current_wal_insert_lsn() AS old_start \gset
INSERT INTO usage_v17
SELECT study_id::text,participant_id,package,activity,'Activity Resumed',1,ts,'America/Santiago','device',label,
       received_at,client_id,random_device_id,2,false FROM sample ORDER BY upload_id,i;
SELECT pg_current_wal_insert_lsn()-:'old_start' AS old_wal \gset

\endif
CHECKPOINT;
SELECT pg_current_wal_insert_lsn() AS new_start \gset
BEGIN;
SET LOCAL ROLE chronicle_app;
INSERT INTO client_record_ids
SELECT stream_id,client_id,record_id FROM sample ORDER BY upload_id,i;
INSERT INTO android_usage_events
SELECT ts,upload_id,record_id,stream_id,ts+interval '30 seconds',-14400,-14400,1,1,0,0,:provenance,2,false,
       package,activity,label,'device','America/Santiago','Activity Resumed' FROM sample ORDER BY upload_id,i;
COMMIT;
SELECT pg_current_wal_insert_lsn()-:'new_start' AS new_wal \gset

\if :{?fresh}
\else
DO $$
BEGIN
    ASSERT (SELECT count(*)=(SELECT rows FROM workload) FROM usage_v17);
    ASSERT (SELECT count(*)=(SELECT rows FROM workload) FROM android_usage_events);
    ASSERT (SELECT count(*)=(SELECT rows FROM workload) FROM client_record_ids);
    ASSERT (SELECT count(*)=6 FROM pg_index WHERE indrelid='usage_v17'::regclass);
    ASSERT (SELECT count(*)=(SELECT receipts FROM workload) AND bool_and(n=(SELECT batch FROM workload)) FROM
           (SELECT count(*) n FROM android_usage_events GROUP BY upload_id) q);
    ASSERT (SELECT bool_and(pg_tde_is_encrypted(t::regclass))
            FROM unnest(ARRAY['usage_v17','android_usage_events','client_record_ids']) t);
    ASSERT NOT EXISTS (
        SELECT * FROM usage_v17 EXCEPT ALL
        SELECT s.study_id::text,s.participant_id,e.app_package_name,e.activity_class,e.interaction_type,
               e.event_type,e.occurred_at,e.timezone,e.username,e.application_label,u.received_at,a.client_id,
               d.random_device_id,e.usage_identity_version,e.is_uncertain_reread
        FROM android_usage_events e JOIN client_record_ids a USING(stream_id,record_id)
        JOIN streams s USING(stream_id) JOIN devices d USING(device_id)
        JOIN uploads u USING(upload_id,device_id) WHERE u.family=23
    );
END $$;
VACUUM usage_v17;
VACUUM android_usage_events;
VACUUM client_record_ids;
SELECT jsonb_pretty(jsonb_build_object('v17_wal_bytes',:old_wal,'inline_wal_bytes',:new_wal,
       'server_revision',:'revision',
\if :{?profile}
       'profile',:'profile'::jsonb, 'profile_sha256',encode(sha256(convert_to(:'profile','UTF8')),'hex'),
\endif
       'rows',(SELECT rows FROM workload), 'devices',:devices, 'days',:days, 'events_per_day',:batch) ||
       jsonb_object_agg(t::text,jsonb_build_object('table_bytes',pg_table_size(t),
         'index_bytes',pg_indexes_size(t),'total_bytes',pg_total_relation_size(t),
         'toast_bytes',pg_total_relation_size(reltoastrelid),
         'bytes_per_event',round(pg_total_relation_size(t)::numeric/(SELECT rows FROM workload),2))))
FROM unnest(ARRAY['usage_v17','android_usage_events','client_record_ids']::regclass[]) t
JOIN pg_class ON oid=t;
\endif
