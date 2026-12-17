BEGIN;
INSERT INTO candidates(candidate_id) VALUES (gen_random_uuid()) RETURNING candidate_id \gset
INSERT INTO study_participants(study_id,participant_id,candidate_id,participation_status)
VALUES (:'study','fixture',:'candidate_id','ENROLLED');
INSERT INTO devices(study_id,participant_id,random_device_id,device_type,source_device)
VALUES (:'study','fixture',gen_random_uuid(),'Android','{}') RETURNING device_id \gset
SET LOCAL ROLE chronicle_app;
SET LOCAL app.authorized_studies = :'study';
INSERT INTO streams(study_id,study_key,participant_id,device_id,source_id)
SELECT study_id,study_key,'fixture',:device_id,source_id FROM studies CROSS JOIN sources
WHERE study_id=:'study' AND name='android_usage_events' RETURNING stream_id \gset
INSERT INTO uploads(received_at,device_id,records_sent,records_stored,records_duplicate,records_rejected,body_bytes,wire_bytes,family,outcome)
VALUES (now(),:device_id,1,1,0,0,0,0,23,1) RETURNING upload_id \gset
INSERT INTO client_record_ids VALUES (:stream_id,'00000000-0000-4000-8000-000000000123',uuidv7()) RETURNING record_id \gset
INSERT INTO builds (platform,distribution,version,build_number) VALUES ('android','direct','test','102') RETURNING build_id \gset
INSERT INTO android_usage_events
VALUES (date_trunc('milliseconds',uuid_extract_timestamp(:'record_id'::uuid)),:upload_id,:'record_id',:stream_id,now()+interval '30 seconds',-10800,-10800,1,:build_id,0,0,2,2,false,
        'org.study.app','MainActivity','Estudio, Ñ','device','America/Santiago','Activity Resumed');
INSERT INTO app_usage_survey_answers
    (study_id,participant_id,submitted_at,application_label,app_package_name,event_at,time_zone,device_user_names,survey_date)
VALUES (:'study','fixture',now(),'Estudio, Ñ','org.study.app',now()-interval '1 day','Etc/UTC',
        ARRAY['fixture'],(now() AT TIME ZONE 'UTC')::date-1);
COMMIT;
