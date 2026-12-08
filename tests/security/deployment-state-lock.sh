#!/usr/bin/env bash
# The deploy lock of a Compose project (docker/deployment-state.sh) is one lock file, whichever
# runner takes it.
#
# The lock is a flock on <state root>/<daemon id>/<project>.lock, so it excludes only runs that see
# the same file. The Docker daemon records which state root a project uses, in the label of the
# volume chronicle-deploy-state-root-<project>. A hostname and a path do not name one file: two
# runner containers with the same hostname and the same CHRONICLE_DEPLOY_STATE_ROOT on separate
# filesystems, driving one daemon, would each take a lock of their own. So the daemon's marker also
# carries a random identifier that the first run writes, once, into its record folder, and a run
# whose record folder holds another identifier, or none, is refused naming both.
#
# Two filesystems at one path are simulated by a symlink in the state root's path that points at one
# directory and then at another: same hostname, same path string, different directories. A fake
# `docker` keeps each volume's labels in a file. No real Docker is used.
#
# DEPLOYMENT_STATE_LIB names another copy of deployment-state.sh (the red run uses the previous one).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
LIB="${DEPLOYMENT_STATE_LIB:-$ROOT_DIR/docker/deployment-state.sh}"
RUN_PARENT="${DEPLOYMENT_STATE_LOCK_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/deployment-state-lock}"

[[ "$RUN_PARENT" == /* ]] || { printf 'test run parent must be absolute\n' >&2; exit 2; }
case "$RUN_PARENT" in
  /tmp|/tmp/*|/private/tmp|/private/tmp/*|/var/folders|/var/folders/*)
    printf 'test run parent must not use a system temporary directory\n' >&2
    exit 2
    ;;
esac
umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(cd "$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")" && pwd -P)"
trap '/bin/rm -rf -- "$RUN_DIR"' EXIT

failures=0
fail() {
  printf 'deployment state lock test failed: %s\n' "$*" >&2
  failures=$((failures + 1))
}
pass() { printf 'PASS: %s\n' "$*"; }

COMMAND_DIR="$RUN_DIR/commands"
VOLUMES="$RUN_DIR/volumes"
/bin/mkdir -p "$COMMAND_DIR" "$VOLUMES"

# docker info --format '{{.ID}}'; docker volume inspect --format '{{index .Labels "<key>"}}' <name>;
# docker volume create --label k=v ... <name> (keeps an existing volume as it is, as Docker does);
# docker volume rm <name>. Each volume is a file of key=value label lines under FAKE_VOLUMES.
# FAKE_PAUSE_MATCH=<glob> holds the first call whose arguments match it, before it acts, until
# $FAKE_PAUSE_DIR/release exists, having created $FAKE_PAUSE_DIR/paused: one runner stopped at an
# exact point while another runs.
cat >"$COMMAND_DIR/docker" <<'FAKE'
#!/usr/bin/env bash
set -euo pipefail
volumes="${FAKE_VOLUMES:?}"
printf '%s%s\n' "${FAKE_RUNNER:+[$FAKE_RUNNER] }" "$*" >>"$volumes/docker.argv"
if [[ -n "${FAKE_PAUSE_MATCH:-}" && "$*" == $FAKE_PAUSE_MATCH && ! -e "${FAKE_PAUSE_DIR:?}/paused" ]]; then
  : >"$FAKE_PAUSE_DIR/paused"
  for _ in $(seq 600); do
    [[ ! -e "$FAKE_PAUSE_DIR/release" ]] || break
    sleep 0.1
  done
fi
case "${1:-}" in
  info) printf '%s\n' "${FAKE_DAEMON_ID:-daemon-test}" ;;
  volume)
    name="${*: -1}"
    case "${2:-}" in
      inspect)
        [[ -f "$volumes/$name" ]] || { printf 'Error response from daemon: get %s: no such volume\n' "$name" >&2; exit 1; }
        key="$(sed -n 's/.*index \.Labels "\([^"]*\)".*/\1/p' <<<"$*")"
        awk -v k="$key" 'index($0, k "=") == 1 { print substr($0, length(k) + 2); found = 1 } END { if (!found) print "" }' "$volumes/$name"
        ;;
      create)
        if [[ ! -f "$volumes/$name" ]]; then
          labels=""
          previous=""
          for argument in "$@"; do
            [[ "$previous" != --label ]] || labels+="$argument"$'\n'
            previous="$argument"
          done
          printf '%s' "$labels" >"$volumes/$name"
        fi
        printf '%s\n' "$name"
        ;;
      rm)
        [[ -f "$volumes/$name" ]] || { printf 'Error response from daemon: get %s: no such volume\n' "$name" >&2; exit 1; }
        /bin/rm -f -- "$volumes/$name"
        printf '%s\n' "$name"
        ;;
      *) exit 1 ;;
    esac
    ;;
  *) exit 1 ;;
esac
FAKE
chmod 700 "$COMMAND_DIR/docker"

HOST="$(hostname 2>/dev/null || uname -n)"
MOUNT="$RUN_DIR/mnt"              # the path both runners use; a symlink to fs-a or fs-b
ROOT="$MOUNT/deploy-state"        # CHRONICLE_DEPLOY_STATE_ROOT of both runners
/bin/mkdir -p "$RUN_DIR/fs-a" "$RUN_DIR/fs-b" "$RUN_DIR/fs-c"

# Points the shared path at one filesystem: a, b or c.
on_filesystem() { /bin/rm -f -- "$MOUNT"; /bin/ln -s "$RUN_DIR/fs-$1" "$MOUNT"; }

# One runner's deploy.sh preamble: the record folder of <project>, then its lock. Prints the folder;
# stderr goes to ${RUN_STDERR:-$RUN_DIR/stderr}. Returns what deployment_state_dir or
# acquire_deployment_lock returns. FAKE_PAUSE_MATCH, FAKE_PAUSE_DIR and FAKE_RUNNER (a name the fake
# docker writes before each call it logs) pass to the fake docker; RUN_BIND_ONLY=1 stops after the
# record folder, without the lock.
run_state() { # <project>
  (
    export PATH="$COMMAND_DIR:$PATH" FAKE_VOLUMES="$VOLUMES" CHRONICLE_DEPLOY_STATE_ROOT="$ROOT"
    export FAKE_PAUSE_MATCH="${FAKE_PAUSE_MATCH:-}" FAKE_PAUSE_DIR="${FAKE_PAUSE_DIR:-}" FAKE_RUNNER="${FAKE_RUNNER:-}"
    # shellcheck source=docker/deployment-state.sh
    source "$LIB"
    dir="$(deployment_state_dir "$1")" || exit 1
    [[ "${RUN_BIND_ONLY:-}" == 1 ]] || acquire_deployment_lock "$dir" || exit $?
    printf '%s\n' "$dir"
  ) 2>"${RUN_STDERR:-$RUN_DIR/stderr}"
}

marker_of() { # <project>
  sed -n 's/^chronicle\.deploy-state-root=//p' "$VOLUMES/chronicle-deploy-state-root-$1" 2>/dev/null || true
}
id_in() { # <filesystem> <project>
  cat "$RUN_DIR/fs-$1/deploy-state/daemon-test/$2/state-root-id" 2>/dev/null || true
}
mode_of() { stat -f '%Lp' "$1" 2>/dev/null || stat -c '%a' "$1" 2>/dev/null; }

# (1) The first run binds the project to its record folder: it writes a random identifier there, once,
# readable by its owner only, and the daemon's marker carries that identifier with host and path.
on_filesystem a
status=0
dir="$(run_state p1)" || status=$?
id_a="$(id_in a p1)"
if [[ "$status" -ne 0 ]]; then
  fail "first-run: the first run was refused ($(cat "$RUN_DIR/stderr"))"
elif [[ ! "$id_a" =~ ^[0-9a-f]{32}$ ]]; then
  fail "first-run: the record folder $dir holds no identifier (state-root-id: '${id_a}')"
elif [[ "$(mode_of "$RUN_DIR/fs-a/deploy-state/daemon-test/p1/state-root-id")" != 600 ]]; then
  fail "first-run: the identifier file has mode $(mode_of "$RUN_DIR/fs-a/deploy-state/daemon-test/p1/state-root-id"), not 600"
elif [[ "$(marker_of p1)" != *"$id_a"* || "$(marker_of p1)" != *"$HOST:$ROOT"* ]]; then
  fail "first-run: the daemon's marker '$(marker_of p1)' does not carry the identifier $id_a with $HOST:$ROOT"
else
  pass 'the first run writes an identifier (mode 600) into its record folder and the daemon marker carries it'
fi

# (2) A second filesystem at the same path, from the same host, driving the same daemon: its lock
# file is another file, so it is refused before it reads or writes its records, naming both.
on_filesystem b
status=0
run_state p1 >/dev/null || status=$?
if [[ "$status" -eq 0 ]]; then
  fail "second-filesystem: a runner with the same host ($HOST) and state root path ($ROOT) on another filesystem was admitted; its lock $RUN_DIR/fs-b/deploy-state/daemon-test/p1.lock does not exclude $RUN_DIR/fs-a/deploy-state/daemon-test/p1.lock"
elif ! grep -q "$id_a" "$RUN_DIR/stderr"; then
  fail "second-filesystem: the refusal does not name the bound identifier $id_a: $(cat "$RUN_DIR/stderr")"
elif ! grep -q 'no identifier' "$RUN_DIR/stderr"; then
  fail "second-filesystem: the refusal does not say this run's record folder holds no identifier: $(cat "$RUN_DIR/stderr")"
elif [[ -e "$RUN_DIR/fs-b/deploy-state/daemon-test/p1.lock" || -e "$RUN_DIR/fs-b/deploy-state/daemon-test/p1/state-root-id" ]]; then
  fail 'second-filesystem: the refused run wrote a lock or an identifier'
else
  pass 'a second filesystem at the same host and path is refused, naming the bound identifier, before it writes anything'
fi

# (3) The same, when the second filesystem's record folder holds an identifier of its own: both named.
/bin/mkdir -p "$RUN_DIR/fs-b/deploy-state/daemon-test/p1"
id_b="$(printf 'b%.0s' {1..32})"
printf '%s\n' "$id_b" >"$RUN_DIR/fs-b/deploy-state/daemon-test/p1/state-root-id"
status=0
run_state p1 >/dev/null || status=$?
if [[ "$status" -eq 0 ]]; then
  fail 'second-identifier: a runner whose record folder holds another identifier was admitted'
elif ! grep -q "$id_a" "$RUN_DIR/stderr" || ! grep -q "$id_b" "$RUN_DIR/stderr"; then
  fail "second-identifier: the refusal does not name both identifiers ($id_a, $id_b): $(cat "$RUN_DIR/stderr")"
else
  pass 'a record folder holding another identifier is refused, naming both'
fi

# (4) The bound filesystem is still admitted, with the same identifier and record folder.
on_filesystem a
status=0
dir="$(run_state p1)" || status=$?
if [[ "$status" -ne 0 ]]; then
  fail "rerun: the bound runner was refused on its second run ($(cat "$RUN_DIR/stderr"))"
elif [[ "$(id_in a p1)" != "$id_a" || "$dir" != "$ROOT/daemon-test/p1" ]]; then
  fail "rerun: the identifier changed ($(id_in a p1), was $id_a) or the folder is $dir"
else
  pass 'the bound runner keeps its identifier and is admitted again'
fi

# (5) A marker written before identifiers (host:path only) is upgraded in place by the runner whose
# record folder it names and that holds no identifier yet; afterwards the second filesystem is refused.
printf 'chronicle.deploy-state-root=%s\n' "$HOST:$ROOT" >"$VOLUMES/chronicle-deploy-state-root-p2"
/bin/mkdir -p "$RUN_DIR/fs-a/deploy-state/daemon-test/p2"
printf 'TAG=sha-1\n' >"$RUN_DIR/fs-a/deploy-state/daemon-test/p2/verified"
status=0
dir="$(run_state p2)" || status=$?
id_p2="$(id_in a p2)"
if [[ "$status" -ne 0 ]]; then
  fail "legacy-upgrade: the runner whose folder the old marker names was refused ($(cat "$RUN_DIR/stderr"))"
elif [[ ! "$id_p2" =~ ^[0-9a-f]{32}$ || "$(marker_of p2)" != *"$id_p2"* || "$(marker_of p2)" != *"$HOST:$ROOT"* ]]; then
  fail "legacy-upgrade: the marker '$(marker_of p2)' was not upgraded to the folder's identifier '$id_p2'"
elif [[ "$(cat "$dir/verified")" != 'TAG=sha-1' ]]; then
  fail 'legacy-upgrade: the existing records changed'
elif [[ -e "$dir/state-root-id.pending" ]]; then
  fail 'legacy-upgrade: the pending identifier was left behind'
else
  pass 'an old host:path marker is upgraded in place to the identifier of the folder it names, records kept'
fi
on_filesystem b
status=0
run_state p2 >/dev/null || status=$?
[[ "$status" -ne 0 ]] || fail 'legacy-upgrade: after the upgrade a second filesystem at the same path was admitted'
[[ "$status" -eq 0 ]] || pass 'after the upgrade a second filesystem at the same path is refused'

# (6) An old marker is not upgraded by a record folder that already holds an identifier: that folder
# was bound to another marker, so the daemon's record and this folder disagree.
printf 'chronicle.deploy-state-root=%s\n' "$HOST:$ROOT" >"$VOLUMES/chronicle-deploy-state-root-p3"
/bin/mkdir -p "$RUN_DIR/fs-b/deploy-state/daemon-test/p3"
printf '%s\n' "$id_b" >"$RUN_DIR/fs-b/deploy-state/daemon-test/p3/state-root-id"
status=0
run_state p3 >/dev/null || status=$?
if [[ "$status" -eq 0 ]]; then
  fail 'legacy-held: an old marker was taken over by a folder that already holds an identifier'
elif [[ "$(marker_of p3)" != "$HOST:$ROOT" ]]; then
  fail "legacy-held: the refused run changed the marker to '$(marker_of p3)'"
elif ! grep -q "$id_b" "$RUN_DIR/stderr"; then
  fail "legacy-held: the refusal does not name the folder's identifier: $(cat "$RUN_DIR/stderr")"
else
  pass 'an old marker is not upgraded by a folder that already holds an identifier'
fi

# (7) An upgrade interrupted after the marker was replaced and before the folder's identifier was
# published (state-root-id.pending only) completes on the next run of that runner.
on_filesystem c
pending="$(printf 'c%.0s' {1..32})"
/bin/mkdir -p "$RUN_DIR/fs-c/deploy-state/daemon-test/p4"
printf '%s\n' "$pending" >"$RUN_DIR/fs-c/deploy-state/daemon-test/p4/state-root-id.pending"
printf 'chronicle.deploy-state-root=%s@%s\n' "$pending" "$HOST:$ROOT" >"$VOLUMES/chronicle-deploy-state-root-p4"
status=0
run_state p4 >/dev/null || status=$?
if [[ "$status" -ne 0 ]]; then
  fail "interrupted-after-marker: the runner that wrote the marker was refused ($(cat "$RUN_DIR/stderr"))"
elif [[ "$(id_in c p4)" != "$pending" || -e "$RUN_DIR/fs-c/deploy-state/daemon-test/p4/state-root-id.pending" ]]; then
  fail "interrupted-after-marker: the pending identifier was not published (state-root-id: '$(id_in c p4)')"
else
  pass 'an upgrade interrupted after the marker was replaced completes on the next run'
fi
# ... and a run on another filesystem in that state (no pending, no identifier) is refused.
/bin/rm -f -- "$RUN_DIR/fs-c/deploy-state/daemon-test/p4/state-root-id"
on_filesystem a
status=0
run_state p4 >/dev/null || status=$?
if [[ "$status" -eq 0 ]]; then
  fail 'interrupted-after-marker: a folder with no identifier and no pending one took the marker'
else
  pass 'a folder with neither identifier nor pending one is refused by a marker that carries one'
fi

# (8) An upgrade interrupted after the old marker was removed and before the new one was created
# (pending identifier, no marker) completes with that identifier.
on_filesystem c
/bin/mkdir -p "$RUN_DIR/fs-c/deploy-state/daemon-test/p5"
printf '%s\n' "$pending" >"$RUN_DIR/fs-c/deploy-state/daemon-test/p5/state-root-id.pending"
status=0
run_state p5 >/dev/null || status=$?
if [[ "$status" -ne 0 ]]; then
  fail "interrupted-before-marker: refused ($(cat "$RUN_DIR/stderr"))"
elif [[ "$(id_in c p5)" != "$pending" || "$(marker_of p5)" != *"$pending"* ]]; then
  fail "interrupted-before-marker: the marker '$(marker_of p5)' or identifier '$(id_in c p5)' is not the pending $pending"
else
  pass 'an upgrade interrupted with no marker on the daemon completes with the pending identifier'
fi

# (9) A run with another state root path is still refused, and writes nothing under that root.
status=0
(
  export PATH="$COMMAND_DIR:$PATH" FAKE_VOLUMES="$VOLUMES" CHRONICLE_DEPLOY_STATE_ROOT="$RUN_DIR/other-root"
  # shellcheck source=docker/deployment-state.sh
  source "$LIB"
  deployment_state_dir p1 >/dev/null
) 2>"$RUN_DIR/stderr" || status=$?
if [[ "$status" -eq 0 ]]; then
  fail 'other-root: a run with another state root path was admitted'
elif [[ -e "$RUN_DIR/other-root" ]]; then
  fail 'other-root: the refused run wrote under its state root'
elif ! grep -q "$HOST:$ROOT" "$RUN_DIR/stderr"; then
  fail "other-root: the refusal does not name the bound root: $(cat "$RUN_DIR/stderr")"
else
  pass 'a run with another state root path is refused before it writes anything'
fi

# Two runners upgrade one old marker at once, each from its own filesystem at the same host and
# path. Runner B is held by the fake docker at <pause point>; runner A runs to the end meanwhile;
# then B continues. Exactly one may bind: the other is refused, and in the end the daemon's marker
# carries the identifier of exactly one record folder, the one that was admitted.
concurrent_upgrade() { # <project> <pause glob> <case name>
  local project="$1" pause="$RUN_DIR/pause-$1" pid status_a=0 status_b=0 marker id_a id_b i
  printf 'chronicle.deploy-state-root=%s\n' "$HOST:$ROOT" >"$VOLUMES/chronicle-deploy-state-root-$project"
  /bin/mkdir -p "$pause"
  on_filesystem b
  FAKE_PAUSE_MATCH="$2" FAKE_PAUSE_DIR="$pause" RUN_STDERR="$RUN_DIR/stderr-b-$project" \
    run_state "$project" >/dev/null &
  pid=$!
  for ((i = 0; i < 300; i++)); do
    [[ ! -e "$pause/paused" ]] && kill -0 "$pid" 2>/dev/null || break
    sleep 0.1
  done
  PAUSED=0
  [[ ! -e "$pause/paused" ]] || PAUSED=1
  on_filesystem a
  RUN_STDERR="$RUN_DIR/stderr-a-$project" run_state "$project" >/dev/null || status_a=$?
  on_filesystem b
  : >"$pause/release"
  wait "$pid" || status_b=$?
  marker="$(marker_of "$project")"
  id_a="$(id_in a "$project")"
  id_b="$(id_in b "$project")"
  if [[ "$status_a" -eq 0 && "$status_b" -eq 0 ]]; then
    fail "$3: both runners were admitted: A bound $id_a and took $RUN_DIR/fs-a/deploy-state/daemon-test/$project.lock, B bound $id_b and took $RUN_DIR/fs-b/deploy-state/daemon-test/$project.lock; the marker now reads $marker"
  elif [[ "$status_a" -ne 0 && "$status_b" -ne 0 ]]; then
    fail "$3: both runners were refused (A: $(cat "$RUN_DIR/stderr-a-$project"); B: $(cat "$RUN_DIR/stderr-b-$project"))"
  elif [[ "$status_a" -eq 0 && ( -z "$id_a" || "$marker" != "$id_a@$HOST:$ROOT" || -n "$id_b" ) ]] ||
       [[ "$status_b" -eq 0 && ( -z "$id_b" || "$marker" != "$id_b@$HOST:$ROOT" || -n "$id_a" ) ]]; then
    fail "$3: one runner was admitted but the daemon's marker '$marker' does not carry its folder's identifier alone (A '$id_a', B '$id_b')"
  elif ! grep -q 'record folder' "$RUN_DIR/stderr-$([[ "$status_a" -ne 0 ]] && echo a || echo b)-$project"; then
    fail "$3: the refused runner does not say why: $(cat "$RUN_DIR/stderr-$([[ "$status_a" -ne 0 ]] && echo a || echo b)-$project")"
  else
    pass "$3: exactly one of two concurrent upgraders binds (runner $([[ "$status_a" -eq 0 ]] && echo A || echo B)), the other is refused, and the marker names one record folder"
  fi
}

# (10) The race of review 2A-r4: B passes its check that the marker still reads the old label and is
# held just before it removes that marker; A replaces the marker, binds and takes its lock; then B
# goes on to remove A's marker by name, create its own, and take a lock of its own on fs-b.
concurrent_upgrade p6 'volume rm chronicle-deploy-state-root-p6' paused-before-replacing
[[ "$PAUSED" -eq 1 ]] || fail 'paused-before-replacing: runner B never reached the removal of the old marker'

# (11) B is held before it claims the upgrade on the daemon, so A claims it first.
concurrent_upgrade p7 'volume create*chronicle-deploy-state-upgrade-p7' paused-before-claiming

# (12) Two runners from the SAME record folder upgrade one old marker at once. They share the folder's
# pending identifier, and replace the marker one at a time under its state-root-upgrade.lock. B is held
# inside that section, after it rereads the old label and before it removes the marker; A meanwhile
# claims (the same identifier) and must wait for the lock. Once B has replaced the marker, A rereads
# it and leaves it: one removal in all, one marker with one identifier, both runs bound to the folder.
# (The deploy lock itself is not taken here: the two runs would only exclude each other there.)
project=p8 pause="$RUN_DIR/pause-p8" argv="$VOLUMES/docker.argv"
printf 'chronicle.deploy-state-root=%s\n' "$HOST:$ROOT" >"$VOLUMES/chronicle-deploy-state-root-$project"
/bin/mkdir -p "$pause"
on_filesystem a
status_a=0 status_b=0 waited=0
FAKE_RUNNER=B RUN_BIND_ONLY=1 FAKE_PAUSE_MATCH="volume rm chronicle-deploy-state-root-$project" FAKE_PAUSE_DIR="$pause" \
  RUN_STDERR="$RUN_DIR/stderr-b-$project" run_state "$project" >/dev/null &
pid_b=$!
for ((i = 0; i < 300; i++)); do
  [[ ! -e "$pause/paused" ]] && kill -0 "$pid_b" 2>/dev/null || break
  sleep 0.1
done
if [[ ! -e "$pause/paused" ]]; then
  fail 'same-folder: runner B never reached the removal of the old marker inside the upgrade lock'
fi
FAKE_RUNNER=A RUN_BIND_ONLY=1 RUN_STDERR="$RUN_DIR/stderr-a-$project" run_state "$project" >/dev/null &
pid_a=$!
# A's last call before the upgrade lock is its read of the claim; once it has made it, give it time.
for ((i = 0; i < 300; i++)); do
  grep -q "^\[A\] volume inspect .*chronicle-deploy-state-upgrade-$project" "$argv" 2>/dev/null && break
  sleep 0.1
done
sleep 1
if ! grep -q "^\[A\] volume inspect .*chronicle-deploy-state-upgrade-$project" "$argv"; then
  fail "same-folder: runner A never read the upgrade claim ($(cat "$RUN_DIR/stderr-a-$project"))"
elif ! kill -0 "$pid_a" 2>/dev/null; then
  fail "same-folder: runner A did not wait for the upgrade lock while B held it ($(grep '^\[A\]' "$argv" | tr '\n' ';'))"
elif grep -q "^\[A\] volume \(rm\|create --label chronicle.deploy-state-root=\)" "$argv"; then
  fail "same-folder: runner A changed the marker while B held the upgrade lock ($(grep '^\[A\]' "$argv" | tr '\n' ';'))"
else
  waited=1
fi
: >"$pause/release"
wait "$pid_b" || status_b=$?
wait "$pid_a" || status_a=$?
marker="$(marker_of "$project")"
id_a="$(id_in a "$project")"
removals="$(grep -c "volume rm chronicle-deploy-state-root-$project" "$argv" || true)"
after_b="$(awk '/^\[B\] volume create --label chronicle.deploy-state-root=/ { seen = 1 } seen && /^\[A\] volume inspect .*chronicle-deploy-state-root-'"$project"'/ { n++ } END { print n + 0 }' "$argv")"
if [[ "$status_a" -ne 0 || "$status_b" -ne 0 ]]; then
  fail "same-folder: a run from the folder was refused (A $status_a: $(cat "$RUN_DIR/stderr-a-$project"); B $status_b: $(cat "$RUN_DIR/stderr-b-$project"))"
elif [[ "$removals" -ne 1 ]] || grep -q "^\[A\] volume rm" "$argv"; then
  fail "same-folder: the marker was removed $removals times ($(grep "chronicle-deploy-state-root-$project" "$argv" | tr '\n' ';'))"
elif [[ "$after_b" -lt 1 ]]; then
  fail 'same-folder: runner A did not reread the marker after B replaced it'
elif [[ ! "$id_a" =~ ^[0-9a-f]{32}$ || "$marker" != "$id_a@$HOST:$ROOT" ]]; then
  fail "same-folder: the marker '$marker' is not one marker with the folder's identifier '$id_a'"
elif [[ -e "$RUN_DIR/fs-a/deploy-state/daemon-test/$project/state-root-id.pending" ]]; then
  fail 'same-folder: the pending identifier was left behind'
elif [[ "$waited" -eq 1 ]]; then
  pass 'same-folder: of two runs upgrading from one folder, A waits for the upgrade lock B holds, rereads and leaves B'"'"'s marker; one marker, one identifier, both bound to the folder'
fi

# (13) The window between the claimant's removal of the old marker and its create of the new one. A
# (fs-a, with records) is held just before that create; B, from another filesystem at the same host
# and path, finds no marker. The daemon's upgrade claim names A's folder, so B is refused, naming the
# claim and the command that finishes the upgrade from A's runner; A then completes and keeps its
# records and its binding.
project=p9 pause="$RUN_DIR/pause-p9"
printf 'chronicle.deploy-state-root=%s\n' "$HOST:$ROOT" >"$VOLUMES/chronicle-deploy-state-root-$project"
/bin/mkdir -p "$pause" "$RUN_DIR/fs-a/deploy-state/daemon-test/$project"
printf 'TAG=sha-9\n' >"$RUN_DIR/fs-a/deploy-state/daemon-test/$project/verified"
on_filesystem a
status_a=0 status_b=0
FAKE_RUNNER=A FAKE_PAUSE_MATCH="volume create --label chronicle.deploy-state-root=*chronicle-deploy-state-root-$project" \
  FAKE_PAUSE_DIR="$pause" RUN_STDERR="$RUN_DIR/stderr-a-$project" run_state "$project" >/dev/null &
pid_a=$!
for ((i = 0; i < 300; i++)); do
  [[ ! -e "$pause/paused" ]] && kill -0 "$pid_a" 2>/dev/null || break
  sleep 0.1
done
[[ -e "$pause/paused" ]] || fail 'window: runner A never reached the create of the new marker'
on_filesystem b
RUN_STDERR="$RUN_DIR/stderr-b-$project" run_state "$project" >/dev/null || status_b=$?
on_filesystem a
: >"$pause/release"
wait "$pid_a" || status_a=$?
marker="$(marker_of "$project")"
id_a="$(id_in a "$project")"
if [[ "$status_b" -eq 0 ]]; then
  fail "window: a runner from another folder bound while the claimant's marker was down (B bound '$(id_in b "$project")'; A exited $status_a: $(cat "$RUN_DIR/stderr-a-$project"))"
elif ! grep -q "chronicle-deploy-state-upgrade-$project" "$RUN_DIR/stderr-b-$project" ||
     ! grep -q "deployment-state.sh bind $project" "$RUN_DIR/stderr-b-$project"; then
  fail "window: the refusal does not name the claim and the command that finishes the upgrade: $(cat "$RUN_DIR/stderr-b-$project")"
elif [[ "$status_a" -ne 0 ]]; then
  fail "window: the claimant lost its deployment: $(cat "$RUN_DIR/stderr-a-$project")"
elif [[ ! "$id_a" =~ ^[0-9a-f]{32}$ || "$marker" != "$id_a@$HOST:$ROOT" || -n "$(id_in b "$project")" ]]; then
  fail "window: the marker '$marker' does not carry the claimant's identifier '$id_a' alone"
elif [[ "$(cat "$RUN_DIR/fs-a/deploy-state/daemon-test/$project/verified")" != 'TAG=sha-9' ]]; then
  fail 'window: the claimant'"'"'s records changed'
else
  pass 'window: while the claimant'"'"'s marker is down another folder is refused, naming the claim and the command; the claimant completes with its records'
fi

# (14) The claimant was interrupted inside that window: its folder holds the pending identifier the
# claim records, and the daemon has no marker. Another folder is refused; the command the refusal
# names, run from the claimant's runner, finishes the upgrade.
project=p10
pending="$(printf 'd%.0s' {1..32})"
/bin/mkdir -p "$RUN_DIR/fs-a/deploy-state/daemon-test/$project"
printf '%s\n' "$pending" >"$RUN_DIR/fs-a/deploy-state/daemon-test/$project/state-root-id.pending"
printf 'TAG=sha-10\n' >"$RUN_DIR/fs-a/deploy-state/daemon-test/$project/verified"
printf 'chronicle.deploy-state-upgrade=%s@%s\n' "$pending" "$HOST:$ROOT" >"$VOLUMES/chronicle-deploy-state-upgrade-$project"
on_filesystem b
status_b=0
RUN_STDERR="$RUN_DIR/stderr-b-$project" run_state "$project" >/dev/null || status_b=$?
on_filesystem a
status_a=0
(
  export PATH="$COMMAND_DIR:$PATH" FAKE_VOLUMES="$VOLUMES" CHRONICLE_DEPLOY_STATE_ROOT="$ROOT"
  bash "$LIB" bind "$project"
) >"$RUN_DIR/out-a-$project" 2>"$RUN_DIR/stderr-a-$project" || status_a=$?
if [[ "$status_b" -eq 0 ]]; then
  fail "interrupted-in-window: another folder bound while the interrupted claimant's marker was down (B '$(id_in b "$project")')"
elif ! grep -q "CHRONICLE_DEPLOY_STATE_ROOT=$ROOT bash docker/deployment-state.sh bind $project" "$RUN_DIR/stderr-b-$project"; then
  fail "interrupted-in-window: the refusal does not give the exact command: $(cat "$RUN_DIR/stderr-b-$project")"
elif [[ "$status_a" -ne 0 || "$(marker_of "$project")" != "$pending@$HOST:$ROOT" || "$(id_in a "$project")" != "$pending" ]]; then
  fail "interrupted-in-window: the named command did not finish the upgrade (exit $status_a, marker '$(marker_of "$project")', identifier '$(id_in a "$project")': $(cat "$RUN_DIR/stderr-a-$project"))"
elif [[ "$(cat "$RUN_DIR/fs-a/deploy-state/daemon-test/$project/verified")" != 'TAG=sha-10' ]]; then
  fail 'interrupted-in-window: the claimant'"'"'s records changed'
else
  pass 'interrupted-in-window: another folder is refused, and the named command from the claimant'"'"'s runner finishes the upgrade'
fi

if ((failures)); then
  printf 'deployment state lock test: %s failure(s)\n' "$failures" >&2
  exit 1
fi
printf 'PASS: the deploy lock binding names one record folder, not a host and a path\n'
