#!/usr/bin/env bash
# Reuse the frozen 40-device adapter, changing only the profile and its expected digest.
set -euo pipefail
adapter="$(dirname "$0")/usage_backup_40x30.sh"
[[ $(shasum -a 256 "$adapter" | cut -d' ' -f1) == f7939d4aec647eca6f4ce960ffe72a405636502bf0216d010b8476e96229aee5 ]]
# shellcheck source=tools/capacity-model/driver/usage_backup_40x30.sh
source <(sed 's/usage-40x30/usage-80x30/g; s/3f25f6f689ac329714ed694a419a45799b2b27df989c6a3e26b092edbdafd298/d08536e98e3642ff12749a84c8849c5dc675e22712f3ba46d575fe5c08a816fa/' "$adapter")
