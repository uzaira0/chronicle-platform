# shellcheck shell=bash
# Sourced in disposable PG19 rehearsals after repository registration.
if [[ ${1:-} != --initialize-only ]]; then
    : "${coverage_before?capture the initial coverage before enrollment}"
fi
# Bind a real enrollment. The trigger must withhold activation until the recovery copy is durable.
export CHRONICLE_CONSENT_AUTHORITY_DIR=/tmp/authority CHRONICLE_CONSENT_SETUP_FILE=/tmp/enrollment/setup.json
export CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=/tmp/working-signing
python3 - <<'PY_KEY'
import hashlib, json, os, uuid
from pathlib import Path
from consent_check import initial_receipt_bundle, write_json

setup = Path(os.environ["CHRONICLE_CONSENT_SETUP_FILE"])
key = Path(os.environ["CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE"])
key_id = str(uuid.uuid4())
write_json(key, initial_receipt_bundle(key_id))
write_json(setup, {**json.loads(setup.read_bytes()), "signing_key_id": key_id,
                   "signing_sha256": hashlib.sha256(key.read_bytes()).hexdigest()})
PY_KEY
if [[ ${1:-} == --initialize-only ]]; then
    python3 /restic_set.py consent-ready
    return 0
fi
# Stop the publisher after restic verified the first history and before it records the pin.
interrupted=0
python3 - <<'PY_INITIAL' || interrupted=$?
import os
import restic_set
from unittest.mock import patch

consent = restic_set.consent_check
publish = consent.write_json

def interrupt(path, data):
    if path == consent.pin_path():
        os._exit(73)
    publish(path, data)

with patch.object(consent, "write_json", side_effect=interrupt):
    restic_set.main(["consent-ready"])
PY_INITIAL
test "$interrupted" = 73
test -f "$CHRONICLE_CONSENT_AUTHORITY_DIR/initializing.json"
test ! -e "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json"
python3 restic_set.py consent-ready
test ! -e "$CHRONICLE_CONSENT_AUTHORITY_DIR/initializing.json"
test -f "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json"
python3 restic_set.py consent-ready
echo "Recovered the interrupted initial consent publication before enrollment."
psql -XqAt -v ON_ERROR_STOP=1 -1 -f - <<'SQL'
WITH candidate AS (INSERT INTO public.candidates(candidate_id) VALUES (gen_random_uuid()) RETURNING candidate_id)
INSERT INTO public.study_participants(study_id,participant_id,candidate_id,participation_status)
SELECT study_id,'synthetic-revocation-marker',candidate_id,'ENROLLED' FROM public.studies CROSS JOIN candidate;
-- Two enrolled phones. The live withdrawal only revokes the requesting key.
DO $$
DECLARE letter text;
BEGIN
    FOREACH letter IN ARRAY ARRAY['d','e'] LOOP
        INSERT INTO public.participant_form_access_codes(access_code_id,token_hash,study_id,participant_id,
            form_kind,issuer_type,issued_by,expires_at)
        SELECT gen_random_uuid(),gen_random_bytes(32),study_id,'synthetic-revocation-marker','ENROLLMENT',
            'RESEARCHER','fixture',now()+interval '1 hour' FROM public.studies;
        UPDATE public.participant_form_access_codes SET exchanged_at=now(),enrollment_attempt_id=gen_random_uuid(),
            enrollment_source_device_hash=repeat('a',64),enrollment_random_device_id=gen_random_uuid(),
            enrollment_manifest_digest=repeat('b',64),enrollment_request_hash=repeat('c',64),
            enrollment_proposed_key_hash=repeat(letter,64),enrollment_replay_expires_at=now()+interval '24 hours',
            enrollment_settings_version=1,enrollment_disclosure_version='1',
            enrollment_enabled_modules='[]',enrollment_required_modules='[]' WHERE exchanged_at IS NULL;
    END LOOP;
END $$;
UPDATE public.participant_form_access_codes SET enrollment_replay_expires_at=now()+interval '24 hours';
SQL
test "$(psql -XqAt -c 'SELECT count(*) FROM public.pending_enrollment_access_codes')" = 2
python3 restic_set.py consent-sync
python3 restic_set.py consent-sync
test "$(psql -XqAt -c 'SELECT seq FROM public.consent_cursor')" = 2
test "$(psql -XqAt -c 'SELECT count(durable_at) FROM public.consent_recovery_outbox')" = 2
psql -XqAt -v ON_ERROR_STOP=1 -1 -f - <<'SQL'
UPDATE public.participant_form_access_codes SET enrollment_replay_expires_at=now()+interval '24 hours';
INSERT INTO public.devices(study_id,participant_id,random_device_id,device_type,source_device)
SELECT study_id,participant_id,enrollment_random_device_id,'Android','{}' FROM public.participant_form_access_codes;
INSERT INTO public.api_keys(key_id,study_id,key_hash,key_prefix,scope,created_by,expires_at,participant_id,random_device_id)
SELECT gen_random_uuid(),study_id,enrollment_proposed_key_hash,'test','WRITE','fixture',now()+interval '1 day',
    participant_id,enrollment_random_device_id FROM public.participant_form_access_codes;
SQL
test "$(psql -XqAt -c 'SELECT count(activated_at) FROM public.consent_recovery_outbox')" = 2
bash backup.sh
confirmed=$(python3 restic_set.py status | python3 -c '
import sys, json
status = json.load(sys.stdin)
assert status["receipt"]["phone_coverage_published"] is True
print(status["manifest_id"])')
test "$(psql -XqAt -c 'TABLE public.backup_coverage')" != "$coverage_before"
RESTIC_PASSWORD_FILE=/dev/stdin python3 restic_set.py verify "$confirmed" </tmp/password2 |
    python3 -c 'import sys,json; r=json.load(sys.stdin); assert r["continuity"] is True and r["live_consent"] is True'
psql -XqAt -v ON_ERROR_STOP=1 -1 -f - <<'SQL'
INSERT INTO public.mobile_withdrawal_requests(request_id,api_key_id,study_id,participant_id,random_device_id,is_already_withdrawn)
SELECT gen_random_uuid(),key_id,study_id,participant_id,random_device_id,false FROM public.api_keys WHERE key_hash=repeat('d',64);
UPDATE public.study_participants SET participation_status='NOT_ENROLLED' WHERE participant_id='synthetic-revocation-marker';
UPDATE public.api_keys SET is_revoked=true WHERE key_hash=repeat('d',64);
SQL
test "$(psql -XqAt -c 'SELECT count(*) FROM public.api_keys WHERE NOT is_revoked')" = 1
coverage_after_enrollment=$(psql -XqAt -c 'TABLE public.backup_coverage')
withdrawal="SELECT public.chronicle_withdrawal_durable(request_id,api_key_id) FROM public.mobile_withdrawal_requests"
test "$(psql -XqAt -c "$withdrawal")" = f
# The independent history still matches, but a local withdrawal is already committed.
python3 - <<'PY_PENDING'
import os
import restic_set as backup

db = backup.postgres()
repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
identity, timeline, _, _ = backup.selfcheck.psql(db, backup.PAIR).split("|")
source = {"system_identifier": identity, "timeline": int(timeline), "database": db}
try:
    backup.consent_check.rotate_receipts(repo, db, source, 1)
except ValueError as error:
    if str(error) != "synchronize consent before receipt rotation":
        raise
else:
    raise RuntimeError("rotation ignored a pending withdrawal")
print("Receipt rotation refused before withdrawal synchronization")
PY_PENDING
if [[ ${1:-} == --check-authority ]]; then
    check_authority 1
    test "$(psql -XqAt -c "$withdrawal")" = f
fi
python3 restic_set.py verify "$confirmed" |
    python3 -c 'import sys,json; r=json.load(sys.stdin); assert r["continuity"] is True and r["live_consent"] is False'
python3 restic_set.py consent-pending
test "$(psql -XqAt -c "$withdrawal")" = t
test "$(psql -XqAt -c 'SELECT seq FROM public.consent_cursor')" = 4
python3 restic_set.py verify "$confirmed" |
    python3 -c 'import sys,json; assert json.load(sys.stdin)["continuity"] is False'
# Replay only in the disposable restored database. The original set remains stale.
python3 restic_set.py rehearse-restrictions "$confirmed" | python3 -c '
import json, sys
r = json.load(sys.stdin)
assert r["manifest_id"] == sys.argv[1] and r["activated"] is False
assert r["rehearsed"] == {"WITHDRAWAL": 1, "REVOKE": 1, "additional_keys": 1}' "$confirmed"
test "$(psql -XqAt -c 'SELECT seq FROM public.consent_cursor')" = 4
# A second phone finds the first receipt and only revokes its own key.
psql -XqAt -v ON_ERROR_STOP=1 -1 -f - <<'SQL'
INSERT INTO public.mobile_withdrawal_requests(request_id,api_key_id,study_id,participant_id,random_device_id,is_already_withdrawn)
SELECT gen_random_uuid(),key_id,study_id,participant_id,random_device_id,true FROM public.api_keys WHERE key_hash=repeat('e',64);
UPDATE public.api_keys SET is_revoked=true WHERE key_hash=repeat('e',64);
DO $$ BEGIN
    ASSERT EXISTS (
        SELECT FROM public.study_participants p
        JOIN public.mobile_withdrawal_requests w USING (study_id, participant_id)
        JOIN public.mobile_withdrawal_requests later USING (study_id, participant_id)
        WHERE NOT w.is_already_withdrawn AND later.is_already_withdrawn AND later.created_at > w.created_at
          AND p.hard_stop_generation=1 AND p.hard_stopped_at=w.created_at AND p.capture_cutoff_at=w.created_at
    );
END $$;
SQL
python3 restic_set.py consent-pending
test "$(psql -XqAt -c 'SELECT seq FROM public.consent_cursor')" = 6
test "$(psql -XqAt -c 'TABLE public.backup_coverage')" = "$coverage_after_enrollment"
if grep -aR -q 'synthetic-revocation-marker' /backups /tmp/authority; then exit 1; fi
