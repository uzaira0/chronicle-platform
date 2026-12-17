#!/usr/bin/env bash
# rotate-secret accepts exactly one kind (or recover with a direction); help lists the real forms.
set -uo pipefail

ROOT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
cd "$ROOT_DIR/selfhost" || exit 1
fail() { echo "FAIL: $*" >&2; exit 1; }

bash rotate-secret.sh --validate jwt >/dev/null 2>&1 || fail "single kind rejected"
bash rotate-secret.sh --validate --yes dashboard >/dev/null 2>&1 || fail "--yes kind rejected"
bash rotate-secret.sh --validate recover --forward >/dev/null 2>&1 || fail "recover --forward rejected"
! bash rotate-secret.sh --validate jwt rotate >/dev/null 2>&1 || fail "trailing action argument accepted"
! bash rotate-secret.sh --validate recover >/dev/null 2>&1 || fail "recover without direction accepted"
help="$(bash chronicle help rotate-secret 2>&1)" || fail "launcher help failed"
[[ "$help" == "$(bash rotate-secret.sh --help)" ]] || fail "launcher and direct help differ"
[[ "$help" == "$(bash chronicle rotate-secret --help)" ]] || fail "launcher help forms differ"
[[ "$help" == *"rotate-secret recover --forward|--rollback"* ]] || fail "help omits the recover form: $help"
[[ "$help" != *"smtp"* ]] || fail "help lists a removed kind"

for invalid in --synthetic-sensitive-argument synthetic-sensitive-argument; do
  status=0
  output="$(bash chronicle rotate-secret "$invalid" 2>&1)" || status=$?
  [[ "$status" -eq 2 ]] || fail "launcher returned $status for invalid rotation arguments"
  [[ "$output" != *synthetic-sensitive-argument* ]] || fail "launcher help echoed an invalid argument"
  [[ "$(grep -Fc 'ACTION NEEDED' <<<"$output")" -eq 1 ]] || fail "launcher did not show a single usage screen"
  [[ "$output" == *'chronicle help rotate-secret'* ]] || fail "usage screen did not name the help command"
done
echo "PASS: rotate-secret CLI forms"
