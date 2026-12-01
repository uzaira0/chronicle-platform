#!/usr/bin/env bash

monotonic_seconds() {
  local uptime
  if [[ -r /proc/uptime ]] && IFS=' ' read -r uptime _ </proc/uptime; then
    printf '%s\n' "${uptime%%.*}"
  else
    # macOS Python 3.9 time.monotonic() uses a per-process origin.
    python3 -I -S -c 'import time; print(int(time.clock_gettime(time.CLOCK_MONOTONIC_RAW)))'
  fi
}
