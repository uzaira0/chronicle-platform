#!/bin/bash
# Item 98 with --blocks again at 150 and 1,500 readings a burst, after the driver stopped scanning the partitions
# between the load's CHECKPOINT and autovacuum. The scan logged 688,474 hint images on the September heap.
# The later freeze's 540,013 images came from a separate statistics counter. This script archives any original
# --blocks captures as *.blk.countscan.json before replacing them. The scan followed the load, and the vacuum
# phases reflect its effects. Own container schema-bench-pg19-mq98 (port 55432), removed at the end.
S="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
CAP_BENCH="$(cd "${CAP_BENCH:-$S/../../bench}" && pwd -P)" || exit 1
export CAP_BENCH
B=${CAP_BENCH:?set CAP_BENCH to the benchmark directory}
mkdir -p "$S/logs" || exit 1
LOGS=$S/logs
cd "$B" || exit 1
PY=".venv/bin/python -I -u"
run() {  # run NAME LOG TIMEOUT COMMAND...
  local name=$1 log=$2 to=$3 rc f; shift 3
  f=$(df -g ~ | awk 'NR==2 {print $4}')
  if [ "$f" -lt 40 ]; then echo "$(date +%T) STOP: $f GiB free, below 40"; return 1; fi
  python3 -I bench_lock.py acquire "bench-$name" 10
  echo "$(date +%T) start $name"
  timeout "$to" "$@" > "$LOGS/$log" 2>&1
  rc=$?
  echo "$(date +%T) end $name exit $rc"
  python3 -I bench_lock.py release "bench-$name"
  return $rc
}
for f in mq98_ckpt.byrel.blk mq98_ckpt.byrel.b1500.blk; do
  [ -f "$LOGS/$f.json" ] && [ ! -f "$LOGS/$f.countscan.json" ] && mv "$LOGS/$f.json" "$LOGS/$f.countscan.json"
done
df -h ~ | tail -1
run mq98c-start mq98c-server.log 600 env C_NAME=schema-bench-pg19-mq98 C_PORT=55432 \
  C_EXTRA="-c max_wal_size=4GB -c checkpoint_timeout=15min -c wal_compression=zstd" bash c30-server.sh start \
  && run mq98c-small mq98c-blk.small.log 3600 $PY "$S/cap_mq98_byrel.py" --byrel --blocks --small \
  && run mq98c-150 mq98c-blk.log 10800 $PY "$S/cap_mq98_byrel.py" --byrel --blocks \
  && run mq98c-1500 mq98c-blk.b1500.log 10800 $PY "$S/cap_mq98_byrel.py" --byrel --blocks --burst 1500
run mq98c-stop mq98c-server-stop.log 600 env C_NAME=schema-bench-pg19-mq98 bash c30-server.sh stop
df -h ~ | tail -1
echo "$(date +%T) cap-mq98-blocks-rerun done"
