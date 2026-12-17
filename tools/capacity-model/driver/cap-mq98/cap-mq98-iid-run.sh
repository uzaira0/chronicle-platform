#!/bin/bash
# Item 98 at 150 readings a burst with each burst's payload drawn independently from the pool (--iid-payload), beside
# the fixture's own order (cap-mq98-blocks-rerun.sh): whether the sensor heap's 509 images a checkpoint come from the
# fixture's payload order. Own container schema-bench-pg19-mq98 (port 55432), removed at the end.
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
df -h ~ | tail -1
run mq98d-start mq98d-server.log 600 env C_NAME=schema-bench-pg19-mq98 C_PORT=55432 \
  C_EXTRA="-c max_wal_size=4GB -c checkpoint_timeout=15min -c wal_compression=zstd" bash c30-server.sh start \
  && run mq98d-iid mq98d-blk.iid.log 10800 $PY "$S/cap_mq98_byrel.py" --byrel --blocks --iid-payload
run mq98d-stop mq98d-server-stop.log 600 env C_NAME=schema-bench-pg19-mq98 bash c30-server.sh stop
df -h ~ | tail -1
echo "$(date +%T) cap-mq98-iid-run done"
