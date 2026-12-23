#!/usr/bin/env bash
# Run on a hosted, ephemeral runner. Do not publish build logs or use shared caches.
set +x
set -Eeuo pipefail
umask 077
exec 3>&1
stage=guard
trap 'printf "::error::Failed at %s\n" "$stage" >&3' ERR
exec >/dev/null 2>&1
[[ "$RUNNER_ENVIRONMENT" == github-hosted && "$REGISTRY" == ccr.ccs.tencentyun.com ]]
[[ -z "${RUN_DEBUG:-}${RUNNER_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$CANDIDATE" =~ ^[a-f0-9]{40}$ && "$GITHUB_RUN_ID" =~ ^[1-9][0-9]*$ ]]
scripts="$GITHUB_WORKSPACE/.github/scripts"
root="$RUNNER_TEMP/candidate"
export DOCKER_CONFIG="$root/docker" REGCTL_CONFIG="$root/regctl.json"
case "$SERVICE" in
  game)
    name=tryfun-game
    image=meta-game
    BASELINE=2b387716cf89d56034908f0ce669bd4a2f64aea4
    version=1.18.0-SNAPSHOT
    expected=0b111ab01611fafa5d89944307e7661321dbe73c13ab63c7a35e27a6e3c68b48 ;;
  admin)
    name=tryfun-meta-admin
    image=meta-admin
    BASELINE=543a1201eeff50f68f0203035657cf35bfdb2ecb
    version=1.17.0-SNAPSHOT
    expected=93f976f92352ac9626292df084df4e9e127701cfc3f58013fa73fb57af80c840 ;;
  web)
    name=admin
    image=meta-admin
    BASELINE=129603765ed2187ef0084eaad54dc6761018155c ;;
  *) false ;;
esac
if [[ "$SERVICE" != web ]]; then
  BASE_DIGEST=$(jq -er '.inputs.base_digest | strings' "$GITHUB_EVENT_PATH")
  [[ "$BASE_DIGEST" =~ ^sha256:[a-f0-9]{64}$ ]]
  printf %s "$BASE_DIGEST" | sha256sum | awk '{print $1}' | grep -Fxq "$expected"
fi
repository="$REGISTRY/tryjoy/$image"
if [[ "$1" == prepare ]]; then
  mkdir "$root" "$DOCKER_CONFIG"
  printf '{}\n' >"$REGCTL_CONFIG"
fi
cd "$root"
login() {
  stage=registry-login
  [[ -n "$REGISTRY_TOKEN" && -n "$REGISTRY_USER" ]]
  printf '%s\n' "$REGISTRY_TOKEN" | timeout 60s env -u REGISTRY_TOKEN docker login "$REGISTRY" --username "$REGISTRY_USER" --password-stdin
  unset REGISTRY_TOKEN
}
if [[ "$1" == prepare ]]; then
  stage=fetch-source
  [[ -n "$SOURCE_TOKEN" ]]
  auth="Authorization: Basic $(printf 'x-access-token:%s' "$SOURCE_TOKEN" | base64 -w0)"
  unset SOURCE_TOKEN
  git init -q source
  git -C source -c credential.helper= -c http.extraHeader="$auth" \
    -c protocol.file.allow=never -c protocol.ext.allow=never \
    fetch --quiet --no-tags --depth=64 "https://github.com/Lovappen/$name.git" "$CANDIDATE"
  unset auth
  git -C source -c core.hooksPath=/dev/null checkout --quiet --detach FETCH_HEAD
  [[ "$(git -C source rev-parse HEAD)" == "$CANDIDATE" && "$CANDIDATE" != "$BASELINE" ]]
  git -C source merge-base --is-ancestor "$BASELINE" HEAD
  git -C source diff --check "$BASELINE" HEAD
  printf 'PASS: pinned source and ancestry\n' >&3
  if [[ "$SERVICE" == web ]]; then
    git -C source diff --name-only --no-renames "$BASELINE" HEAD | grep -Ev '^(src/|tests/)' >rejected || [[ $? == 1 ]]
    [[ ! -s rejected ]]
    rm -rf -- source/.git
  fi
  stage=registry-client
  curl --disable -fsSL --retry 3 --max-time 90 --proto '=https' --proto-redir '=https' \
    https://github.com/regclient/regclient/releases/download/v0.12.0/regctl-linux-amd64 -o regctl
  printf '%s  regctl\n' 5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4 | sha256sum --check --status
  chmod 0500 regctl
  if [[ "$SERVICE" == web ]]; then exit 0; fi
  login
  stage=baseline-manifest
  base="$repository@$BASE_DIGEST"
  timeout 90s ./regctl manifest get "$base" --format raw-body >base-manifest.json
  printf '%s  base-manifest.json\n' "${BASE_DIGEST#sha256:}" | sha256sum --check --status
  config=$(jq -er '.config.digest | select(test("^sha256:[0-9a-f]{64}$"))' base-manifest.json)
  stage=baseline-image
  timeout --kill-after=5s 8m docker pull --platform linux/amd64 "$base"
  timeout 60s docker logout "$REGISTRY"
  rm -f -- "$DOCKER_CONFIG/config.json"
  stage=baseline-save
  timeout 5m docker image save --output base-image.tar "$base"
  python3 "$scripts/fastjson-test-overlay.py" --extract-config "${config#sha256:}"
  printf '%s  base-config.json\n' "${config#sha256:}" | sha256sum --check --status
  stage=baseline-jar
  container=$(timeout 60s docker create --platform linux/amd64 "$base")
  trap 'timeout 30s docker rm "$container" >/dev/null 2>&1 || true' EXIT
  module="tryfun-$SERVICE-server"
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
    python3 - <<'PY'
import pathlib, zipfile, os
root = pathlib.Path('source/dist')
assert root.is_dir() and not root.is_symlink() and (root / 'index.html').is_file()
with zipfile.ZipFile('handoff.zip', 'x', compression=zipfile.ZIP_DEFLATED) as archive:
    for item in sorted(root.rglob('*')):
        assert not item.is_symlink() and item.suffix != '.map'
        if item.is_file():
            archive.write(item, item.relative_to(root).as_posix())
assert 0 < os.stat('handoff.zip').st_size < 128 * 1024**2
PY
  fi
  media=application/vnd.docker.distribution.manifest.v2+json
  python3 "$scripts/wrap-transfer.py" "$media"
  handoff="sha256:$(sha256sum <handoff.zip | cut -d' ' -f1)"
  tag="$repository:verified-$SERVICE-relay-$GITHUB_RUN_ID"
  stage=check-client
  printf '%s  regctl\n' 5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4 | sha256sum --check --status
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
  stage=publish-private-manifest
  digest="sha256:$(sha256sum <relay-manifest.json | cut -d' ' -f1)"
  status=0
  answer=$(timeout 60s ./regctl --verbosity error manifest head "$tag" --require-digest 2>&1) || status=$?
  [[ "$status" == 1 && "$answer" == *"not found [http 404]"* ]]
  uploaded=$(timeout 90s ./regctl manifest put "$tag" --content-type "$media" --format '{{.Manifest.GetDescriptor.Digest}}' <relay-manifest.json)
  [[ "$uploaded" == "$digest" ]]
  timeout 90s ./regctl manifest get "$tag" --format raw-body >readback.json
  cmp -- relay-manifest.json readback.json
  stage=verify-handoff
  if [[ "$SERVICE" != web ]]; then
    target=$(sed -n 's/^TARGET_DIGEST=//p' receipt)
    [[ "$target" =~ ^sha256:[a-f0-9]{64}$ ]]
    export PATH="$root:$PATH"
    timeout --kill-after=5s 10m python3 "$scripts/receive-transfer.py" --verified-service "$BASE_DIGEST" \
      --verify-only "$repository" "$GITHUB_RUN_ID" "$CANDIDATE" "$handoff" "$target" "$digest" >verify
    [[ "$(cat verify)" == "TRANSFER_OK mode=verify-only run_id=$GITHUB_RUN_ID source_sha=$CANDIDATE target_digest=$target" ]]
  else
    target="sha256:$(sha256sum <source/dist/index.html | cut -d' ' -f1)"
    blob=$(jq -r '.layers[0].digest' readback.json)
    timeout 180s ./regctl blob get "$repository" "$blob" >downloaded.tgz
    cmp -- relay-layer.tar.gz downloaded.tgz
  fi
  printf 'PASS: verified handoff=%s target=%s transport=%s\n' "$handoff" "$target" "$digest" >&3
else
  false
fi
