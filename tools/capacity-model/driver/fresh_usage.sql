-- Same connection as usage_holdout.sql. Verify the complete export before measuring.
DO $$
BEGIN
    ASSERT (SELECT bool_and(pg_tde_is_encrypted(t::regclass))
            FROM unnest(ARRAY['android_usage_events','client_record_ids']) t);
    ASSERT (SELECT count(*)=(SELECT rows FROM workload) FROM client_record_ids);
    ASSERT (SELECT count(*)=(SELECT rows FROM workload) FROM android_usage_events);
    ASSERT (SELECT count(*)=(SELECT rows FROM workload) FROM export_chronicle_usage_events);
    ASSERT NOT EXISTS (
        SELECT study_id::text,participant_id,package,activity,'Activity Resumed',1,ts,'America/Santiago','device',
               label,received_at,random_device_id,client_id,false,'reported_at_read' FROM sample
        EXCEPT ALL SELECT * FROM export_chronicle_usage_events
    );
END $$;
DROP TABLE sample,workload;
VACUUM android_usage_events;
VACUUM client_record_ids;
CHECKPOINT;
SELECT jsonb_build_object('distribution',:'distribution','image',:'image','profile',:'profile'::jsonb,
    'rows',:devices * :days * :batch,'initial_database_bytes',:initial_bytes,
    'loaded_database_bytes',pg_database_size(current_database()),'inline_wal_bytes',:new_wal,
    'total_bytes',sum(pg_total_relation_size(t))) ||
    jsonb_object_agg(t::text,jsonb_build_object('table_bytes',pg_table_size(t),
         'index_bytes',pg_indexes_size(t),'toast_bytes',pg_total_relation_size(reltoastrelid)))
FROM unnest(ARRAY['android_usage_events','client_record_ids']::regclass[]) t
JOIN pg_class ON oid=t;
