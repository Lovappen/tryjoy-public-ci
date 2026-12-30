#!/usr/bin/env bash
# Only the small trusted coordinators run on the host. No build code receives credentials.
set +x
set -Eeuo pipefail
umask 077
exec 3>&1
exec >/dev/null 2>&1
stage=guard
container=
base=
transport=
cleanup() {
  local rc=$?
  trap - EXIT
  if [[ -n "$container" ]]; then timeout 30s docker rm "$container" || true; fi
  if [[ -n "$transport" ]]; then timeout 30s docker image rm "$transport" || true; fi
  if [[ -n "$base" ]]; then timeout 30s docker image rm "$base" || true; fi
  if [[ -n "${DOCKER_CONFIG:-}" && -n "${root:-}" && "$DOCKER_CONFIG" == "$root/docker" ]]; then
    rm -f -- "$DOCKER_CONFIG/config.json" "$root/regctl.json"
  fi
  if (( rc != 0 )); then printf '::error::Failed at %s\n' "$stage" >&3; fi
  exit "$rc"
}
trap cleanup EXIT
[[ "$RUNNER_ENVIRONMENT" == github-hosted && "$GITHUB_ACTIONS" == true ]]
[[ -z "${RUN_DEBUG:-}${RUNNER_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$APPROVAL" =~ ^[a-f0-9]{64}$ && "$GITHUB_RUN_ID" =~ ^[1-9][0-9]*$ ]]
scripts="$GITHUB_WORKSPACE/.github/scripts"
root="$RUNNER_TEMP/candidate"
export DOCKER_CONFIG="$root/docker" REGCTL_CONFIG="$root/regctl.json"
REGISTRY=ccr.ccs.tencentyun.com
case "$SERVICE" in
  app)
    name=tryfun-parent
    image=meta-app
    version=1.18.0-SNAPSHOT
    expected=(
      af988eef8358cfdf45a7d0df4ef92960072f20617dcaa187b7e1413435245178
      1c0ee2424d12c135b26bb0347f512ac182af2203a38c097343a5df1a61369817
    ) ;;
  game)
    name=tryfun-game
    image=meta-game
    version=1.18.0-SNAPSHOT
    expected=(0b111ab01611fafa5d89944307e7661321dbe73c13ab63c7a35e27a6e3c68b48) ;;
  admin)
    name=tryfun-meta-admin
    image=meta-admin
    version=1.17.0-SNAPSHOT
    expected=(
      93f976f92352ac9626292df084df4e9e127701cfc3f58013fa73fb57af80c840
      2cd8306c3f5dfcef0b0b3c4e12c1a25ef22f46661f8ae7ce53a9f6bb9055fd82
    ) ;;
  web) name=admin; image=meta-admin ;;
  *) exit 1 ;;
esac
if [[ "$1" == spec ]]; then
  stage=approved-specification
  mkdir "$root" "$DOCKER_CONFIG"
  printf '%s' "$APPROVED_SPEC" >"$root/spec.json"
  unset APPROVED_SPEC
fi
cd "$root"
printf '%s  spec.json\n' "$APPROVAL" | sha256sum --check --status
[[ "$(jq -er '.service' spec.json)" == "$SERVICE" ]]
BASELINE=$(jq -er '.baseline' spec.json)
CANDIDATE=$(jq -er '.candidate' spec.json)
[[ "$BASELINE" =~ ^[a-f0-9]{40}$ && "$CANDIDATE" =~ ^[a-f0-9]{40}$ && "$CANDIDATE" != "$BASELINE" ]]
if [[ "$SERVICE" != web ]]; then
  BASE_DIGEST=$(jq -er '.digest' spec.json)
  [[ "$BASE_DIGEST" =~ ^sha256:[a-f0-9]{64}$ ]]
  actual=$(printf %s "$BASE_DIGEST" | sha256sum | awk '{print $1}')
  printf '%s\n' "${expected[@]}" | grep -Fxq -- "$actual"
fi
repository="$REGISTRY/tryjoy/$image"
client_sha=5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4
login() {
  stage=registry-login
  [[ -n "$REGISTRY_TOKEN" && -n "$REGISTRY_USER" ]]
  printf '%s  regctl\n' "$client_sha" | sha256sum --check --status
  printf '{}\n' >"$REGCTL_CONFIG"
  printf '%s\n' "$REGISTRY_TOKEN" | timeout 60s env -u REGISTRY_TOKEN docker login "$REGISTRY" --username "$REGISTRY_USER" --password-stdin
  unset REGISTRY_TOKEN REGISTRY_USER
}
if [[ "$1" == spec ]]; then
  jq -er '.tests | select(type=="array" and length>0 and length<=100) | .[] | strings' spec.json >approved-tests.txt
  [[ "$(wc -l <approved-tests.txt)" == "$(jq '.tests | length' spec.json)" ]]
  stage=registry-client
  curl --disable -fsSL --retry 3 --max-time 90 --proto '=https' --proto-redir '=https' \
    https://github.com/regclient/regclient/releases/download/v0.12.0/regctl-linux-amd64 -o regctl
  printf '%s  regctl\n' "$client_sha" | sha256sum --check --status
  chmod 0500 regctl
  printf 'PASS: approved specification and pinned client\n' >&3
elif [[ "$1" == source ]]; then
  stage=fetch-source
  [[ -n "$SOURCE_TOKEN" ]]
  auth="Authorization: Basic $(printf 'x-access-token:%s' "$SOURCE_TOKEN" | base64 -w0)"
  unset SOURCE_TOKEN
  git init -q source
  GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/.extraHeader GIT_CONFIG_VALUE_0="$auth" \
    GIT_TERMINAL_PROMPT=0 git -C source -c credential.helper= -c http.followRedirects=false \
    -c protocol.file.allow=never -c protocol.ext.allow=never fetch --quiet --no-tags --depth=64 \
    "https://github.com/Lovappen/$name.git" "$CANDIDATE"
  unset auth
  git -C source -c core.hooksPath=/dev/null checkout --quiet --detach FETCH_HEAD
  [[ "$(git -C source rev-parse HEAD)" == "$CANDIDATE" ]]
  git -C source merge-base --is-ancestor "$BASELINE" HEAD
  git -C source diff --check "$BASELINE" HEAD
  if [[ "$SERVICE" == web ]]; then
    git -C source diff --name-only --no-renames "$BASELINE" HEAD | grep -Ev '^(src/|tests/)' >rejected || [[ $? == 1 ]]
    [[ ! -s rejected ]]
    rm -rf -- source/.git
  fi
  printf 'PASS: pinned source and ancestry\n' >&3
elif [[ "$1" == baseline ]]; then
  [[ "$SERVICE" != web ]]
  login
  stage=baseline-manifest
  base="$repository@$BASE_DIGEST"
  timeout 90s ./regctl manifest get "$base" --format raw-body >base-manifest.json
  printf '%s  base-manifest.json\n' "${BASE_DIGEST#sha256:}" | sha256sum --check --status
  config=$(jq -er '.config.digest | select(test("^sha256:[0-9a-f]{64}$"))' base-manifest.json)
  stage=baseline-image
  timeout --kill-after=5s 8m docker pull --platform linux/amd64 "$base"
  rm -f -- "$DOCKER_CONFIG/config.json"
  stage=baseline-save
  timeout 5m docker image save --output base-image.tar "$base"
  python3 "$scripts/fastjson-test-overlay.py" --extract-config "${config#sha256:}"
  printf '%s  base-config.json\n' "${config#sha256:}" | sha256sum --check --status
  stage=baseline-jar
  container=$(timeout 60s docker create --platform linux/amd64 "$base")
  module="tryfun-$SERVICE-server"
  if [[ "$SERVICE" == app ]]; then module=tryfun-app; fi
  timeout 3m docker cp -a "$container:/home/webapps/$module/$module-$version.jar" - >service.tar
  printf 'PASS: immutable base package\n' >&3
elif [[ "$1" == java ]]; then
  stage=server-verification
  mkdir -p "$root/home"
  env -i PATH="$PATH" HOME="$root/home" JAVA_HOME="$JAVA_HOME" LANG=C.UTF-8 \
    python3 "$scripts/verified-service-jar.py" "$SERVICE" "$BASELINE" "$CANDIDATE"
  stage=private-delta
  timeout --kill-after=5s 10m python3 "$scripts/prepare-transfer.py" --verified-overlay \
    "$BASE_DIGEST" "$GITHUB_RUN_ID" "$CANDIDATE" >receipt
  grep -Eq '^TARGET_DIGEST=sha256:[a-f0-9]{64}$' receipt
  printf 'PASS: verified service delta\n' >&3
elif [[ "$1" == relay ]]; then
  stage=prepare-private-handoff
  if [[ "$SERVICE" == web ]]; then
    python3 "$scripts/verified-web-archive.py" pack dist handoff.zip "$GITHUB_RUN_ID" "$CANDIDATE" "$BASELINE" >receipt
  fi
  target=$(sed -n 's/^TARGET_DIGEST=//p' receipt)
  [[ "$target" =~ ^sha256:[a-f0-9]{64}$ ]]
  media=application/vnd.docker.distribution.manifest.v2+json
  python3 "$scripts/wrap-transfer.py" "$media"
  handoff="sha256:$(sha256sum <handoff.zip | cut -d' ' -f1)"
  tag="$repository:verified-$SERVICE-relay-$GITHUB_RUN_ID"
  login
  stage=private-upload
  ./regctl registry set "$REGISTRY" --blob-chunk 8388608
  for part in relay-config.json relay-layer.tar.gz; do
    digest="sha256:$(sha256sum <"$part" | cut -d' ' -f1)"
    uploaded=$(timeout --kill-after=5s 10m ./regctl blob put "$repository" --digest "$digest" <"$part")
    [[ "$uploaded" == "$digest" ]]
    readback=$(timeout 90s ./regctl blob head "$repository" "$digest" --format \
      '{{index .RawHeaders "Docker-Content-Digest" 0}} {{index .RawHeaders "Content-Length" 0}}')
    [[ "$readback" == "$digest $(stat -c %s -- "$part")" ]]
  done
  stage=verify-private-manifest
  digest="sha256:$(sha256sum <relay-manifest.json | cut -d' ' -f1)"
  transport="$repository@$digest"
  publish_manifest() {
    local actual
    actual=$(timeout 90s ./regctl manifest put "$1" --content-type "$media" \
      --format '{{.Manifest.GetDescriptor.Digest}}' <relay-manifest.json)
    [[ "$actual" == "$digest" ]]
    timeout 90s ./regctl manifest get "$1" --format raw-body >readback.json
    cmp -- relay-manifest.json readback.json
  }
  publish_manifest "$transport"
  stage=verify-handoff
  if [[ "$SERVICE" != web ]]; then
    export PATH="$root:$PATH"
    base="$repository@$BASE_DIGEST"
    if ! timeout --kill-after=5s 10m python3 "$scripts/receive-transfer.py" --verified-service "$BASE_DIGEST" \
        --verify-only "$repository" "$GITHUB_RUN_ID" "$CANDIDATE" "$handoff" "$target" "$digest" >verify; then
      if grep -Eqx 'TRANSFER_FAILED stage=[A-Z_]{1,40} reason=[A-Z_]{1,40}' verify; then head -1 verify >&3; fi
      exit 1
    fi
    [[ "$(cat verify)" == "TRANSFER_OK mode=verify-only run_id=$GITHUB_RUN_ID source_sha=$CANDIDATE target_digest=$target" ]]
  else
    timeout 5m docker pull --quiet --platform linux/amd64 "$transport"
    container=$(timeout 1m docker create --platform linux/amd64 "$transport" /bin/false)
    timeout 3m docker cp "$container:/handoff.zip" readback.zip
    cmp -- handoff.zip readback.zip
    python3 "$scripts/verified-web-archive.py" receive received readback.zip "$GITHUB_RUN_ID" "$CANDIDATE" "$BASELINE" "$target"
    diff --brief --recursive --no-dereference -- dist received
  fi
  stage=publish-verified-manifest
  status=0
  answer=$(timeout 60s ./regctl --verbosity error manifest head "$tag" --require-digest 2>&1) || status=$?
  [[ "$status" == 1 && "$answer" == *"not found [http 404]"* ]]
  publish_manifest "$tag"
  printf 'PASS: verified handoff=%s target=%s transport=%s\n' "$handoff" "$target" "$digest" >&3
else
  exit 1
fi
