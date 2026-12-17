#!/bin/bash
# Payload, wire and stream-day bytes per profile (calib_payload.py): byte counts only, no database, no timing lock.
cd "$(dirname "$0")" || exit 1
mkdir -p calib raw || exit 1
df -h ~ | tail -1
"${CAP_BENCH:-../bench}/.venv/bin/python" -I -u calib_payload.py calib/payload.jsonl raw calib/bytes-codec-tablet.jsonl > calib/payload.log 2>&1
echo "payload exit $?"
