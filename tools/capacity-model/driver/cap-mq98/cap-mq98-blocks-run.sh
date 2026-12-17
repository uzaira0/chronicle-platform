#!/bin/bash
# Item 98 again with page fill and block identities (--blocks), and the decided design at the service's cadence
# (--service), for Sol's re-audit of 77a9714c: the primary key's image price at 150 and 1,500 readings a burst, the
# exact count of pages a VACUUM (FREEZE) imaged again, and a replay of weekly partitions with the retry index and
# emulated autovacuum to inform the model. Own container schema-bench-pg19-mq98 (port 55432) with item 98's
# settings; smoke runs first; the container and its volumes are removed at the end (c30-server.sh stop). Under the
# bench timing lock per step.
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
run mq98b-start mq98b-server.log 600 env C_NAME=schema-bench-pg19-mq98 C_PORT=55432 \
  C_EXTRA="-c max_wal_size=4GB -c checkpoint_timeout=15min -c wal_compression=zstd" bash c30-server.sh start \
  && run mq98b-small mq98b-blk.small.log 3600 $PY "$S/cap_mq98_byrel.py" --byrel --blocks --small \
  && run mq98b-svc-small mq98b-svc.small.log 3600 $PY "$S/cap_mq98_byrel.py" --byrel --blocks --service --burst 1500 --small \
  && run mq98b-150 mq98b-blk.log 10800 $PY "$S/cap_mq98_byrel.py" --byrel --blocks \
  && run mq98b-1500 mq98b-blk.b1500.log 10800 $PY "$S/cap_mq98_byrel.py" --byrel --blocks --burst 1500 \
  && run mq98b-svc mq98b-svc.b1500.log 10800 $PY "$S/cap_mq98_byrel.py" --byrel --blocks --service --burst 1500
run mq98b-stop mq98b-server-stop.log 600 env C_NAME=schema-bench-pg19-mq98 bash c30-server.sh stop
df -h ~ | tail -1
echo "$(date +%T) cap-mq98-blocks-run done"
