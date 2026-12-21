#!/usr/bin/env bash
set -Eeuo pipefail
exec 3>&1
stage=guard
trap 'printf "RESULT: FAIL stage=%s\n" "$stage" >&3' ERR
exec >/dev/null 2>&1

[[ "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_ACTIONS:-}" == true ]]
[[ -z "${RUN_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$REGISTRY" == ccr.ccs.tencentyun.com && "$GITHUB_RUN_ID" =~ ^[1-9][0-9]{0,29}$ ]]
source_repo=docker.io/library/nginx
digest=sha256:54404a4fa906bf6875627a8517696cb2d0da2292b805a16969914e577d395469
source="$source_repo@$digest"
target_repo="$REGISTRY/tryjoy/meta-admin"
tag="$target_repo:test-admin-nginx-mirror-$GITHUB_RUN_ID"

umask 077
work=$(mktemp -d "$RUNNER_TEMP/test-admin-nginx-mirror.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
export DOCKER_CONFIG="$work/docker"
export REGCTL_CONFIG="$work/regctl.json"
mkdir "$DOCKER_CONFIG"
printf '{}\n' >"$REGCTL_CONFIG"
regctl="$work/regctl"

stage=registry-client
curl --disable --fail --silent --show-error --location --max-redirs 2 \
  --proto '=https' --proto-redir '=https' --connect-timeout 10 --max-time 60 \
  https://github.com/regclient/regclient/releases/download/v0.12.0/regctl-linux-amd64 --output "$regctl"
printf '%s  %s\n' 5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4 "$regctl" |
  sha256sum --check --status
chmod 0500 "$regctl"

stage=source-manifest
timeout --kill-after=2s 45s env -u REGISTRY_TOKEN "$regctl" manifest get "$source" --format raw-body >"$work/source"
printf '%s  %s\n' "${digest#sha256:}" "$work/source" | sha256sum --check --status
jq -e '
  .schemaVersion == 2 and .mediaType == "application/vnd.oci.image.manifest.v1+json" and
  .config.mediaType == "application/vnd.oci.image.config.v1+json" and
  (.layers | length == 7) and
  all(.layers[]; .mediaType == "application/vnd.oci.image.layer.v1.tar+gzip") and
  all(.config, .layers[]; (.digest | test("^sha256:[a-f0-9]{64}$")) and
      (.size | type == "number" and floor == . and . > 0 and . <= 67108864) and (.urls // [] | length == 0))
' "$work/source"
config=$(jq -er '.config.digest' "$work/source")
stage=source-platform
timeout --kill-after=2s 45s env -u REGISTRY_TOKEN "$regctl" blob get "$source_repo" "$config" >"$work/config"
printf '%s  %s\n' "${config#sha256:}" "$work/config" | sha256sum --check --status
jq -e '.os == "linux" and .architecture == "amd64"' "$work/config"

stage=login
printf '%s\n' "$REGISTRY_TOKEN" |
  timeout --kill-after=2s 45s env -u REGISTRY_TOKEN docker login "$REGISTRY" --username "$REGISTRY_USER" --password-stdin
unset REGISTRY_TOKEN
require_unused_tag() {
  local status=0 response prefix body
  response=$(timeout --kill-after=2s 45s "$regctl" --verbosity error manifest head "$tag" --require-digest 2>&1) ||
    status=$?
  [[ "$status" == 1 ]] || return 1
  prefix="failed to request manifest head $tag: "
  if [[ "$response" == "${prefix}not found [http 404]" ]]; then
    return 0
  fi
  prefix+="request failed: not found [http 404]:"
  [[ "$response" == "$prefix"* ]] || return 1
  body="${response#"$prefix"}"
  [[ -z "${body//[[:space:]]/}" ]] ||
    jq -e '.errors | length == 1 and .[0].code == "MANIFEST_UNKNOWN"' <<<"$body"
}

verify_blob() {
  local path=$1 blob=$2 size=$3
  [[ "$(stat -c %s -- "$path")" == "$size" ]] || return 1
  printf '%s  %s\n' "${blob#sha256:}" "$path" | sha256sum --check --status
}

stage=unique-tag
require_unused_tag
stage=configure-copy
timeout --kill-after=2s 15s "$regctl" registry set "$REGISTRY" --blob-chunk 8388608
jq -er '.config, .layers[] | [.digest, .size] | @tsv' "$work/source" >"$work/blobs"
count=0
while IFS=$'\t' read -r blob size; do
  count=$((count + 1))
  stage="target-blob-head-$count"
  printf 'STATUS: checking target blob %s of 8\n' "$count" >&3
  status=0
  response=$(timeout --kill-after=2s 35s "$regctl" --verbosity error blob head "$target_repo" "$blob" \
    --format '{{index .RawHeaders "Docker-Content-Digest" 0}} {{index .RawHeaders "Content-Length" 0}}' 2>&1) ||
    status=$?
  if [[ "$status" == 0 ]]; then
    [[ "$response" == "$blob $size" ]]
  else
    [[ "$status" == 1 ]]
    # regctl renders a repo-only reference with its default :latest in errors.
    prefix="failed to request blob head, digest $blob, ref $target_repo:latest: "
    if [[ "$response" != "${prefix}not found [http 404]" ]]; then
      prefix+="request failed: not found [http 404]:"
      [[ "$response" == "$prefix"* ]]
      body="${response#"$prefix"}"
      [[ -z "${body//[[:space:]]/}" ]] ||
        jq -e '.errors | length == 1 and .[0].code == "BLOB_UNKNOWN"' <<<"$body"
    fi

    stage="source-blob-download-$count"
    if [[ "$blob" == "$config" ]]; then
      path="$work/config"
    else
      path="$work/source-blob"
      timeout --kill-after=2s 75s "$regctl" blob get "$source_repo" "$blob" >"$path"
    fi
    verify_blob "$path" "$blob" "$size"

    stage="target-blob-upload-$count"
    printf 'STATUS: uploading target blob %s of 8\n' "$count" >&3
    receipt=$(timeout --kill-after=3s 3m "$regctl" blob put "$target_repo" --digest "$blob" <"$path")
    [[ "$receipt" == "$blob" ]]
    rm -f -- "$work/source-blob"
  fi

  stage="target-blob-readback-$count"
  timeout --kill-after=2s 75s "$regctl" blob get "$target_repo" "$blob" >"$work/readback"
  verify_blob "$work/readback" "$blob" "$size"
  rm -f -- "$work/readback"
done <"$work/blobs"
[[ "$count" == 8 ]]

stage=recheck-unique-tag
require_unused_tag
stage=publish-exact-manifest
receipt=$(timeout --kill-after=2s 60s "$regctl" manifest put "$tag" \
  --content-type application/vnd.oci.image.manifest.v1+json \
  --format '{{.Manifest.GetDescriptor.Digest}}' <"$work/source")
[[ "$receipt" == "$digest" ]]
stage=target-manifest
timeout --kill-after=2s 45s "$regctl" manifest get "$tag" --format raw-body >"$work/target"
cmp -- "$work/source" "$work/target"
printf 'RESULT: PASS verified exact TEST Admin Nginx manifest and image blobs\n' >&3
