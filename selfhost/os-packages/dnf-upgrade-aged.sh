#!/bin/sh
# Upgrade RPM packages of the base image only to exact builds that have passed the dependency wait
# (docs/SUPPLY-CHAIN.md).
#
#   dnf-upgrade-aged.sh RELEASE --upgrade NAME=VERSION-RELEASE...
#
# RELEASE is the Enterprise Linux major the pins are for (el9); the base image must be on it. Every
# NAME must already be installed. scripts/check-dependency-age.py ages each changed pin by the UBI
# repository metadata (primary.xml) and scripts/os-package-pins.py proposes newer builds once aged.
#
# Exact pins already installed pass. Missing pins and ineffective upgrades fail. A query failure is
# indeterminate (exit 2). Every changed package must have been explicitly pinned.
#
# The package manager is microdnf: percona-distribution-postgresql 18.7.1-1 has no dnf, and 18.6.1-4 had
# both. A base without microdnf exits 1 before anything else, so a missing tool is never reported as
# metadata that did not load.
set -eu

usage() { echo 'usage: dnf-upgrade-aged.sh RELEASE --upgrade NAME=VERSION-RELEASE...' >&2; exit 2; }
[ "${2:-}" = --upgrade ] || usage
release=$1
shift 2
command -v microdnf >/dev/null 2>&1 || { echo 'dnf-upgrade-aged: microdnf is not in the base image' >&2; exit 1; }
actual="el$(rpm -E '%{rhel}')"
[ "$actual" = "$release" ] || { echo "dnf-upgrade-aged: the base image is $actual, the pins are for $release" >&2; exit 1; }

installed() { rpm -qa --qf '%{NAME}=%{VERSION}-%{RELEASE}\n' | sort -u; }
work=$(mktemp -d)
installed > "$work/before"
attempt=1
until microdnf makecache >/dev/null; do
  if [ "$attempt" -ge 3 ]; then
    echo "dnf-upgrade-aged: the repository metadata did not load after $attempt attempts; nothing was upgraded" >&2
    exit 2
  fi
  sleep "$((attempt * ${DNF_METADATA_BACKOFF:-5}))"
  attempt=$((attempt + 1))
done
upgrade='' pins=''
for pin in "$@"; do
  case "$pin" in *=*-*) ;; *) usage ;; esac
  name=${pin%%=*}
  pins="$pins $pin"
  current=''
  while IFS='=' read -r package version; do
    if [ "$package" = "$name" ]; then current=$version; break; fi
  done < "$work/before"
  [ -n "$current" ] || { echo "dnf-upgrade-aged: $name is not installed in the base image" >&2; exit 1; }
  grep -qxF "$pin" "$work/before" && continue
  # Compare RPM version-release pairs using the base's own comparator. Pass data outside the macro.
  comparison=$(INSTALLED="$current" TARGET="${pin#*=}" rpm --eval \
    '%{lua:print(rpm.vercmp(os.getenv("INSTALLED"),os.getenv("TARGET")))}') || comparison=''
  case "$comparison" in
    -1) ;;
    1) echo "dnf-upgrade-aged: refusing downgrade from $current to $pin" >&2; exit 1 ;;
    *) echo "dnf-upgrade-aged: cannot compare $pin with $current" >&2; exit 2 ;;
  esac
  build="$name-${pin#*=}"
  microdnf repoquery --available "$build" > "$work/query" ||
    { echo "dnf-upgrade-aged: the repository query for $pin failed" >&2; exit 2; }
  # repoquery prints NAME-[EPOCH:]VERSION-RELEASE.ARCH. Pins omit the epoch and architecture.
  sed -En 's/-([0-9]+:)?([^-:]+-[^-:]+)\.[[:alnum:]_]+$/-\2/p' "$work/query" > "$work/builds"
  if grep -qxF "$build" "$work/builds"; then
    upgrade="$upgrade $build"
  else
    echo "dnf-upgrade-aged: $pin is no longer in the repositories; refresh the upgrade after its replacement ages" >&2
    exit 1
  fi
done
if [ -n "$upgrade" ]; then
  # shellcheck disable=SC2086 # one word per build
  microdnf -y upgrade $upgrade
fi
microdnf clean all

installed > "$work/after"
for pin in $pins; do
  grep -qxF "$pin" "$work/after" ||
    { echo "dnf-upgrade-aged: required $pin was not installed" >&2; exit 1; }
done

unexpected=''
while IFS= read -r line; do
  grep -qxF "$line" "$work/before" && continue
  case " $pins " in *" $line "*) continue ;; esac
  unexpected="$unexpected $line"
done < "$work/after"
rm -r "$work"
if [ -n "$unexpected" ]; then
  echo "dnf-upgrade-aged: installed versions that are neither the base image's nor pinned:$unexpected" >&2
  exit 1
fi
