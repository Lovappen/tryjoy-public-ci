#!/usr/bin/env bash
set -Eeuo pipefail
exec 3>&1
exec >/dev/null 2>&1
stage=guard
trap 'printf "FAIL stage=%s\n" "$stage" >&3' ERR
[[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted ]]
[[ "${GITHUB_REPOSITORY:-}" == Lovappen/tryjoy-public-ci && "${GITHUB_REF:-}" == refs/heads/main ]]
[[ "${GITHUB_ACTOR:-}" == LincolnTryJoy && "${GITHUB_TRIGGERING_ACTOR:-}" == LincolnTryJoy ]]
[[ "${GITHUB_RUN_ATTEMPT:-}" == 1 && "${GITHUB_EVENT_NAME:-}" == workflow_dispatch ]]
[[ -z "${RUN_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$REGISTRY" == ccr.ccs.tencentyun.com ]]

case "$SLOT" in
  1) version=1.18.0-SNAPSHOT; allowed=4e395ec4d5bfd0a9cc286e0a35928dd39fcefb0a3d16c4b07f170bfbb2fa58bd ;;
  2) version=1.18.0-SNAPSHOT; allowed=1d1c10e786bfec8bc8276f066ec8e98f4f60e5f47db2e243b372eb064803a388 ;;
  3) version=1.17.0-SNAPSHOT; allowed=f98a9462fad85a2685b4ce0641ab25b36b0d713910f33b27a6201f3520feb05f ;;
  *) false ;;
esac
# Secret format: one ordered line per slot: repository_suffix service_module image_digest.
mapfile -t images <<<"$APPROVED_IMAGES"
[[ ${#images[@]} == 4 ]]
agent_digest=${images[3]}
[[ "$agent_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$(printf %s "$agent_digest" | sha256sum | cut -d ' ' -f 1)" == 5614453ba872e22a3b3bab4c7a31f6031cdd5f186370fa4c9f6db12a401da0e7 ]]
read -r suffix module digest extra <<<"${images[SLOT-1]}"
unset APPROVED_IMAGES images
[[ -z "$extra" && "$suffix" =~ ^[a-z0-9-]+$ && "$module" =~ ^[a-z0-9-]+$ ]]
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$(printf %s "$digest" | sha256sum | cut -d ' ' -f 1)" == "$allowed" ]]
ref="$REGISTRY/tryjoy/meta-$suffix@$digest"
jar="/home/webapps/$module/$module-$version.jar"

umask 077
work=$(mktemp -d "$RUNNER_TEMP/legacy-drain.XXXXXXXX")
export DOCKER_CONFIG="$work/docker"
mkdir "$DOCKER_CONFIG"
container=
cleanup() {
  if [[ -n "$container" ]]; then timeout 15s docker rm --force "$container" || true; fi
  if [[ -d "$work/agent" ]]; then find "$work/agent" -type d -exec chmod u+w {} + || true; fi
  rm -rf -- "$work"
}
trap cleanup EXIT
stage=login
printf '%s\n' "$REGISTRY_TOKEN" |
  timeout 45s env -u REGISTRY_TOKEN docker login "$REGISTRY" --username "$REGISTRY_USER" --password-stdin
unset REGISTRY_TOKEN REGISTRY_USER
stage=pull
timeout 4m docker pull --platform linux/amd64 "$ref"
timeout 15s docker image inspect "$ref" | jq -e --arg ref "$ref" '
  length == 1 and .[0].Os == "linux" and .[0].Architecture == "amd64"
  and (.[0].RepoDigests | index($ref) != null)
  and (.[0].Config.Volumes // {} | length) == 0
  and (.[0].Config.StopSignal // "SIGTERM" | . == "SIGTERM" or . == "TERM" or . == "15" or . == "")
'
stage=fixture-path
timeout 20s docker run --rm --pull never --network none --cap-drop ALL \
  --security-opt no-new-privileges --log-driver none --entrypoint /bin/sh "$ref" -c 'test -s "$1"' -- "$jar"
stage=agent
agent_ref="$REGISTRY/tryjoy/skywalking-java-agent@$agent_digest"
timeout 3m docker pull --platform linux/amd64 "$agent_ref"
timeout 15s docker image inspect "$agent_ref" | jq -e --arg ref "$agent_ref" '
  length == 1 and .[0].Os == "linux" and .[0].Architecture == "amd64"
  and (.[0].RepoDigests | index($ref) != null)
'
container=$(timeout 30s docker create --pull never --network none --entrypoint /bin/sh "$agent_ref" -c :)
timeout 60s docker cp "$container:/skywalking/agent/." - | head -c 100663297 > "$work/agent.tar"
[[ "$(stat -c '%s' "$work/agent.tar")" -le 100663296 ]]
timeout 15s docker rm "$container"
container=
mkdir "$work/agent"
python3 - "$work/agent.tar" "$work/agent" <<'PYAGENT'
import re
import sys
import tarfile
from pathlib import PurePosixPath

archive, root = sys.argv[1:]
seen = set()
total = 0
with tarfile.open(archive, "r:") as source:
    members = []
    for member in source:
        path = PurePosixPath(member.name)
        if not path.parts and member.isdir():
            continue
        if (path.is_absolute() or ".." in path.parts or path in seen or len(seen) >= 4096
                or not all(re.fullmatch(r"[A-Za-z0-9._+()-]+", part) for part in path.parts)
                or not (member.isdir() or member.isfile()) or member.sparse):
            raise ValueError("Invalid agent archive")
        seen.add(path)
        total += member.size
        if member.size > 64 * 1024**2 or total > 96 * 1024**2:
            raise ValueError("Agent archive exceeds bounds")
        members.append(member)
    if not any(m.name.lstrip("./") == "skywalking-agent.jar" and m.isfile() and m.size for m in members):
        raise ValueError("Missing agent JAR")
    source.extractall(root, members=members, filter="data")
PYAGENT
# The image runs the app as an unprivileged user. Only the bind-mounted
# agent subtree is traversable; the surrounding runner directory stays private.
find "$work/agent" -type f -exec chmod 0444 {} +
find "$work/agent" -depth -type d -exec chmod 0555 {} +
rm -f -- "$work/agent.tar"
rm -rf -- "$DOCKER_CONFIG"
stage=fixture
mkdir "$work/classes" "$work/exchange"
chmod 0777 "$work/exchange"
cat >"$work/DrainFixture.java" <<'JAVA'
import java.nio.file.*;
import java.util.concurrent.*;

public class DrainFixture {
    private static final Path root = Paths.get("/tmp/isolated-drain");
    private static final CountDownLatch finish = new CountDownLatch(1);
    private static final CountDownLatch committed = new CountDownLatch(1);

    private static void mark(String name) throws Exception {
        Files.createFile(root.resolve(name));
    }

    public static void main(String[] args) throws Exception {
        if (!"1.8".equals(System.getProperty("java.specification.version"))) System.exit(4);
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            try {
                mark("jvm-term");
                finish.countDown();
                if (committed.await(4, TimeUnit.SECONDS)) mark("jvm-drained");
            } catch (Exception failure) {
                throw new IllegalStateException(failure);
            }
        }));
        mark("transaction-open");
        finish.await();
        Path pending = root.resolve("payload.pending");
        Files.write(pending, new byte[] {42}, StandardOpenOption.CREATE_NEW);
        Files.move(pending, root.resolve("transaction-committed"), StandardCopyOption.ATOMIC_MOVE);
        committed.countDown();
    }
}
JAVA
javac --release 8 -d "$work/classes" "$work/DrainFixture.java"
jar cfe "$work/fixture.jar" DrainFixture -C "$work/classes" .
chmod 0444 "$work/fixture.jar"

classify_start_failure() {
  local detail=$1 category=UNCLASSIFIED
  if grep -Eiq 'error mounting|mount.*(not a directory|no such file)|invalid mount' "$detail"; then
    category=MOUNT
  elif grep -Eiq 'Error opening zip file|agent library failed|agent.*premain|JAR manifest.*agent' "$detail"; then
    category=JAVA_AGENT
  elif grep -Eiq 'permission denied|operation not permitted|read-only file system' "$detail"; then
    category=FILESYSTEM_ACCESS
  elif grep -Eiq 'could not reserve enough space|out of memory|cgroup|resource temporarily unavailable' "$detail"; then
    category=RESOURCE_LIMIT
  elif grep -Eiq 'OCI runtime|containerd|shim task|docker daemon' "$detail"; then
    category=CONTAINER_RUNTIME
  elif grep -Eiq 'unable to access jarfile|could not find or load main class|no main manifest' "$detail"; then
    category=JAVA_ENTRYPOINT
  elif grep -Eiq 'could not create the java virtual machine|unrecognized.*option' "$detail"; then
    category=JAVA_OPTIONS
  fi
  printf 'START_DIAGNOSTIC=%s\n' "$category" >&3
}

stage=container-create
if ! container=$(timeout 30s docker create --pull never --network none --memory 6g --memory-swap 6g --cpus 2 \
  --pids-limit 160 --cap-drop ALL --security-opt no-new-privileges --log-driver none --restart no \
  --mount "type=bind,src=$work/fixture.jar,dst=$jar,readonly" \
  --mount "type=bind,src=$work/agent,dst=/home/skywalking-agent,readonly" \
  --mount "type=bind,src=$work/exchange,dst=/tmp/isolated-drain" \
  -e "SERVICE_CODE=$module" -e "SERVICE_VERSION=$version" -e ENV=release -e SPRING_PROFILES_ACTIVE=release "$ref" 2>"$work/create.private"); then
  classify_start_failure "$work/create.private"
  false
fi
stage=jvm-start
# Direct attachment keeps raw output private and bounded without enabling
# a persistent Docker log driver. Only a fixed category can leave this runner.
# Background workers return status; only the main shell reports it.
(
  trap - ERR
  exec 3>&-
  ulimit -f 1024
  exec timeout --kill-after=2s 100s docker start --attach "$container"
) >"$work/start.private" 2>&1 &
attached=$!
wait_marker() {
  local deadline=$((SECONDS + $2))
  until [[ -f "$work/exchange/$1" ]]; do
    (( SECONDS < deadline )) || return 1
    sleep 0.05
  done
}
if ! wait_marker transaction-open 30; then
  classify_start_failure "$work/start.private"
  false
fi

stage=arm
(
  trap - ERR
  exec 3>&-
  exec timeout 45s docker exec "$container" sh -c '
set -eu
[ "$(cat /proc/1/comm)" = init.sh ]
find_jvm() {
    count=0
    for proc in /proc/[0-9]*; do
        [ "$(cat "$proc/comm" 2>/dev/null || true)" = java ] || continue
        count=$((count+1))
        child=${proc##*/}
    done
    [ "$count" -eq 1 ]
    [ "$(awk '"'"'$1=="PPid:" {print $2}'"'"' "/proc/$child/status")" = 1 ]
    stat=$(cat "/proc/$child/stat")
    born=$(printf "%s\n" "${stat##*) }" | awk '"'"'{print $20}'"'"')
    case "$born" in ""|*[!0-9]*) return 1;; esac
}
find_jvm
expected="$child:$born"
mark=/tmp/isolated-drain
: >"$mark/armed"
while [ ! -f "$mark/stop-observed" ]; do sleep 0.02; done
find_jvm
[ "$child:$born" = "$expected" ]
[ -f "$mark/transaction-open" ] && [ ! -e "$mark/transaction-committed" ]
kill -TERM "$child"
: >"$mark/forwarded"
'
) &
forwarder=$!
wait_marker armed 10

stage=stop
# Read the daemon event from just before stop, for the exact container.
# The waiting in-container exec is already armed before issuing stop.
since=$(date +%s)
(
  trap - ERR
  exec 3>&-
  exec timeout --kill-after=2s 15s python3 - "$container" "$since" "$work/exchange/stop-observed" <<'PYOBSERVER'
import json
import pathlib
import subprocess
import sys

container, since, marker = sys.argv[1:]
with subprocess.Popen(
    ["docker", "events", "--since", since, "--filter", f"container={container}",
     "--filter", "event=kill", "--format", "{{json .}}"],
    stdout=subprocess.PIPE,
    text=True,
) as events:
    try:
        for line in events.stdout:
            event = json.loads(line)
            actor = event.get("Actor", {})
            if (event.get("Action") != "kill" or actor.get("ID") != container
                    or actor.get("Attributes", {}).get("signal") not in ("15", "SIGTERM", "TERM")):
                raise SystemExit(1)
            pathlib.Path(marker).touch(exist_ok=False)
            break
        else:
            raise SystemExit(1)
    finally:
        # The stream is intentionally stopped after one event. Avoid a shell
        # pipeline whose expected SIGPIPE could fire the inherited ERR trap.
        if events.poll() is None:
            events.terminate()
        try:
            events.wait(timeout=2)
        except subprocess.TimeoutExpired:
            events.kill()
            events.wait()
PYOBSERVER
) &
observer=$!
(
  trap - ERR
  exec 3>&-
  exec timeout 28s docker stop --time 16 "$container"
) &
stopper=$!
wait_marker stop-observed 12
wait_marker forwarded 4
wait_marker jvm-drained 6
wait "$forwarder"
wait "$stopper"
wait "$observer"
attach_ok=false
if wait "$attached"; then
  attach_ok=true
fi
stage=verify
[[ -f "$work/exchange/jvm-term" && -f "$work/exchange/transaction-committed" ]]
[[ "$(od -An -tu1 "$work/exchange/transaction-committed" | tr -d ' \n')" == 42 ]]
code=$(timeout 10s docker inspect --format '{{.State.ExitCode}}' "$container")
[[ "$code" =~ ^[0-9]+$ ]]
printf 'CONTAINER_EXIT_CODE=%s\n' "$code" >&3
[[ "$code" == 0 ]]
stage=attach
[[ "$attach_ok" == true ]]
printf 'PASS wrapper_term_observed=true jvm_ppid=1 jvm_forwarded=true synthetic_commit=once exit_without_sigkill=true agent=verified\n' >&3
