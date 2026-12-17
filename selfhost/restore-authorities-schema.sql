CREATE TABLE chronicle_restore_continuity.participant_purge_cutoffs
    (LIKE public.participant_purge_cutoffs);
CREATE TABLE chronicle_restore_continuity.participant_collection_acknowledgment
    (LIKE public.participant_collection_acknowledgment);
DO $$
BEGIN
    IF to_regclass('public.chronicle_storage_history') IS NOT NULL THEN
        CREATE TABLE chronicle_restore_continuity.participant_token_key AS
            SELECT is_singleton AS singleton, key_bytes FROM public.participant_token_keys;
        ALTER TABLE chronicle_restore_continuity.participant_collection_acknowledgment
            RENAME COLUMN received_at TO recorded_at;
        ALTER TABLE chronicle_restore_continuity.participant_purge_cutoffs RENAME COLUMN cutoff_at TO cutoff;
    ELSE
        CREATE TABLE chronicle_restore_continuity.participant_token_key AS
            SELECT singleton, key_bytes FROM public.chronicle_participant_token_key;
    END IF;
END $$;
ALTER TABLE chronicle_restore_continuity.checkpoint
    ADD COLUMN purge_cutoff_count BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN collection_acknowledgment_count BIGINT NOT NULL DEFAULT 0;
