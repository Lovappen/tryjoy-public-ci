#!/usr/bin/env bash
# Private stdout, stderr, and container logs are never relayed to public CI.
set +x
set -Eeuo pipefail
umask 077
exec 3>&1
exec >/dev/null 2>&1
stage=guard
report_failure() {
  local rc=$?
  if [[ "$stage" == immutable-package ]]; then
    rm -f -- "$DOCKER_CONFIG/config.json"
  fi
  if (( rc != 0 )); then printf '::error::Isolated probe failed at %s\n' "$stage" >&3; fi
}
trap report_failure EXIT

[[ "$RUNNER_ENVIRONMENT" == github-hosted && "$GITHUB_ACTIONS" == true ]]
[[ "$GITHUB_RUN_ID" =~ ^[1-9][0-9]*$ ]]
root="$RUNNER_TEMP/isolated-mysql-probe"
name="isolated-mysql-$GITHUB_RUN_ID"
export DOCKER_CONFIG="$root/docker"
registry=ccr.ccs.tencentyun.com
if [[ "$1" == cleanup ]]; then
  stage=cleanup
  timeout 30s docker rm -fv "$name-probe" "$name-db" "$name-admin" || true
  rm -rf -- "$root"
  exit
fi
[[ -z "${RUN_DEBUG:-}${RUNNER_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$APPROVAL" =~ ^[a-f0-9]{64}$ ]]

if [[ "$1" == spec ]]; then
  stage=specification
  mkdir "$root"
  mkdir "$DOCKER_CONFIG"
  printf '%s' "$APPROVED_SPEC" >"$root/spec.json"
  unset APPROVED_SPEC
fi
cd "$root"
stage=specification
printf '%s  spec.json\n' "$APPROVAL" | sha256sum --check --status
jq -e 'type == "object" and (keys == ["digest", "fixture", "image", "jar", "mysqlDigest", "probeDigest", "repository", "source"])' spec.json
fixture=$(jq -er '.fixture | select(test("^[0-9a-f]{40}$"))' spec.json)
source_sha=$(jq -er '.source | select(test("^[0-9a-f]{40}$"))' spec.json)
[[ "$fixture" != "$source_sha" ]]
digest=$(jq -er '.digest | select(test("^sha256:[0-9a-f]{64}$"))' spec.json)
mysql_digest=$(jq -er '.mysqlDigest | select(test("^sha256:[0-9a-f]{64}$"))' spec.json)
probe_digest=$(jq -er '.probeDigest | select(test("^sha256:[0-9a-f]{64}$"))' spec.json)
[[ "$fixture" =~ ^[0-9a-f]{40}$ && "$source_sha" =~ ^[0-9a-f]{40}$ ]]
for image_digest in "$digest" "$mysql_digest" "$probe_digest"; do
  [[ "$image_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
done
repository=$(jq -er '.repository | strings' spec.json)
image=$(jq -er '.image | strings' spec.json)
jar=$(jq -er '.jar | strings' spec.json)
# Pin credential destinations and the path to extract without embedding private identifiers.
printf '%s' "$repository" | sha256sum | cut -d ' ' -f 1 | grep -Fxq 020b87aa8a5dbb47a20de86e34b86ba387774f28ce774b4e7c9600b67c52dc18
printf '%s' "$image" | sha256sum | cut -d ' ' -f 1 | grep -Fxq 633c3694661ee4185a9cd810cf21adacda4e5297332735f270c33d5ee2d62618
printf '%s' "$jar" | sha256sum | cut -d ' ' -f 1 | grep -Fxq aa47fd3b373832f136d40ce708719bb098e66966f8b67c9b3146e0b011797d95
admin_image="$registry/$image@$digest"
mysql_image="docker.io/library/mysql@$mysql_digest"
probe_image="docker.io/library/ubuntu@$probe_digest"

fetch_revision() {
  local sha=$1 directory=$2
  git init -q "$directory"
  GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/.extraHeader GIT_CONFIG_VALUE_0="$auth" \
    GIT_TERMINAL_PROMPT=0 timeout 3m git -C "$directory" -c credential.helper= -c http.followRedirects=false \
    -c protocol.file.allow=never -c protocol.ext.allow=never fetch -q --no-tags --depth=1 \
    "https://github.com/$repository.git" "$sha"
  [[ "$(git -C "$directory" rev-parse 'FETCH_HEAD^{commit}')" == "$sha" ]]
  git -C "$directory" -c core.hooksPath=/dev/null checkout --quiet --detach "$sha"
  rm -rf -- "$directory/.git"
}

case "$1" in
  spec) ;;
  source)
    stage=private-source
    [[ -n "$SOURCE_TOKEN" ]]
    auth="Authorization: Basic $(printf 'x-access-token:%s' "$SOURCE_TOKEN" | base64 -w0)"
    unset SOURCE_TOKEN
    fetch_revision "$source_sha" source
    fetch_revision "$fixture" fixture
    unset auth
    [[ -d fixture/mysql-probe && ! -L fixture/mysql-probe ]]
    [[ -f fixture/mysql-probe/probe.sh && ! -L fixture/mysql-probe/probe.sh ]]
    ;;
  package)
    stage=immutable-package
    [[ -n "$REGISTRY_USER" && -n "$REGISTRY_TOKEN" ]]
    printf '%s\n' "$REGISTRY_TOKEN" | timeout 60s env -u REGISTRY_TOKEN docker login "$registry" \
      --username "$REGISTRY_USER" --password-stdin
    unset REGISTRY_USER REGISTRY_TOKEN
    timeout --kill-after=5s 8m docker pull --platform linux/amd64 "$admin_image"
    rm -f -- "$DOCKER_CONFIG/config.json"
    timeout 1m docker create --name "$name-admin" --network none --platform linux/amd64 "$admin_image"
    mkdir input
    timeout 3m docker cp "$name-admin:$jar" input/service.jar
    docker rm -v "$name-admin"
    docker image rm "$admin_image"
    stage=boot-jar
    [[ -f input/service.jar && ! -L input/service.jar && -O input/service.jar ]]
    chmod 0400 input/service.jar
    python3 - <<'PY'
from zipfile import ZipFile

with ZipFile("input/service.jar") as jar:
    names = jar.namelist()
    assert len(names) == len(set(names))
    manifest = jar.read("META-INF/MANIFEST.MF")
    assert b"Spring-Boot-Version:" in manifest and b"Start-Class:" in manifest
    assert any(name.startswith("BOOT-INF/classes/") and name.endswith(".class") for name in names)
    assert any(name.startswith("BOOT-INF/lib/") and name.endswith(".jar") for name in names)
    assert jar.testzip() is None
PY
    ;;
  probe)
    stage=public-images
    [[ ! -e "$DOCKER_CONFIG/config.json" ]]
    timeout 4m docker pull --platform linux/amd64 "$mysql_image"
    timeout 4m docker pull --platform linux/amd64 "$probe_image"
    stage=isolated-mysql
    timeout 1m docker run --detach --pull=never --platform linux/amd64 --name "$name-db" \
      --network none --log-driver none --security-opt no-new-privileges --memory 2g --pids-limit 256 \
      --env MYSQL_DATABASE=fixture --env MYSQL_USER=fixture --env MYSQL_PASSWORD=fixture \
      --env MYSQL_RANDOM_ROOT_PASSWORD=yes "$mysql_image"
    timeout 120s bash -c '
      until docker exec "$1" mysql --protocol=TCP --host=127.0.0.1 --user=fixture \
        --password=fixture --database=fixture --batch --skip-column-names \
        --execute="SELECT VERSION()" | grep -q "^8\.0\."; do sleep 2; done
    ' bash "$name-db"
    stage=private-probe
    jdk=$(realpath "${JAVA_HOME:?}")
    [[ -x "$jdk/bin/java" && -x "$jdk/bin/javac" ]]
    [[ -r input/service.jar && -r fixture/mysql-probe/probe.sh ]]
    mkdir work
    # Emit a shell line marker only on failure, without enabling xtrace.
    cat >probe-error-env <<'BASH_ENV'
trap 'if [[ "${BASH_SOURCE[0]:-}" == /probe/probe.sh ]]; then printf "\nPROBE_STAGE=%s\n" "$LINENO" >&2; fi' ERR
BASH_ENV
    if (
      ulimit -f 16384
      timeout --kill-after=10s 12m docker run --rm --pull=never --platform linux/amd64 --name "$name-probe" \
      --network "container:$name-db" --ipc private --read-only --log-driver none \
      --user "$(id -u):$(id -g)" --cap-drop ALL --security-opt no-new-privileges \
      --memory 3g --pids-limit 256 --tmpfs /tmp:rw,nosuid,nodev,mode=1777,size=256m \
      --mount "type=bind,src=$root/fixture/mysql-probe,dst=/probe,readonly" \
      --mount "type=bind,src=$root/input,dst=/input,readonly" \
      --mount "type=bind,src=$root/source,dst=/source,readonly" \
      --mount "type=bind,src=$root/work,dst=/work" \
      --mount "type=bind,src=$jdk,dst=/jdk,readonly" \
      --env JAVA_HOME=/jdk --env PATH=/jdk/bin:/usr/local/bin:/usr/bin:/bin --env HOME=/work \
      --mount "type=bind,src=$root/probe-error-env,dst=/probe-error-env,readonly" \
      --env BASH_ENV=/probe-error-env \
      --workdir /work --entrypoint /bin/bash "$probe_image" /probe/probe.sh
    ) >private-probe.log 2>&1; then
      rm -f private-probe.log
    else
      python3 - <<'PY' >&3
import re
from pathlib import Path

output = Path("private-probe.log").read_bytes()
stage = re.search(rb"(?m)^PROBE_STAGE=([1-9][0-9]{0,3})$", output)
java_files = {
    path.name.encode() for path in Path("fixture/mysql-probe").rglob("*.java")
    if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*\.java", path.name)
}
java_frames = re.compile(
    rb"(?m)^(?:[ \t]+at [A-Za-z0-9_.$<>]+\(([A-Za-z_$][A-Za-z0-9_$]*\.java):([1-9][0-9]{0,3})\)[ \t]*$"
    rb"|/probe/(?:[A-Za-z0-9_./-]*/)?([A-Za-z_$][A-Za-z0-9_$]*\.java):([1-9][0-9]{0,3}):)"
)
line = next(
    (stack_line or compile_line
     for stack_name, stack_line, compile_name, compile_line in java_frames.findall(output)
     if (stack_name or compile_name) in java_files),
    b"0",
)
print(f"PROBE_STAGE={stage[1].decode() if stage else '0'} JAVA_LINE={line.decode()}")
PY
      rm -f private-probe.log
      trap - EXIT
      exit 1
    fi
    printf 'PASS: isolated MySQL probe\n' >&3
    ;;
  *) exit 1 ;;
esac
