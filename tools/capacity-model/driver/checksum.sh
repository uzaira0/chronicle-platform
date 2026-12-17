#!/bin/bash
# Storage-move check, run in a helper container with the old volume at /src and the copy at /dst (both read-only):
# sha256 of every file on both sides, then compare the lists.
set -euo pipefail
cd /src && find . -type f -print0 | sort -z | xargs -0 sha256sum > /dev/shm/src.sha
cd /dst && find . -type f -print0 | sort -z | xargs -0 sha256sum > /dev/shm/dst.sha
[ "$(sha256sum < /dev/shm/src.sha)" = "$(sha256sum < /dev/shm/dst.sha)" ] || { echo "checksum lists differ"; exit 1; }
echo "checksums match: $(wc -l < /dev/shm/src.sha) files"
