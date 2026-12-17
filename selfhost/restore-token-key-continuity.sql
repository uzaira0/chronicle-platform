DO $$
DECLARE restored_key bytea;
BEGIN
    IF to_regclass('public.chronicle_storage_history') IS NOT NULL THEN
        SELECT CASE WHEN is_singleton THEN key_bytes END INTO STRICT restored_key
        FROM public.participant_token_keys;
    ELSE
        IF (SELECT contract_version FROM chronicle_restore_continuity.checkpoint) <> 8 THEN
            RAISE EXCEPTION 'Selected backup cannot preserve PG19 restore authorities';
        END IF;
        SELECT CASE WHEN singleton THEN key_bytes END INTO STRICT restored_key
        FROM public.chronicle_participant_token_key;
    END IF;
    IF (SELECT count(*) FROM chronicle_restore_continuity.participant_token_key) <> 1
       OR NOT EXISTS (
           SELECT 1 FROM chronicle_restore_continuity.participant_token_key captured
           WHERE captured.singleton AND captured.key_bytes = restored_key
       ) THEN
        RAISE EXCEPTION 'Participant token key differs from protected restore checkpoint';
    END IF;
END $$;
