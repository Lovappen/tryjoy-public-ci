#!/usr/bin/env bash
set -Eeuo pipefail
exec 3>&1
stage=guard
trap 'printf "RESULT: INVALID stage=%s\n" "$stage" >&3' ERR
exec >/dev/null 2>&1
[[ "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_ACTIONS:-}" == true ]]
[[ -z "${RUN_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$REGISTRY" == ccr.ccs.tencentyun.com && "$GITHUB_RUN_ID" =~ ^[1-9][0-9]{0,29}$ ]]
[[ "$GITHUB_REPOSITORY" == Lovappen/tryjoy-public-ci && "$GITHUB_REF" == refs/heads/main ]]
[[ "$GITHUB_ACTOR" == LincolnTryJoy && "$GITHUB_TRIGGERING_ACTOR" == LincolnTryJoy && "$GITHUB_RUN_ATTEMPT" == 1 ]]
publish=$(jq -r '.inputs.publish // "false"' "$GITHUB_EVENT_PATH")
[[ "$publish" == false || "$publish" == true ]]
repo="$REGISTRY/tryjoy/meta-chatbot"
base_digest=$(jq -er '.inputs.base_digest | strings' "$GITHUB_EVENT_PATH")
[[ "$base_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
scope=$(jq -r '.inputs.scope // "test"' "$GITHUB_EVENT_PATH")
case "$scope" in
  test)
    approved=71fe8a33a9651e9ef43e7539adec97bc0d919ba012449e73eec5cdf8fbbc5c6a
    tag="$repo:test-launcher-exec-$GITHUB_RUN_ID"
    ;;
  prod-candidate)
    approved=9a65f7b8599eb617ec89ec4796b1362d3cd7e4ef3052968804a1a2ed80d290bc
    tag="$repo:prod-launcher-exec-$GITHUB_RUN_ID"
    source_tag="$repo:prod-fastjson-candidate-1.2.84-50729233514"
    ;;
  prod-rev87-candidate)
    approved=187cabdab9c5d85c9dd5ce7190ebdcbacd90ca9badb4d37ac8fc04ce012b0a31
    tag="$repo:prod-launcher-exec-$GITHUB_RUN_ID"
    source_tag="$repo:prod-fastjson-candidate-1.2.84-50744803658"
    ;;
  *) exit 1 ;;
esac
printf '%s' "$base_digest" | sha256sum | awk '{print $1}' | grep -Fxq "$approved"
base="$repo@$base_digest"
jar=/home/webapps/tryfun-chatbot-server/tryfun-chatbot-server-1.18.0-SNAPSHOT.jar
launcher=/home/springboot/init.sh

umask 077
work=$(mktemp -d "$RUNNER_TEMP/chatbot-test-launcher.XXXXXX")
export DOCKER_CONFIG="$work/docker"
export REGCTL_CONFIG="$work/regctl.json"
mkdir "$DOCKER_CONFIG" "$work/context"
printf '{}\n' >"$REGCTL_CONFIG"
base_container=
candidate_container=
cleanup() {
  for id in "$base_container" "$candidate_container"; do
    if [[ -n "$id" ]]; then
      timeout --kill-after=2s 15s docker rm --volumes "$id" || true
    fi
  done
  rm -rf -- "$work"
}
trap cleanup EXIT

stage=login
printf '%s\n' "$REGISTRY_TOKEN" |
  timeout --kill-after=2s 45s env -u REGISTRY_TOKEN docker login "$REGISTRY" --username "$REGISTRY_USER" --password-stdin
unset REGISTRY_TOKEN
if [[ "$publish" == true || "$scope" != test ]]; then
  stage=manifest-client
  curl --disable --fail --silent --show-error --location --max-redirs 2 \
    --proto '=https' --proto-redir '=https' --connect-timeout 10 --max-time 60 \
    https://github.com/regclient/regclient/releases/download/v0.12.0/regctl-linux-amd64 --output "$work/regctl"
  printf '%s  %s\n' 5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4 "$work/regctl" |
    sha256sum --check --status
  chmod 0500 "$work/regctl"
fi
if [[ "$scope" != test ]]; then
  stage=approved-prod-candidate-provenance
  timeout --kill-after=2s 60s "$work/regctl" manifest get "$source_tag" --format raw-body >"$work/source-manifest.json"
  printf '%s  %s\n' "${base_digest#sha256:}" "$work/source-manifest.json" | sha256sum --check --status
fi
stage=base-pull
timeout --kill-after=5s 4m docker pull --platform linux/amd64 "$base"
timeout --kill-after=2s 15s docker image inspect "$base" |
  jq -e --arg base "$base" '.[0] | (.RepoDigests | index($base) != null) and
    .Os == "linux" and .Architecture == "amd64" and (.Config.Volumes // {} | length) == 0 and
    .Config.Entrypoint == ["/bin/bash", "-c"] and .Config.Cmd == ["/home/springboot/init.sh start"]'
base_container=$(timeout --kill-after=2s 45s docker create --pull never --network none "$base")
stage=launcher-correction
timeout --kill-after=2s 15s docker cp "$base_container:$launcher" - >"$work/base-init.tar"
python3 "$GITHUB_WORKSPACE/.github/scripts/chatbot-launcher-exec.py" \
  build-context "$work/base-init.tar" "$work/context" "$base"
bash -n "$work/context/init.sh"

stage=build
timeout --kill-after=5s 5m docker buildx build --network none --provenance=false --sbom=false --pull=false   --platform linux/amd64 --load --tag "$tag" "$work/context"
stage=image-diff
timeout --kill-after=2s 15s docker image inspect "$base" "$tag" |
  jq -e 'length == 2 and .[0].Os == .[1].Os and .[0].Architecture == .[1].Architecture and
    (.[0].Config | .Cmd = ["exec /home/springboot/init.sh start"]) == .[1].Config and
    .[0].RootFS.Type == .[1].RootFS.Type and .[0].RootFS.Layers == .[1].RootFS.Layers[:-1]'
candidate_container=$(timeout --kill-after=2s 45s docker create --pull never --network none "$tag")
stage=application-byte-verification
file_digest() {
  timeout --kill-after=2s 90s docker cp "$1:$2" - | tar -xO | sha256sum | awk '{print $1}'
}
if [[ "$scope" != test ]]; then
  timeout --kill-after=2s 90s docker cp "$base_container:$jar" "$work/base.jar"
  [[ -f "$work/base.jar" && ! -L "$work/base.jar" ]]
  base_jar_hash=$(sha256sum <"$work/base.jar" | awk '{print $1}')
  python3 - "$work/base.jar" <<'PYVERIFY'
import hashlib
import sys
import zipfile

expected = "BOOT-INF/lib/fastjson-1.2.84.jar"
with zipfile.ZipFile(sys.argv[1]) as app:
    matches = [entry for entry in app.infolist()
               if entry.filename.startswith("BOOT-INF/lib/fastjson-")]
    if len(matches) != 1 or matches[0].filename != expected or not 0 < matches[0].file_size < 2**20:
        raise SystemExit(1)
    if hashlib.sha256(app.read(matches[0])).hexdigest() != (
        "31ec9e36ea2f5304c466a72638344b21171e64483d783c3b71d8e4ab0e72733d"
    ):
        raise SystemExit(1)
PYVERIFY
else
  base_jar_hash=$(file_digest "$base_container" "$jar")
fi
candidate_jar_hash=$(file_digest "$candidate_container" "$jar")
candidate_launcher_hash=$(file_digest "$candidate_container" "$launcher")
[[ "$base_jar_hash" =~ ^[0-9a-f]{64}$ && "$base_jar_hash" == "$candidate_jar_hash" ]]
[[ "$candidate_launcher_hash" == "$(sha256sum <"$work/context/init.sh" | awk '{print $1}')" ]]
printf 'RESULT: PASS verified %s application bytes, one launcher layer and CMD-only config change\n' "$scope" >&3

if [[ "$publish" == true ]]; then
  stage=read-base-manifest
  timeout --kill-after=2s 60s "$work/regctl" manifest get "$base" --format raw-body >"$work/base-manifest.json"
  [[ "sha256:$(sha256sum <"$work/base-manifest.json" | awk '{print $1}')" == "$base_digest" ]]
  jq -e '.schemaVersion == 2 and (.layers | type == "array" and length > 0)' "$work/base-manifest.json"

  stage=unique-private-candidate-tag
  status=0
  lookup=$(timeout --kill-after=2s 60s "$work/regctl" --verbosity error manifest head "$tag" --require-digest 2>&1) || status=$?
  prefix="failed to request manifest head $tag: "
  [[ "$status" == 1 ]]
  if [[ "$lookup" != "${prefix}not found [http 404]" ]]; then
    prefix+="request failed: not found [http 404]:"
    [[ "$lookup" == "$prefix"* ]]
    body="${lookup#"$prefix"}"
    [[ -z "${body//[[:space:]]/}" ]] ||
      jq -e '.errors | length == 1 and .[0].code == "MANIFEST_UNKNOWN"' <<<"$body" >/dev/null
  fi
  stage=publish-private-candidate-tag
  timeout --kill-after=5s 12m docker push "$tag"
  stage=readback-private-candidate-tag
  local_config=$(timeout --kill-after=2s 15s docker image inspect "$tag" --format '{{.Id}}')
  timeout --kill-after=2s 60s "$work/regctl" manifest get "$tag" --format raw-body >"$work/manifest.json"
  jq -e --arg config "$local_config" '.schemaVersion == 2 and .config.digest == $config' "$work/manifest.json"
  jq -e -s '
    def blobs: map({digest, size});
    length == 2 and (.[0].layers | blobs) == (.[1].layers[:-1] | blobs) and
    (.[1].layers | length) == (.[0].layers | length) + 1
  ' "$work/base-manifest.json" "$work/manifest.json"
  manifest_digest="sha256:$(sha256sum <"$work/manifest.json" | awk '{print $1}')"
  timeout --kill-after=2s 60s "$work/regctl" manifest get "$repo@$manifest_digest" --format raw-body >"$work/immutable.json"
  cmp -- "$work/manifest.json" "$work/immutable.json"
  printf 'RESULT: PASS private %s candidate published and digest read back\n' "$scope" >&3
fi
