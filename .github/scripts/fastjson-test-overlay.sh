#!/usr/bin/env bash
set -Eeuo pipefail
exec 3>&1
scope=${FASTJSON_SCOPE:-test}
scope_label=TEST
stage=guard
trap 'printf "::error::%s overlay failed during %s\n" "$scope_label" "$stage" >&3' ERR
exec >/dev/null 2>&1
[[ -z "${RUN_DEBUG}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$RUNNER_ENVIRONMENT" == github-hosted && "$REGISTRY" == ccr.ccs.tencentyun.com ]]
BASE_DIGEST=$(jq -er '.inputs.base_digest | strings' "$GITHUB_EVENT_PATH")
[[ "$BASE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
repository_service="$SERVICE"
version=1.18.0-SNAPSHOT
case "$SERVICE" in
  app) approved=4741ab1a2e25e6d35bd652557842115c0e302af89738140451e56e836ed34b9b; module=tryfun-app ;;
  game) approved=a2b4074b41478384439072758800f54e15cd5dfa472d0c7972e923ec6c407fa0; module=tryfun-game-server ;;
  activity) approved=3f2a6a99928fde1f48cdbb3b7e03aaf023a3ea94ab66c957ee6b7c5aa4b2f83c; module=tryfun-activity-server ;;
  chatbot)
    approved=73f01acc7b74c8ed6c87ce6d1f853fb8c12cf2a01174c5531563b8e38e362f4c
    module=tryfun-chatbot-server
    ;;
  prod-chatbot)
    [[ "$scope" == prod-candidate ]]
    repository_service=chatbot
    module=tryfun-chatbot-server
    ;;
  prod-admin)
    [[ "$scope" == prod-candidate ]]
    repository_service=admin
    module=tryfun-admin-server
    version=1.17.0-SNAPSHOT
    ;;
  admin)
    approved=837a39834d0366b02aeb7901350687f13e89c9bf21588ef7aa9eb12f17d1dcba
    module=tryfun-admin-server
    repository_service=app
    version=1.17.0-SNAPSHOT
    ;;
  *) exit 1 ;;
esac
if [[ "$SERVICE" == chatbot || "$SERVICE" == admin ]]; then
  [[ "$scope" == test && "$PUBLISH" == false ]]
  if [[ "$PRIVATE_RELAY" == off ]]; then
    PRIVATE_RELAY=measure
  fi
fi
relay_tag_prefix=test-fastjson-relay
relay_receiver=--app-base
case "$scope" in
  test) ;;
  prod-candidate)
    [[ "$PUBLISH" == false && ( "$PRIVATE_RELAY" == measure || "$PRIVATE_RELAY" == publish ) ]]
    scope_label='Production candidate'
    relay_tag_prefix=prod-fastjson-capsule
    relay_receiver=--prod-candidate
    case "$SERVICE" in
      app) approved=2ef144e5a2618c55719d0601733b68f3d6fd75d798191203799aca6fb97104a4 ;;
      game) approved=4381f26afe086e44d2fcba23093e3e98f409a9fec099f2ef44c0269e8544faec ;;
      activity) approved=60b40807192015f71ab4bd4d5334f5b723446fdcd4561793b0867eaaee9bcf9f ;;
      prod-chatbot)
        # Reviewed revision 87 artifact from production build 50737311327.
        approved=7464e6c588fdd557c94bc3b3cceaa9ead6383500fd2f64f2784296a883b1547a$'\n'2df4ae0897b1d2115b5ffcb4cc102733bcde492f88e759a812215a1818089890
        ;;
      prod-admin) approved=0fab5e879f77c1ba65604d08fcc1731697aee13b5a3807ec7c864ff1be880121 ;;
      *) false ;;
    esac
    ;;
  *) exit 1 ;;
esac
printf %s "$BASE_DIGEST" | sha256sum | awk '{print $1}' | grep -Fxq "$approved"
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ ]]
[[ "$PRIVATE_RELAY" == off || "$PRIVATE_RELAY" == measure || "$PRIVATE_RELAY" == publish ]]
[[ "$PUBLISH" != true || "$PRIVATE_RELAY" == off ]]
repository="$REGISTRY/tryjoy/meta-$repository_service"
baseline="$repository@$BASE_DIGEST"
tag="$repository:test-fastjson-1.2.84-$GITHUB_RUN_ID"
scripts="$GITHUB_WORKSPACE/.github/scripts"
umask 077
work=$(mktemp -d "$RUNNER_TEMP/fastjson-test-overlay.XXXXXX")
container=
cleanup() {
  if [[ -n "$container" ]]; then
    timeout 30s docker rm "$container" >/dev/null 2>&1 || true
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT
cd "$work"
export DOCKER_CONFIG="$work/docker"
export REGCTL_CONFIG="$work/regctl.json"
mkdir "$DOCKER_CONFIG"
printf '{}\n' >"$REGCTL_CONFIG"

stage=tool
curl --disable -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 15 --max-time 90 \
  https://github.com/regclient/regclient/releases/download/v0.12.0/regctl-linux-amd64 -o regctl
printf '%s  regctl\n' 5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4 | sha256sum --check --status
chmod 0500 regctl

stage=login
printf '%s\n' "$REGISTRY_TOKEN" | timeout 60s env -u REGISTRY_TOKEN docker login "$REGISTRY" --username "$REGISTRY_USER" --password-stdin
unset REGISTRY_TOKEN
# Keep client errors private and emit only a fixed category.
read_base() {
  local status=0 reason
  "$@" 2>client-error || status=$?
  if [[ "$status" == 0 ]]; then
    return 0
  fi
  if [[ "$status" == 124 || "$status" == 137 ]]; then
    reason=TIMEOUT
  elif grep -Eiq 'unauthorized|denied|authentication|\[http (401|403)\]|credentials|forbidden' client-error; then
    reason=AUTH
  elif grep -Eiq 'manifest unknown|blob unknown|\[http 404\]|(^|[^a-z])not found([^a-z]|$)' client-error; then
    reason=NOT_FOUND
  elif grep -Eiq 'unexpected digest|digest mismatch|digest did not match|checksum' client-error; then
    reason=DIGEST
  elif grep -Eiq 'TLS|timeout|deadline|connection|no such host|network|EOF|\[http (429|5[0-9]{2})\]' client-error; then
    reason=TRANSPORT
  else
    reason=CLIENT_ERROR
  fi
  printf 'STATUS: %s failed (%s)\n' "$stage" "$reason" >&3
  return "$status"
}

stage=base-manifest-read
read_base timeout --kill-after=5s 60s ./regctl manifest get "$baseline" --format raw-body >base-manifest.json
stage=base-manifest-digest
printf '%s  base-manifest.json\n' "${BASE_DIGEST#sha256:}" | sha256sum --check --status
stage=base-config-descriptor
config_digest=$(jq -er '.config.digest | select(test("^sha256:[0-9a-f]{64}$"))' base-manifest.json)
stage=base-docker-pull
read_base timeout --kill-after=5s 5m docker pull --platform linux/amd64 "$baseline"
stage=base-docker-save
read_base timeout --kill-after=5s 5m docker image save --output base-image.tar "$baseline"
stage=base-config-extract
timeout --kill-after=5s 2m python3 "$scripts/fastjson-test-overlay.py" --extract-config "${config_digest#sha256:}"
stage=base-config-digest
printf '%s  base-config.json\n' "${config_digest#sha256:}" | sha256sum --check --status
if [[ "$PRIVATE_RELAY" == off ]]; then
  rm -- base-image.tar
fi
stage=base-docker-create
container=$(read_base timeout --kill-after=5s 60s docker create --platform linux/amd64 "$baseline")
# The container stays stopped. Copying as tar retains the existing file attributes.
stage=base-files
jar="$module-$version.jar"
timeout 2m docker cp -a "$container:/home/webapps/$module/$jar" - >service.tar

stage=official-fastjson-fetch
maven_path=maven2/com/alibaba/fastjson/1.2.84/fastjson-1.2.84.jar
downloaded=false
for host in repo.maven.apache.org repo1.maven.org; do
  if curl --disable --fail --silent --show-error --location --max-redirs 2 \
    --proto '=https' --proto-redir '=https' --connect-timeout 8 --max-time 20 \
    --retry 2 --retry-connrefused --retry-max-time 35 --max-filesize 2097152 \
    "https://$host/$maven_path" --output fastjson.jar.part; then
    downloaded=true
    break
  else
    case "$?" in
      22) category=HTTP ;;
      35|51|53|54|58|59|60|66|77|80|82|83|90|91) category=TLS ;;
      *) category=FETCH ;;
    esac
    printf 'STATUS: Maven Central download failed (%s)\n' "$category" >&3
    rm -f -- fastjson.jar.part
  fi
done
[[ "$downloaded" == true ]]
stage=official-fastjson-checksum
printf '%s  fastjson.jar.part\n' 31ec9e36ea2f5304c466a72638344b21171e64483d783c3b71d8e4ab0e72733d | sha256sum --check --status
mv -- fastjson.jar.part fastjson.jar
stage=overlay-verification
timeout 6m python3 "$scripts/fastjson-test-overlay.py" "$module" "$jar" 3>&3
printf 'PASS: verified %s overlay from Fastjson 1.2.83 to 1.2.84\n' "$scope_label" >&3

require_unused_tag() {
  local response status=0 prefix body
  response=$(timeout 60s ./regctl --verbosity error manifest head "$tag" --require-digest 2>&1) || status=$?
  [[ "$status" == 1 ]] || return 1
  prefix="failed to request manifest head $tag: "
  if [[ "$response" == "${prefix}not found [http 404]" ]]; then
    return 0
  fi
  prefix+="request failed: not found [http 404]:"
  [[ "$response" == "$prefix"* ]] || return 1
  body="${response#"$prefix"}"
  [[ -z "${body//[[:space:]]/}" ]] ||
    jq -e '.errors | length == 1 and .[0].code == "MANIFEST_UNKNOWN"' <<<"$body" >/dev/null
}

media_type=application/vnd.docker.distribution.manifest.v2+json
manifest=manifest.json
parts=(config.json layer.tar.gz)
if [[ "$PRIVATE_RELAY" != off ]]; then
  stage=measure-private-capsule
  timeout --kill-after=5s 10m python3 "$scripts/prepare-transfer.py" --verified-overlay \
    "$BASE_DIGEST" "$GITHUB_RUN_ID" "$GITHUB_SHA" >receipt
  mapfile -t lines <receipt
  [[ "${#lines[@]}" == 2 && "${lines[0]}" =~ ^TRANSFER_READY\ capsule_bytes=[0-9]+\ layer_bytes=[0-9]+\ patch_bytes=[0-9]+$ &&
     "${lines[1]}" =~ ^TARGET_DIGEST=(sha256:[0-9a-f]{64})$ ]]
  target_digest="${BASH_REMATCH[1]}"
  checksum=$(sha256sum <handoff.zip)
  capsule_digest="sha256:${checksum%% *}"
  printf 'PASS: bounded private relay capsule verified\n' >&3
  if [[ "$PRIVATE_RELAY" == measure ]]; then
    exit 0
  fi
  stage=private-capsule-transport
  python3 "$scripts/wrap-transfer.py" "$media_type"
  tag="$repository:$relay_tag_prefix-$GITHUB_RUN_ID"
  manifest=relay-manifest.json
  parts=(relay-config.json relay-layer.tar.gz)
fi

if [[ "$PUBLISH" == true || "$PRIVATE_RELAY" == publish ]]; then
  stage=publish-client-config
  timeout 15s ./regctl registry set "$REGISTRY" --blob-chunk 8388608
  stage=unique-tag
  require_unused_tag
  for part in "${parts[@]}"; do
    stage="upload-$part"
    checksum=$(sha256sum <"$part")
    digest="sha256:${checksum%% *}"
    printf 'STATUS: %s started\n' "$stage" >&3
    uploaded=$(timeout --kill-after=5s 12m ./regctl blob put "$repository" --digest "$digest" <"$part")
    [[ "$uploaded" == "$digest" ]]
    readback=$(timeout 60s ./regctl blob head "$repository" "$digest" --format \
      '{{index .RawHeaders "Docker-Content-Digest" 0}} {{index .RawHeaders "Content-Length" 0}}')
    [[ "$readback" == "$digest $(stat -c %s -- "$part")" ]]
    printf 'PASS: %s verified\n' "$stage" >&3
  done
  stage=publish
  checksum=$(sha256sum <"$manifest")
  digest="sha256:${checksum%% *}"
  require_unused_tag
  uploaded=$(timeout 60s ./regctl manifest put "$tag" --content-type "$media_type" \
    --format '{{.Manifest.GetDescriptor.Digest}}' <"$manifest")
  [[ "$uploaded" == "$digest" ]]
  stage=readback
  timeout 60s ./regctl manifest get "$tag" --format raw-body >readback.json
  cmp -- "$manifest" readback.json
  if [[ "$PRIVATE_RELAY" == publish ]]; then
    stage=verify-private-relay
    export PATH="$work:$PATH"
    timeout --kill-after=5s 10m python3 "$scripts/receive-transfer.py" "$relay_receiver" "$BASE_DIGEST" \
      --verify-only "$repository" "$GITHUB_RUN_ID" "$GITHUB_SHA" "$capsule_digest" "$target_digest" "$digest" >verify
    [[ "$(cat verify)" == "TRANSFER_OK mode=verify-only run_id=$GITHUB_RUN_ID source_sha=$GITHUB_SHA target_digest=$target_digest" ]]
    printf 'PASS: private %s relay capsule published and verified\n' "$scope_label" >&3
  else
    echo 'PASS: private TEST tag published and verified' >&3
  fi
fi
