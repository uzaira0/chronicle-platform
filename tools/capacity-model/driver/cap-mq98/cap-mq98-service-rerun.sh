#!/bin/bash
# The service-cadence run again with the insert-vacuum checks and the checkpoints at different points of the load
# (half a 100-burst piece apart): the first --service run checked both at the same chunk ends, so a checkpoint mostly
# followed a vacuum at once. Own container schema-bench-pg19-mq98 (port 55432), removed at the end.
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
run mq98e-start mq98e-server.log 600 env C_NAME=schema-bench-pg19-mq98 C_PORT=55432 \
  C_EXTRA="-c max_wal_size=4GB -c checkpoint_timeout=15min -c wal_compression=zstd" bash c30-server.sh start \
  && run mq98e-svc mq98e-svc.b1500.log 10800 $PY "$S/cap_mq98_byrel.py" --byrel --blocks --service --burst 1500
run mq98e-stop mq98e-server-stop.log 600 env C_NAME=schema-bench-pg19-mq98 bash c30-server.sh stop
df -h ~ | tail -1
echo "$(date +%T) cap-mq98-service-rerun done"
