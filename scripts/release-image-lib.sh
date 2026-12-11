#!/usr/bin/env bash
# Shared by the publisher and the release form of image-gate.

# Keep the parallel checks within the release host's memory budget. Builds remain serial.
RELEASE_IMAGE_WORKERS=2
# shellcheck disable=SC2034 # The publisher and release gate use this build order.
RELEASE_IMAGE_ORDER=(backup postgres frontend caddy grafana fluentbit backend)

release_image_tag() {
  printf 'chronicle-release-%s:%s-%s\n' "$3" "$1" "${2:0:16}"
}

release_image_metadata_dir() {
  printf '%s/chronicle/release-images/%s/%s\n' "${XDG_CACHE_HOME:-$HOME/.cache}" "$2" "$1"
}

# BuildKit records full provenance even on the daemon's docker driver. Use the same frontend
# context name in the build and in the provenance on either entry point.
release_build_component() {
  local tools=$1 source=$2 revision=$3 release=$4 tree=$5 component=$6 plan=${7:-}
  local paths context dockerfile tag metadata args=()
  paths=$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$tools/selfhost" python3 - "$component" <<'PY_IMAGE_PATHS'
import os
import sys
from chronicle_ops.images import SOURCE_IMAGES
image = next(image for image in SOURCE_IMAGES if image.component == sys.argv[1])
context = os.path.normpath('selfhost/' + image.context)
print(context, os.path.relpath('selfhost/' + image.dockerfile, context))
PY_IMAGE_PATHS
  ) || return $?
  read -r context dockerfile <<<"$paths"
  tag=$(release_image_tag "$release" "$revision" "$component")
  metadata=$(release_image_metadata_dir "$release" "$revision")
  args=(--platform linux/amd64 -f "$dockerfile" -t "$tag"
        --label "org.opencontainers.image.revision=$revision"
        --label "io.chronicle.source.inputs-tree=$tree"
        --label "org.opencontainers.image.version=$release"
        --metadata-file "$metadata/$component.metadata.json")
  case "$component" in
    frontend) args+=(--build-arg "GIT_SHA=$revision" --build-arg "SOURCE_REF=$release") ;;
    backend) args+=(--build-arg "VCS_REF=$revision" --build-arg "SOURCE_REF=$release") ;;
    caddy) args+=(--build-arg "SOURCE_REF=$release"
                  --build-context "chronicle-selfhost-frontend:release=docker-image://$(release_image_tag "$release" "$revision" frontend)") ;;
  esac
  if [[ -n "$plan" ]]; then
    # shellcheck disable=SC2016 # The plan intentionally prints the revision variable literally.
    printf '(tracked archive of %q at "$revision") | ' "$context"
    printf '%q ' env BUILDX_METADATA_PROVENANCE=max docker build "${args[@]}" -
    printf '\n'
    return $?
  fi
  (umask 077; mkdir -p "$metadata") || return $?
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$tools/selfhost" python3 -c 'from chronicle_ops.images import SOURCE_IMAGES; import sys
next(image for image in SOURCE_IMAGES if image.component == sys.argv[3]).archive(sys.argv[1], sys.argv[2], sys.stdout.buffer)' \
    "$source" "$revision" "$component" | BUILDX_METADATA_PROVENANCE=max docker build "${args[@]}" -
}

# Identify the exact local image that goes with the saved BuildKit provenance.
release_image_id() {
  [[ -s "$2" ]] || return 1
  docker image inspect "$1" | jq -er --slurpfile metadata "$2" --arg revision "$3" --arg tree "$4" --arg release "$5" '
    .[0] | select(.Os == "linux" and .Architecture == "amd64")
    | select(.Config.Labels["org.opencontainers.image.revision"] == $revision
          and .Config.Labels["io.chronicle.source.inputs-tree"] == $tree
          and .Config.Labels["org.opencontainers.image.version"] == $release)
    | .Id | select(test("^sha256:[a-f0-9]{64}$")
          and . == $metadata[0]["containerimage.config.digest"]
          and ($metadata[0]["buildx.build.provenance"] | type == "object"))'
}

image_check() { # image_check <image or file> <check name> <command...>
  local subject=$1 check=$2
  shift 2
  if [[ -n "${dry_run:-}" ]]; then
    run "$@"
  elif ! "$@"; then
    image_check_failures+=("$subject: $check")
  fi
}

release_check_image() { # <checkout with checks> <image name for reports> <component> <local image ID> <report dir>
  local root=$1 tag=$2 component=$3 image=$4 reports=$5
  image_check "$tag" 'SSH server' bash "$root/scripts/check-image-no-ssh-server.sh" "$image"
  image_check "$tag" 'listeners' bash "$root/scripts/check-image-listeners.sh" "$image"
  image_check "$tag" 'image policy' python3 "$root/scripts/check-image-policy.py" "$component=$image"
  # The downloaded DBs are read-only. The default BoltDB scan cache takes an exclusive lock.
  image_check "$tag" 'trivy scan' env TRIVY_CACHE_BACKEND=memory CHRONICLE_TRIVY_REPORT_DIR="$reports" \
    bash "$root/scripts/scan-selfhost-release-images.sh" --local-report-reference "$tag" "$image"
}

# Run each worker with its own output and failure list. Reap a batch and print it in image order.
release_parallel_images() {
  local work=$1 worker=$2 component base i j status line
  shift 2
  local components=("$@") pids=()
  for ((i = 0; i < ${#components[@]}; i += RELEASE_IMAGE_WORKERS)); do
    for ((j = i; j < i + RELEASE_IMAGE_WORKERS && j < ${#components[@]}; j++)); do
      base="${work:?}/.image-job-$j"
      (
        image_check_failures=()
        status=0
        "$worker" "${components[j]}" || status=$?
        if (( ${#image_check_failures[@]} )); then
          printf '%s\n' "${image_check_failures[@]}" >"$base.failed"
        fi
        exit "$status"
      ) >"$base.log" 2>&1 &
      pids[j]=$!
    done
    for ((j = i; j < i + RELEASE_IMAGE_WORKERS && j < ${#components[@]}; j++)); do
      component=${components[j]}
      base="${work:?}/.image-job-$j"
      status=0
      wait "${pids[j]}" || status=$?
      cat "$base.log" >&2
      if [[ -s "$base.failed" ]]; then
        while IFS= read -r line; do
          image_check_failures+=("$line")
        done <"$base.failed"
      elif ((status)); then
        image_check_failures+=("$component: $worker failed (exit $status)")
      fi
      rm -f -- "${work:?}/.image-job-$j.log" "${work:?}/.image-job-$j.failed"
    done
  done
}
