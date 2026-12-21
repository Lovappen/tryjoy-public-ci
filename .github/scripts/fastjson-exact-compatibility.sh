#!/usr/bin/env bash
set -Eeuo pipefail
exec 3>&1
stage=guard
trap 'printf "RESULT: INVALID stage=%s\n" "$stage" >&3' ERR
exec >/dev/null 2>&1
[[ -z "${RUN_DEBUG}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$RUNNER_ENVIRONMENT" == github-hosted && "$REGISTRY" == ccr.ccs.tencentyun.com ]]
base=$(jq -er '.inputs.base_digest | strings' "$GITHUB_EVENT_PATH")
candidate=$(jq -er '.inputs.candidate_digest | strings' "$GITHUB_EVENT_PATH")
candidate_run=$(jq -er '.inputs.candidate_run | strings' "$GITHUB_EVENT_PATH")
[[ "$base" =~ ^sha256:[0-9a-f]{64}$ && "$candidate" =~ ^sha256:[0-9a-f]{64}$ && "$base" != "$candidate" ]]
[[ "$candidate_run" =~ ^[1-9][0-9]{0,29}$ && "$GITHUB_RUN_ID" =~ ^[1-9][0-9]{0,29}$ ]]
repository_service="$SERVICE"
fixture_service="$SERVICE"
version=1.18.0-SNAPSHOT
candidate_tag="prod-fastjson-candidate-1.2.84-$candidate_run"
case "$SERVICE" in
  app) approved=2ef144e5a2618c55719d0601733b68f3d6fd75d798191203799aca6fb97104a4; module=tryfun-app ;;
  game) approved=4381f26afe086e44d2fcba23093e3e98f409a9fec099f2ef44c0269e8544faec; module=tryfun-game-server ;;
  activity) approved=60b40807192015f71ab4bd4d5334f5b723446fdcd4561793b0867eaaee9bcf9f; module=tryfun-activity-server ;;
  chatbot)
    approved=73f01acc7b74c8ed6c87ce6d1f853fb8c12cf2a01174c5531563b8e38e362f4c
    module=tryfun-chatbot-server
    ;;
  prod-chatbot)
    # Reviewed revision 87 artifact from production build 50737311327.
    approved=7464e6c588fdd557c94bc3b3cceaa9ead6383500fd2f64f2784296a883b1547a$'\n'2df4ae0897b1d2115b5ffcb4cc102733bcde492f88e759a812215a1818089890
    repository_service=chatbot
    fixture_service=chatbot
    module=tryfun-chatbot-server
    ;;
  prod-admin)
    approved=0fab5e879f77c1ba65604d08fcc1731697aee13b5a3807ec7c864ff1be880121
    repository_service=admin
    fixture_service=admin
    module=tryfun-admin-server
    version=1.17.0-SNAPSHOT
    ;;
  admin)
    approved=837a39834d0366b02aeb7901350687f13e89c9bf21588ef7aa9eb12f17d1dcba
    module=tryfun-admin-server
    repository_service=app
    version=1.17.0-SNAPSHOT
    ;;
  *) false ;;
esac
if [[ "$SERVICE" == chatbot || "$SERVICE" == admin ]]; then
  candidate_source_sha=$(jq -er '.inputs.candidate_source_sha | strings' "$GITHUB_EVENT_PATH")
  [[ "$candidate_source_sha" =~ ^[0-9a-f]{40}$ && ! "$candidate_source_sha" =~ ^0{40}$ ]]
  candidate_tag="hotfix-$candidate_source_sha-$candidate_run-1"
fi
printf %s "$base" | sha256sum | awk '{print $1}' | grep -Fxq "$approved"
repo="$REGISTRY/tryjoy/meta-$repository_service"
base_ref="$repo@$base"
candidate_ref="$repo@$candidate"
tag="$repo:$candidate_tag"
jar="/home/webapps/$module/$module-$version.jar"

umask 077
work=$(mktemp -d "$RUNNER_TEMP/fastjson-exact-compatibility.XXXXXX")
export DOCKER_CONFIG="$work/docker"
mkdir "$DOCKER_CONFIG"
container=
cleanup() {
  if [[ -n "$container" ]]; then
    timeout --kill-after=2s 15s docker rm --force "$container" >/dev/null 2>&1 || true
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT

stage=registry-client
export REGCTL_CONFIG="$work/regctl.json"
printf '{}\n' >"$REGCTL_CONFIG"
curl --disable --fail --silent --show-error --location --max-redirs 2 \
  --proto '=https' --proto-redir '=https' --connect-timeout 10 --max-time 60 \
  https://github.com/regclient/regclient/releases/download/v0.12.0/regctl-linux-amd64 --output "$work/regctl"
printf '%s  %s\n' 5d29de7d03b04b50e03d7504bf57430d0d0cb434ffa126989b09960f1b0180e4 "$work/regctl" |
  sha256sum --check --status
chmod 0500 "$work/regctl"

stage=login
printf '%s\n' "$REGISTRY_TOKEN" |
  timeout --kill-after=2s 45s env -u REGISTRY_TOKEN docker login "$REGISTRY" --username "$REGISTRY_USER" --password-stdin
unset REGISTRY_TOKEN
stage=base-pull
timeout --kill-after=5s 4m docker pull --platform linux/amd64 "$base_ref"
stage=candidate-tag
timeout --kill-after=5s 60s "$work/regctl" manifest get "$tag" --format raw-body >"$work/candidate-manifest"
printf '%s  %s\n' "${candidate#sha256:}" "$work/candidate-manifest" | sha256sum --check --status
stage=candidate-pull
timeout --kill-after=5s 4m docker pull --platform linux/amd64 "$candidate_ref"
stage=image-identity
timeout --kill-after=2s 15s docker image inspect "$base_ref" "$candidate_ref" |
  jq -e --arg base "$base_ref" --arg candidate "$candidate_ref" '
    length == 2 and
    (.[0].RepoDigests | index($base) != null) and
    (.[1].RepoDigests | index($candidate) != null) and
    all(.[]; .Os == "linux" and .Architecture == "amd64" and (.Config.Volumes // {} | length) == 0) and
    .[0].Config == .[1].Config and
    .[0].RootFS.Layers == .[1].RootFS.Layers[:-1]
  '

fixture="$work/fixture"
mkdir "$fixture"
cp "$GITHUB_WORKSPACE/.github/scripts/FastjsonCompatibility.java" "$fixture/"
extract_dependency() {
  local label=$1 ref=$2 version=$3
  stage="$label-extract"
  container=$(timeout --kill-after=2s 30s docker create --network none "$ref")
  timeout --kill-after=2s 90s docker cp "$container:$jar" "$work/service.jar"
  timeout --kill-after=2s 15s docker rm "$container"
  container=
  stage="$label-artifact"
  timeout --kill-after=2s 30s python3 - "$work/service.jar" "$fixture/$label.jar" "$version" <<'PY'
import hashlib
import io
import re
import sys
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

source, output, version = sys.argv[1:]
expected = f"BOOT-INF/lib/fastjson-{version}.jar"
with ZipFile(source) as archive:
    matches = [entry for entry in archive.infolist()
               if re.fullmatch(r"BOOT-INF/lib/fastjson(?:[-.][^/]*)?\.jar", entry.filename)]
    if (len(matches) != 1 or matches[0].filename != expected
            or matches[0].compress_type != ZIP_STORED or not 0 < matches[0].file_size < 2 * 1024**2):
        raise ValueError("Unexpected dependency entry")
    artifact = archive.read(matches[0])
if version == "1.2.84" and hashlib.sha256(artifact).hexdigest() != (
    "31ec9e36ea2f5304c466a72638344b21171e64483d783c3b71d8e4ab0e72733d"
):
    raise ValueError("Candidate artifact digest differs")
with ZipFile(io.BytesIO(artifact)) as nested:
    properties = set(nested.read("META-INF/maven/com.alibaba/fastjson/pom.properties").splitlines())
    if not {b"groupId=com.alibaba", b"artifactId=fastjson", ("version=" + version).encode()} <= properties:
        raise ValueError("Artifact version differs")
Path(output).write_bytes(artifact)
PY
  rm -- "$work/service.jar"
}

exercise() {
  local label=$1 ref=$2 mode=$3 input=$4 output=$5
  stage="$label-$mode"
  container=$(timeout --kill-after=2s 30s docker create --network none --memory 256m --memory-swap 256m \
    --pids-limit 64 --cpus 1 --cap-drop ALL --security-opt no-new-privileges --log-driver none \
    --user "$(id -u):$(id -g)" --mount "type=bind,src=$fixture,dst=/assay" \
    --entrypoint /bin/sh "$ref" -ceu '
      /usr/local/openjdk-8/bin/javac -encoding UTF-8 -d /tmp -cp "/assay/$1.jar" /assay/FastjsonCompatibility.java
      /usr/local/openjdk-8/bin/java -Xmx96m -Duser.timezone=UTC -Dfile.encoding=UTF-8 \
        -cp "/tmp:/assay/$1.jar" FastjsonCompatibility "$1" "$2" "$3" "$4" "$5"
    ' fixture "$label" "$mode" "$fixture_service" "$input" "$output")
  timeout --kill-after=5s 50s docker start --attach "$container"
  timeout --kill-after=2s 15s docker inspect --format '{{json .State}}' "$container" |
    jq -e '.ExitCode == 0 and .OOMKilled == false and .Error == ""'
  timeout --kill-after=2s 15s docker rm "$container"
  container=
  [[ -s "$fixture/$output" && -f "$fixture/$output" && ! -L "$fixture/$output" ]]
}

extract_dependency original "$base_ref" 1.2.83
extract_dependency candidate "$candidate_ref" 1.2.84
exercise original "$base_ref" write _ original.json
exercise candidate "$candidate_ref" write _ candidate.json
exercise original "$base_ref" read candidate.json original-read.json
exercise candidate "$candidate_ref" read original.json candidate-read.json
stage=compare
cmp -- "$fixture/original-read.json" "$fixture/candidate-read.json"
echo 'RESULT: PASS paired Fastjson serialization and cross-version reads' >&3
