#!/usr/bin/env bash
# Sourced by storage-postgres19.sh --http. All services share the isolated PG19 loopback.
http_certificates() {
    : "${image:?}"
    replica_config=$(docker volume create)
    receipt_socket=$(docker volume create)
    pg_tls=$(docker volume create)
    app_tls=$(docker volume create)
    web_tls=$(docker volume create)
    docker run --rm --network none --user 0 --entrypoint bash \
        -v "$PWD/selfhost/cert-init.sh:/cert-init.sh:ro" -v "$web_tls:/tls" \
        -v "$pg_tls:/postgres-tls" -v "$app_tls:/backend-tls" \
        -e DASHBOARD_EXPOSURE=internal -e POSTGRES_TLS_DIR=/postgres-tls -e BACKEND_TLS_DIR=/backend-tls \
        "$image" /cert-init.sh
    docker run --rm --network none --user 0 --entrypoint bash -v "$receipt_socket:/socket" \
        -v "$replica_config:/replica" -v "$PWD/selfhost/config:/config:ro" "$image" -ec '
        chown 26:101 /socket
        chmod 2710 /socket
        cp /config/*.template /replica/
        sed "s/http-port: 40320/http-port: 40321/;s/https-port: 8443/https-port: 8444/" \
            /config/jetty.yaml.template >/replica/jetty.yaml.template
        chmod 644 /replica/jetty.yaml.template'
    options+=(-v "$pg_tls:/etc/postgres-tls:ro")
    args+=(-c ssl=on -c ssl_cert_file=/etc/postgres-tls/postgres.crt -c ssl_key_file=/etc/postgres-tls/postgres.key)
}

http_downloads() {
    : "${cid:?}" "${proxy_image:?}" "${http_backend:?}" "${client_image:?}"
    local password study operation
    local -a isolated=(--network "container:$cid" --pull=never)
    password=$(openssl rand -hex 24)
    export DASHBOARD_PASSWORD_HASH JWT_SECRET CHRONICLE_SECURITY_METRICS_PASSWORD CHRONICLE_INTERNAL_WEB_SECRET
    DASHBOARD_PASSWORD_HASH=$(printf '%s\n' "$password" | docker run -i --rm --network none --entrypoint caddy "$proxy_image" hash-password)
    JWT_SECRET=$(openssl rand -hex 64)
    CHRONICLE_SECURITY_METRICS_PASSWORD=$(openssl rand -hex 32)
    CHRONICLE_INTERNAL_WEB_SECRET=$(openssl rand -hex 32)
    start_backend() {
        docker run -d "${isolated[@]}" --memory=3g --cpus=3 \
        --tmpfs /server/scratch:uid=100,gid=101 --tmpfs /server/rendered-config:uid=100,gid=101 \
        --tmpfs /var/log/chronicle:uid=100,gid=101 -v "$1:/server/config:ro" \
        -v "$receipt_socket:/run/chronicle-receipt:ro" -e CHRONICLE_RECEIPT_SOCKET=/run/chronicle-receipt/authority.sock \
        -e CHRONICLE_PUBLIC_BASE_URL=https://127.0.0.1:8081 \
        -v "$pg_tls:/etc/postgres-tls:ro" -v "$app_tls:/server/tls:ro" \
        -e CHRONICLE_SECURITY_REQUIRE_MFA=false -e POSTGRES_APP_PASSWORD -e DASHBOARD_PASSWORD_HASH -e JWT_SECRET \
        -e CHRONICLE_SECURITY_METRICS_PASSWORD -e CHRONICLE_INTERNAL_WEB_SECRET \
        -e POSTGRES_HOST=127.0.0.1 -e CHRONICLE_SERVER_ARGS='local postgres' \
        --entrypoint /bin/sh "$http_backend" /server/backend-entrypoint.sh
    }
    # The first scheduled scan runs without an authenticated researcher.
    local expired
    expired=$(sql -c "WITH added AS (
        INSERT INTO studies(study_id,title) VALUES (gen_random_uuid(),'Scheduled archive fixture') RETURNING study_id
    ) INSERT INTO study_limits(study_id,data_retention,study_ends_at)
        SELECT study_id,'{}'::jsonb,now()-interval '1 hour' FROM added RETURNING study_id")
    [[ "$expired" =~ ^[0-9a-f-]{36}$ ]]
    app=$(start_backend "$PWD/selfhost/config")
    replica=$(start_backend "$replica_config")
    local transport
    # Use the shipped v4 route, including its TLS and connection limits, on both loopback ports.
    transport=$(sed -n '/^(chronicle_update_fence) {$/,/^}$/p; /^(chronicle_backend) {$/,/^}$/p; /^(chronicle_mobile_v4) {$/,/^}$/p' selfhost/caddy/snippets.caddy |
        sed 's/backend:8443/127.0.0.1:{args[0]}/g
             /reverse_proxy @mobile_batches /a\
                header_down X-Fixture-Batch yes
        ')
    web=$(docker run -d "${isolated[@]}" --tmpfs /etc/caddy/certs:mode=1777,size=1m -v "$web_tls:/tls:ro" -v "$app_tls:/etc/caddy/backend-tls:ro" \
        -e CHRONICLE_INTERNAL_WEB_SECRET -e MOBILE_TRANSPORT="$transport" --entrypoint sh "$proxy_image" -ec '
        cat >/tmp/Caddyfile << "EOF"
{
    admin off
    metrics
    auto_https off
}
import /tmp/transport.caddy
http://127.0.0.1:8083 {
    metrics /metrics
}
https://127.0.0.1:8082 {
    header X-Fixture-Replica 2
    tls /tls/dashboard-cert.pem /tls/dashboard-key.pem
    import chronicle_update_fence
    route {
        import chronicle_mobile_v4 8444
    }
}
https://127.0.0.1:8081 {
    header X-Fixture-Replica 1
    tls /tls/dashboard-cert.pem /tls/dashboard-key.pem
    uri replace /chronicle/api/web/ /chronicle/v3/ 1
    import chronicle_update_fence
    route {
        import chronicle_mobile_v4 8443
    }
    reverse_proxy https://127.0.0.1:8443 {
        header_up X-Chronicle-Internal-Web {$CHRONICLE_INTERNAL_WEB_SECRET}
        transport http {
            tls_trust_pool file /etc/caddy/backend-tls/backend.crt
        }
    }
}
EOF
        printf "%s\n" "$MOBILE_TRANSPORT" >/tmp/transport.caddy
        exec caddy run --config /tmp/Caddyfile')
    client_id=$(docker run -d "${isolated[@]}" --ulimit nofile=4096:4096 --entrypoint sleep \
        --tmpfs /backups:uid=26,gid=26,mode=0700,size=256m --tmpfs /tmp:mode=1777,size=64m \
        -v "$PWD/tests/security/fixtures/restic-withdrawal.sh:/restic-withdrawal.sh:ro" \
        -v "$PWD/tests/security/storage-backup19.sh:/check.sh:ro" \
        -v "$receipt_socket:/run/chronicle-receipt" -e CHRONICLE_RECEIPT_SOCKET=/run/chronicle-receipt/authority.sock \
        -e CHRONICLE_BACKUP_ENGINE=restic -e RESTIC_REPOSITORY=/backups/restic \
        -e POSTGRES_USER="${owner:?}" -e POSTGRES_DB=chronicle -e POSTGRES_HOST=127.0.0.1 \
        -v "$PWD/generated:/fixture/generated:ro" -v "$PWD/selfhost/chronicle_ops:/fixture/selfhost/chronicle_ops:ro" \
        -v "$PWD/tests/deployment/selfhost-client.py:/fixture/tests/deployment/selfhost-client.py:ro" "$client_image" infinity)
    docker exec "$web" cat /tls/dashboard-ca.crt | docker exec -i "$client_id" sh -c 'cat >/tmp/dashboard-ca.crt'
    local attempt
    for attempt in {1..120}; do
        if docker exec "$app" wget -q -T 2 -O /dev/null http://127.0.0.1:40320/chronicle/internal/health/ready 2>/dev/null &&
           docker exec "$replica" wget -q -T 2 -O /dev/null http://127.0.0.1:40321/chronicle/internal/health/ready 2>/dev/null; then break; fi
        if [[ $attempt == 120 || $(docker inspect -f '{{.State.Running}}' "$app") != true ]]; then
            docker logs --tail 50 "$replica" >&2
            docker logs --tail 50 "$app" >&2
            return 1
        fi
        sleep 1
    done
    # Preserve the shipped outer route above. A top-level path route sorts ahead of the fence.
    docker exec "$web" touch /etc/caddy/certs/.chronicle-ingress-closed
    docker exec -i "$client_id" python3 - <<'PY'
from http.client import HTTPSConnection
import ssl

context = ssl.create_default_context(cafile="/tmp/dashboard-ca.crt")
for port in (8081, 8082):
    connection = HTTPSConnection("127.0.0.1", port, context=context, timeout=10)
    connection.request("POST", "/chronicle/v4/study/00000000-0000-4000-8000-000000000001/participant/replay/android",
                       b"[]", {"Content-Type": "application/json"})
    response = connection.getresponse()
    if response.status != 503 or response.getheader("Retry-After") != "1" or response.read() != b"Update in progress":
        raise SystemExit(f"Expected mobile maintenance response on {port}, got {response.status}")
    connection.close()
PY
    docker exec "$web" rm /etc/caddy/certs/.chronicle-ingress-closed
    echo 'PASS mobile ingress returned 503 and Retry-After on both listeners'
    dashboard_request() {
        printf '%s\n' "$password" | docker exec -i "$client_id" python3 -B /fixture/tests/deployment/selfhost-client.py \
            --ca /tmp/dashboard-ca.crt --management https://127.0.0.1:8081 --records /tmp/records.json "$@"
    }
    dashboard_request --create-study
    study=$(docker exec "$client_id" python3 -c 'import json; print(json.load(open("/tmp/records.json"))["study"])')
    [[ "$study" =~ ^[0-9a-f-]{36}$ ]]
    sql -v study="$study" < tests/security/fixtures/storage-http19.sql
    docker exec -i "$client_id" python3 - <<'PY'
import json
from pathlib import Path
path = Path("/tmp/records.json")
data = json.loads(path.read_text())
data.update(survey=True, participant="fixture", usage=dict(studyId=data["study"], participantId="fixture",
    clientEventId="00000000-0000-4000-8000-000000000123", appPackageName="org.study.app",
    applicationLabel="Estudio, Ñ", timezone="America/Santiago", uncertainReread=False))
path.write_text(json.dumps(data))
PY
    dashboard_request --assert-usage
    docker exec -e POSTGRES_PASSWORD "$client_id" bash /check.sh --inside --initialize-only
    docker exec -i "$client_id" sh -c 'cat >/tmp/purge.py' <tests/security/fixtures/storage-http19-purge.py
    purge_request() {
        printf '%s\n' "$password" | docker exec -i "$client_id" python3 -B /tmp/purge.py "$@" || {
            docker logs --tail 220 "$app" >&2
            docker exec "$cid" bash -c 'grep -h "ERROR:" "$PGDATA"/log/* | tail -10' >&2
            return 1
        }
    }
    operation=$(purge_request)
    [[ "$operation" =~ ^[0-9a-f-]{36}$ ]]
    [[ $(sql -c "SELECT count(*) FROM consent_recovery_outbox WHERE event_id='$operation'
        AND kind='ERASURE' AND durable_at IS NULL") == 1 ]]
    [[ $(sql -c 'SELECT count(*) FROM android_usage_events') == 1 ]]
    local -a authority=(-e POSTGRES_PASSWORD_FILE=/tmp/db-password \
        -e RESTIC_PASSWORD_FILE=/tmp/password1 -e CHRONICLE_CONSENT_AUTHORITY_DIR=/tmp/authority \
        -e CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=/tmp/working-signing -e CHRONICLE_CONSENT_SETUP_FILE=/tmp/enrollment/setup.json -e CHRONICLE_POSTGRES_ID_FILE=/tmp/system-id \
        "$client_id")
    docker exec "${authority[@]}" python3 /restic_set.py consent-sync
    purge_request "$operation"
    [[ $(sql -c "SELECT count(*) FROM data_deletion_operations WHERE study_id='$study'
        AND operation_id='$operation' AND mode='COLLECTED_DATA_PURGE'
        AND status='COMPLETED' AND length(proof_hash)>0 AND completed_at IS NOT NULL
        AND NOT EXISTS (SELECT FROM android_usage_events)
        AND NOT EXISTS (SELECT FROM client_record_ids)
        AND NOT EXISTS (SELECT FROM app_usage_survey_answers)
        AND EXISTS (SELECT FROM study_participants WHERE study_id='$study' AND participant_id='fixture')") == 1 ]]
    docker exec "$cid" bash -ec 'if grep -hE "ERROR: .*relation .*does not exist" "$PGDATA"/log/*; then exit 1; fi'
    echo 'PASS purge preview, withheld exports, owner erasure and durable proof'
    # Exercise doctor's exact rejection against an independent repository in the disposable tmpfs.
    docker exec -i -e RESTIC_REPOSITORY=/backups/keyring-test "${authority[@]}" bash -seu -o pipefail <<'KEYRING'
restic --no-cache init --quiet
reject_copy() {
    if python3 /restic_set.py keyring-check 2>/tmp/keyring-error; then
        echo 'An absent or unrelated recovery keyring passed verification' >&2
        exit 1
    fi
    grep -Fxq 'Encrypted backup check failed: verified keyring does not match this database' /tmp/keyring-error
}
reject_copy
printf 'unrelated fixture' | restic --no-cache backup --quiet --stdin --stdin-filename chronicle-keyring.per --tag chronicle-rotation-keyring
reject_copy
KEYRING
    sql -c "SELECT encode(sha256(pg_read_binary_file('/var/lib/postgresql/tde-keyring/chronicle-keyring.per')), 'hex')" |
        docker exec -i -e RESTIC_REPOSITORY=/backups/keyring-test "${authority[@]}" python3 /restic_set.py keyring-copy
    docker exec -e RESTIC_REPOSITORY=/backups/keyring-test "${authority[@]}" python3 /restic_set.py keyring-check
    echo 'PASS encrypted repository refused missing and wrong keyrings and verified the live copy'
    docker exec -d "${authority[@]}" python3 /receipt_authority.py
    docker exec -d "${authority[@]}" bash -c 'while sleep 15; do python3 /restic_set.py consent-pending; done'
    docker exec -i "$client_id" sh -c 'cat >/tmp/replay.py' <tests/security/fixtures/storage-http19-replay.py
    local replay sensor_ids
    replay=$(printf '%s\n' "$password" | docker exec -i -e PYTHONPATH=/ "${authority[@]}" python3 -B /tmp/replay.py)
    read -r study sensor_ids <<<"$replay"
    [[ "$study" =~ ^[0-9a-f-]{36}$ ]]
    [[ $(sql -c "SELECT count(*) FROM participant_collection_acknowledgment
        WHERE study_id='$study' AND participant_id='replay'") == 1 ]]
    local totals
    totals=$(sql -c "SELECT count(*), sum(records_sent), sum(records_stored), sum(records_duplicate),
        sum(records_rejected), bool_and(settings_revision IS NOT NULL AND decision_seq IS NOT NULL)
        FROM uploads JOIN devices USING (device_id)
        WHERE study_id='$study' AND participant_id='replay' AND family=5")
    [[ "$totals" == '1001|1001|1|1000|0|t' ]] || { echo "Unexpected battery upload totals $totals" >&2; return 1; }
    [[ $(sql -c "SELECT count(*) FROM android_battery_readings JOIN streams USING (stream_id)
        WHERE study_id='$study' AND participant_id='replay'") == 1 ]]
    totals=$(sql -c "SELECT count(*), sum(records_stored), sum(records_duplicate), sum(records_rejected)
        FROM uploads JOIN devices USING (device_id)
        WHERE study_id='$study' AND participant_id='replay' AND family=27")
    [[ "$totals" == '2|1|1|0' ]] || { echo "Unexpected release totals $totals" >&2; return 1; }
    [[ $(sql -c "SELECT count(*), sum(r.row_count), sum(c.loss_count), max(c.counter_sequence)
        FROM release_spans r JOIN streams s USING (stream_id)
        JOIN upload_loss_counts c ON c.device_id=s.device_id AND c.source_id=r.source_id
        WHERE s.study_id='$study' AND s.participant_id='replay'") == '1|7|7|3' ]]
    echo 'PASS two replicas acknowledged one pressure release without doubling the counter'
    totals=$(sql -c "SELECT sum(reading_count), count(DISTINCT b.tableoid), bool_and(pg_tde_is_encrypted(b.tableoid))
        FROM android_sensor_bursts b JOIN streams USING (stream_id, study_key)
        WHERE study_id='$study' AND participant_id='replay'")
    [[ "$totals" == '3|1|t' ]] || { echo "Unexpected sensor retry totals $totals" >&2; return 1; }
    totals=$(sql -c "SELECT string_agg(sample_id::text, ',' ORDER BY sample_id)
        FROM android_sensor_bursts JOIN client_sensor_ids USING (stream_id, capture_seq)
        JOIN streams USING (stream_id, study_key)
        WHERE study_id='$study' AND participant_id='replay'")
    [[ -n "$sensor_ids" && "$totals" == "$sensor_ids" ]] || { echo 'Stored sensor IDs differ' >&2; return 1; }
    echo 'PASS sensor 503 and Retry-After, two replicas retained three readings in one encrypted leaf'
    local member logs
    for member in "$app" "$replica"; do
        logs=$(docker logs "$member" 2>&1 | tr -d '\000')
        [[ "$logs" == *'Members {size:2,'* ]] || { echo 'Backend never joined the two-member cluster' >&2; return 1; }
        [[ "$logs" != *DuplicateTaskException* && "$logs" != *'Unable to schedule task'* ]] || { echo 'Task registration failed during startup' >&2; return 1; }
    done
    [[ $(sql -c "SELECT s.lifecycle_status,s.collection_closed_at=l.study_ends_at,e.changed_by,
        a.principal_type,a.principal_id,a.principal_securable_id
        FROM studies s JOIN study_limits l USING (study_id)
        JOIN study_lifecycle_events e USING (study_id) JOIN audit a USING (study_id)
        WHERE s.study_id='$expired' AND e.new_status='ARCHIVED' AND a.action='ARCHIVE_STUDY'") == "ARCHIVED|t|system|USER|Chronicle|00000000-0000-0000-0000-000000000001" ]] || {
        echo 'Scheduled expiry did not close the study once at its deadline with a Chronicle audit' >&2
        return 1
    }
    echo 'PASS scheduled archive preserved the deadline and recorded Chronicle as the actor'
    echo 'PASS two backend replicas preserved one sample through 1,000 retries'
}
