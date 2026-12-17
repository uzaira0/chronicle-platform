#!/bin/bash
# Runs inside the capmodel-pg19 container (docker exec -d). Every 0.5 s appends to /dumps/samples.tsv:
# epoch, cgroup cpu usage_usec, memory.stat anon, shmem, file, bytes of pg_wal, bytes of base.
while true; do
  t=$(date +%s.%N)
  cpu=$(awk '/^usage_usec/{print $2}' /sys/fs/cgroup/cpu.stat)
  mem=$(awk '/^anon /{a=$2} /^shmem /{s=$2} /^file /{f=$2} END{printf "%s\t%s\t%s", a, s, f}' /sys/fs/cgroup/memory.stat)
  wal=$(du -sb /data/db/pg_wal 2>/dev/null | cut -f1)
  base=$(du -sb /data/db/base 2>/dev/null | cut -f1)
  printf '%s\t%s\t%s\t%s\t%s\n' "$t" "$cpu" "$mem" "${wal:-0}" "${base:-0}" >> /dumps/samples.tsv
  sleep 0.5
done
