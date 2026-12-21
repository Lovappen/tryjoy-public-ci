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
verify_chatbot_exec=$(jq -r '.inputs.verify_chatbot_exec // "false"' "$GITHUB_EVENT_PATH")
[[ "$verify_chatbot_exec" == false || ( "$verify_chatbot_exec" == true && ( "$SERVICE" == prod-chatbot || "$SERVICE" == prod-chatbot-rev87 ) ) ]]
agent_digest=$(jq -r '.inputs.chatbot_agent_digest // ""' "$GITHUB_EVENT_PATH")
if [[ -n "$agent_digest" ]]; then
  [[ ( "$SERVICE" == prod-chatbot || "$SERVICE" == prod-chatbot-rev87 ) && "$verify_chatbot_exec" == true && "$agent_digest" =~ ^sha256:[0-9a-f]{64}$ ]]
  printf %s "$agent_digest" | sha256sum | awk '{print $1}' |
    grep -Fxq 5614453ba872e22a3b3bab4c7a31f6031cdd5f186370fa4c9f6db12a401da0e7
fi
[[ "$base" =~ ^sha256:[0-9a-f]{64}$ && "$candidate" =~ ^sha256:[0-9a-f]{64}$ && "$base" != "$candidate" ]]
[[ "$candidate_run" =~ ^[1-9][0-9]{0,29}$ && "$GITHUB_RUN_ID" =~ ^[1-9][0-9]{0,29}$ ]]
repository_service="$SERVICE"
case "$SERVICE" in
  app) approved=2ef144e5a2618c55719d0601733b68f3d6fd75d798191203799aca6fb97104a4; module=tryfun-app ;;
  game) approved=4381f26afe086e44d2fcba23093e3e98f409a9fec099f2ef44c0269e8544faec; module=tryfun-game-server ;;
  activity) approved=60b40807192015f71ab4bd4d5334f5b723446fdcd4561793b0867eaaee9bcf9f; module=tryfun-activity-server ;;
  prod-chatbot)
    [[ "$candidate_run" == 50729233514 ]]
    approved=7464e6c588fdd557c94bc3b3cceaa9ead6383500fd2f64f2784296a883b1547a
    module=tryfun-chatbot-server
    repository_service=chatbot
    ;;
  prod-chatbot-rev87)
    [[ "$candidate_run" == 50744803658 && "$verify_chatbot_exec" == true && -n "$agent_digest" ]]
    approved=2df4ae0897b1d2115b5ffcb4cc102733bcde492f88e759a812215a1818089890
    printf %s "$candidate" | sha256sum | awk '{print $1}' |
      grep -Fxq 187cabdab9c5d85c9dd5ce7190ebdcbacd90ca9badb4d37ac8fc04ce012b0a31
    module=tryfun-chatbot-server
    repository_service=chatbot
    ;;
  *) false ;;
esac
printf %s "$base" | sha256sum | awk '{print $1}' | grep -Fxq "$approved"
repo="$REGISTRY/tryjoy/meta-$repository_service"
base_ref="$repo@$base"
candidate_ref="$repo@$candidate"
tag="$repo:prod-fastjson-candidate-1.2.84-$candidate_run"
java=/usr/local/openjdk-8/bin/java
version=1.18.0-SNAPSHOT
jar="/home/webapps/$module/$module-$version.jar"
marker="/tmp/fastjson-signal-$GITHUB_RUN_ID"

umask 077
work=$(mktemp -d "$RUNNER_TEMP/fastjson-launcher.XXXXXX")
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
    all(.[]; .Os == "linux" and .Architecture == "amd64" and
        (.Config.Volumes // {} | length) == 0 and
        (.Config.Env | map(select(startswith("JAVA_HOME="))) == ["JAVA_HOME=/usr/local/openjdk-8"]) and
        (.Config.Env | map(select(startswith("PATH="))) | length == 1 and
             (.[0] | startswith("PATH=/usr/local/openjdk-8/bin:")))) and
    .[0].Config == .[1].Config and
    .[0].RootFS.Layers == .[1].RootFS.Layers[:-1]
  '

stage=fixture
# Only a java -jar invocation for the selected app can make the shim ready.
cat >"$work/java" <<SHIM
#!/bin/sh
while [ "\$#" -ge 2 ]; do
  if [ "\$1" = -jar ] && [ -f "\$2" ] && [ -f "$jar" ] &&
     [ "\$(readlink -f -- "\$2")" = "$jar" ]; then
    trap 'printf TERM >"$marker.term"; exit 0' TERM
    printf '%s\n' "\$\$" >"$marker.ready"
    while :; do
      sleep 1 &
      wait \$!
    done
  fi
  shift
done
exit 64
SHIM
chmod 0555 "$work/java"

read_marker() {
  local kind=$1
  rm -f -- "$work/$kind"
  timeout --kill-after=1s 3s docker cp "$container:$marker.$kind" "$work/$kind" &&
    [[ -f "$work/$kind" && ! -L "$work/$kind" && $(wc -c <"$work/$kind") -le 12 ]]
}

read_jvm_output() {
  local details=$1 archive="$work/jvm-output.tar"
  timeout --kill-after=1s 5s docker cp "$container:$marker.output" - |
    head -c 262144 >"$archive" || return 1
  timeout --kill-after=1s 5s python3 - "$archive" "$details" "${marker##*/}.output" <<'PYTHON'
import sys
import tarfile
from pathlib import Path

saved, output, expected = sys.argv[1:]
with tarfile.open(saved, "r:") as archive:
    entries = archive.getmembers()
    if (len(entries) != 1 or not entries[0].isfile() or entries[0].sparse
            or entries[0].name not in (expected, "./" + expected) or entries[0].size > 131072):
        raise ValueError("Unexpected fixture output")
    with archive.extractfile(entries[0]) as stream:
        Path(output).write_bytes(stream.read())
PYTHON
}

report_jvm_start_failure() {
  local label=$1
  local details="$work/jvm-startup-private" category=UNCLASSIFIED state
  state=$(timeout --kill-after=1s 5s docker inspect --format '{{json .State}}' "$container" |
    jq -ce '{running: .Running, exit: .ExitCode, oom: .OOMKilled}') || state=null
  if read_jvm_output "$details"; then
    if [[ ! -s "$details" ]]; then
      category=NO_OUTPUT
    elif grep -Fq 'JVM_FIXTURE_INVALID JAVA_VERSION' "$details"; then
      category=JAVA_VERSION
    elif grep -Fq 'JVM_FIXTURE_INVALID PID' "$details"; then
      category=PID
    elif grep -Fq 'JVM_FIXTURE_INVALID MARKER_PATH' "$details"; then
      category=MARKER_PATH
    elif grep -Fq 'JVM_FIXTURE_INVALID FIXTURE_IO' "$details"; then
      category=FIXTURE_IO
    elif grep -Eiq 'agent library failed|processing of -javaagent failed|premain|java\.lang\.instrument' "$details"; then
      category=AGENT
    elif grep -Eiq 'Error opening zip file or JAR manifest missing.*skywalking' "$details"; then
      category=AGENT
    elif grep -Eiq 'java\.rmi|ExportException|address already in use' "$details"; then
      category=LISTENER
    elif grep -Eiq 'unable to access jarfile|jar manifest|could not find or load main class|UnsupportedClassVersionError' "$details"; then
      category=JAR_OR_MAIN_CLASS
    elif grep -Eiq 'unrecognized (vm )?option|could not (create the java virtual machine|reserve enough space|allocate)|unable to create new native thread' "$details"; then
      category=JVM_INITIALIZATION
    elif grep -Eiq 'permission denied|read-only file system' "$details"; then
      category=FILESYSTEM
    fi
  else
    category=LOG_UNAVAILABLE
  fi
  rm -f -- "$details" "$work/jvm-output.tar"
  printf 'STATUS: %s startup failed category=%s state=%s\n' "$label" "$category" "$state" >&3
}

start_jvm_container() {
  local details="$work/docker-start-private" category=UNCLASSIFIED status
  if (ulimit -f 128; timeout --kill-after=2s 20s docker start "$container") 2>"$details"; then
    rm -f -- "$details"
    return 0
  else
    status=$?
  fi
  if [[ "$status" == 124 || "$status" == 137 ]]; then
    category=TIMEOUT
  elif grep -Eiq 'logging driver|log-opt|max-file|max-size' "$details"; then
    category=LOGGING_DRIVER
  elif grep -Eiq 'error mounting|invalid mount|mount .*(not a directory|no such file)|bind source path' "$details"; then
    category=MOUNT
  elif grep -Eiq 'memory limit|memory reservation|cgroup|out of memory|resource temporarily unavailable' "$details"; then
    category=RESOURCES
  elif grep -Eiq 'no space left on device|read-only file system' "$details"; then
    category=HOST_FILESYSTEM
  elif grep -Eiq 'permission denied|operation not permitted' "$details"; then
    category=PERMISSIONS
  elif grep -Eiq 'OCI runtime|shim task|containerd|docker daemon' "$details"; then
    category=ENGINE
  fi
  rm -f -- "$details"
  printf 'STATUS: Docker fixture start failed category=%s exit=%s\n' "$category" "$status" >&3
  return "$status"
}

prepare_jvm_agent() {
  local ref="$REGISTRY/tryjoy/skywalking-java-agent@$agent_digest"
  local archive="$work/chatbot-agent.tar"
  stage=agent-image-pull
  timeout --kill-after=5s 3m docker pull --platform linux/amd64 "$ref"
  timeout --kill-after=2s 15s docker image inspect "$ref" |
    jq -e --arg ref "$ref" 'length == 1 and (.[0].Os == "linux" and .[0].Architecture == "amd64")
                          and (.[0].RepoDigests | index($ref) != null)'
  stage=agent-files
  container=$(timeout --kill-after=2s 30s docker create --pull never --network none --entrypoint /bin/sh "$ref" -c :)
  timeout --kill-after=2s 60s docker cp "$container:/skywalking/agent/." - |
    head -c 100663297 >"$archive"
  [[ "$(stat -c '%s' "$archive")" -le 100663296 ]]
  timeout --kill-after=2s 15s docker rm "$container"
  container=
  mkdir "$work/agent"
  timeout --kill-after=2s 45s python3 - "$archive" "$work/agent" <<'PYTHON'
import re
import sys
import tarfile
from pathlib import Path, PurePosixPath

source, destination = map(Path, sys.argv[1:])
files = {}
with tarfile.open(source, "r:") as archive:
    payload_bytes = 0
    for member in archive:
        name = PurePosixPath(member.name)
        if name.is_absolute() or ".." in name.parts or len(member.name) > 255:
            raise ValueError("Unexpected agent path")
        if not name.parts and member.isdir():
            continue
        if (not name.parts or name in files or len(files) >= 4096
                or not all(re.fullmatch(r"[A-Za-z0-9._+()-]+", part) for part in name.parts)
                or not (member.isdir() or member.isfile()) or member.sparse):
            raise ValueError("Unexpected agent entry")
        payload_bytes += member.size
        if member.size > 64 * 1024**2 or payload_bytes > 96 * 1024**2:
            raise ValueError("Unexpected agent size")
        files[name] = member
    jar = files.get(PurePosixPath("skywalking-agent.jar"))
    if not jar or not jar.isfile() or jar.size == 0:
        raise ValueError("Missing agent runtime")
    archive.extractall(destination, members=files.values(), filter="data")
# Owner-writable directories allow cleanup; the JVM sees a read-only bind.
for path in destination.rglob("*"):
    if path.is_dir():
        path.chmod(0o755)
    else:
        path.chmod(0o555 if path.stat().st_mode & 0o111 else 0o444)
destination.chmod(0o755)
PYTHON
  rm -- "$archive"
}

rehearse() {
  local label=$1 pid state signal_observed=false
  shift
  local memory=256m pids=64 jvm=false
  if [[ "$label" == jvm-control || "$label" == jvm-remedy ]]; then
    jvm=true
    memory=4g
    pids=128
  fi
  local -a limits=(--network none --memory "$memory" --memory-swap "$memory" --cpus 1 --pids-limit "$pids"
    --cap-drop ALL --security-opt no-new-privileges --log-driver none --restart no
    --env "SERVICE_CODE=$module" --env "SERVICE_VERSION=$version"
    --env ENV=release --env SPRING_PROFILES_ACTIVE=release)
  if [[ "$jvm" == true ]]; then
    limits+=(--env "FIXTURE_MARKER=$marker" --env "FIXTURE_JAR=$jar"
      --mount "type=bind,src=$work/shutdown-hook.jar,dst=$jar,readonly")
  else
    limits+=(--mount "type=bind,src=$work/java,dst=$java,readonly")
  fi
  if [[ "$label" == remedy || "$label" == jvm-remedy ]]; then
    limits+=(--mount "type=bind,src=$work/exec-init,dst=/home/springboot/init.sh,readonly")
  fi
  if [[ "$label" == jvm-remedy && -n "$agent_digest" ]]; then
    limits+=(--mount "type=bind,src=$work/agent,dst=/home/skywalking-agent,readonly")
  fi
  stage="$label-create"
  container=$(timeout --kill-after=2s 30s docker create "${limits[@]}" "$@")
  if [[ "$label" == original || "$label" == candidate ]]; then
    stage="$label-launcher"
    timeout --kill-after=2s 10s docker cp "$container:/home/springboot/init.sh" "$work/$label-init"
    [[ -f "$work/$label-init" && ! -L "$work/$label-init" ]]
    if [[ "$label" == candidate ]]; then
      cmp -- "$work/original-init" "$work/candidate-init"
    fi
  fi
  stage="$label-start"
  if [[ "$jvm" == true ]]; then
    start_jvm_container
  else
    timeout --kill-after=2s 20s docker start "$container"
  fi
  stage="$label-ready"
  local deadline=$((SECONDS + 30))
  while ! read_marker ready; do
    if [[ "$SECONDS" -ge "$deadline" ]] ||
       [[ "$(timeout --kill-after=1s 3s docker inspect --format '{{.State.Running}}' "$container")" != true ]]; then
      if [[ "$jvm" == true ]]; then
        report_jvm_start_failure "$label"
      fi
      false
    fi
    sleep 1
  done
  pid=$(cat "$work/ready")
  [[ "$pid" =~ ^[1-9][0-9]*$ ]]
  if [[ "$label" == control || "$label" == remedy || "$jvm" == true ]]; then
    [[ "$pid" == 1 ]]
  fi

  stage="$label-term"
  timeout --kill-after=2s 10s docker kill --signal TERM "$container"
  deadline=$((SECONDS + 10))
  while [[ "$SECONDS" -lt "$deadline" ]]; do
    if read_marker term && [[ "$(cat "$work/term")" == TERM ]]; then
      signal_observed=true
      break
    fi
    sleep 1
  done
  stage="$label-final-state"
  state=$(timeout --kill-after=1s 5s docker inspect --format '{{json .State}}' "$container")
  jq -e '.OOMKilled == false and .Error == "" and (.Running | type == "boolean")' <<<"$state"
  if [[ "$label" == control ]]; then
    [[ "$signal_observed" == true ]]
    printf 'RESULT: control TERM_RECEIVED\n' >&3
  elif [[ "$label" == remedy ]]; then
    [[ "$signal_observed" == true ]]
    stage=remedy-shim-exit
    [[ "$(timeout --kill-after=2s 10s docker wait "$container")" == 0 ]]
    timeout --kill-after=1s 5s docker inspect --format '{{json .State}}' "$container" |
      jq -e '.OOMKilled == false and .Error == "" and .Running == false and .ExitCode == 0'
    printf 'RESULT: remedy TERM_RECEIVED_AS_PID1_AND_EXITED\n' >&3
  elif [[ "$jvm" == true ]]; then
    [[ "$signal_observed" == true ]]
    stage="$label-exit"
    local exit_code
    exit_code=$(timeout --kill-after=2s 10s docker wait "$container")
    [[ "$exit_code" == 0 || "$exit_code" == 143 ]]
    timeout --kill-after=1s 5s docker inspect --format '{{json .State}}' "$container" |
      jq -e --argjson code "$exit_code" \
        '.OOMKilled == false and .Error == "" and .Running == false and .ExitCode == $code'
    printf 'RESULT: %s real JVM PID1 shutdown hook and timely exit\n' "$label" >&3
  elif [[ "$signal_observed" == true ]]; then
    printf 'RESULT: %s TERM_RECEIVED\n' "$label" >&3
  elif [[ "$(jq -r .Running <<<"$state")" == true ]]; then
    stage="$label-ready-readback"
    read_marker ready
    [[ "$(cat "$work/ready")" == "$pid" ]]
    # An absent or unreadable TERM marker does not establish that TERM was lost.
    printf 'RESULT: %s TERM_RECEIPT_UNKNOWN_RUNNING\n' "$label" >&3
  else
    printf 'RESULT: %s EXIT_WITHOUT_TERM_RECEIPT\n' "$label" >&3
  fi
  stage="$label-cleanup"
  timeout --kill-after=2s 15s docker rm --force "$container"
  container=
}

printf 'STATUS: Docker TERM delivery only\n' >&3
rehearse control --entrypoint "$java" "$candidate_ref" -jar "$jar"
rehearse original "$base_ref"
rehearse candidate "$candidate_ref"

if [[ "$verify_chatbot_exec" == true ]]; then
  stage=remedy-launcher-config
  timeout --kill-after=2s 15s docker image inspect "$candidate_ref" |
    jq -e '.[0].Config |
           .Entrypoint == ["/bin/bash", "-c"] and .Cmd == ["/home/springboot/init.sh start"]'

  stage=remedy-source-rewrite
  python3 "$GITHUB_WORKSPACE/.github/scripts/chatbot-launcher-exec.py" \
    rewrite "$work/candidate-init" "$work/exec-init"
  chmod 0555 "$work/exec-init"
  stage=remedy-syntax
  bash -n "$work/exec-init"
  # Replace the outer shell at the same boundary; the image entrypoint remains bash -c.
  rehearse remedy "$candidate_ref" 'exec /home/springboot/init.sh start'

  stage=jvm-fixture
  mkdir "$work/classes"
  cat >"$work/ShutdownHook.java" <<'JAVA'
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.nio.file.StandardOpenOption;
import java.util.concurrent.CountDownLatch;

public final class ShutdownHook {
    private static String read(String path) throws IOException {
        return new String(Files.readAllBytes(Paths.get(path)), StandardCharsets.US_ASCII).trim();
    }

    private static void mark(String path, String value) throws IOException {
        Files.write(Paths.get(path), value.getBytes(StandardCharsets.US_ASCII),
                    StandardOpenOption.CREATE_NEW, StandardOpenOption.WRITE);
    }

    private static void check(boolean condition, String category) {
        if (!condition) {
            System.err.println("JVM_FIXTURE_INVALID " + category);
            System.exit(4);
        }
    }

    public static void main(String[] args) throws Exception {
        check("1.8".equals(System.getProperty("java.specification.version")), "JAVA_VERSION");
        try {
            check(read("/proc/self/stat").startsWith("1 "), "PID");
        } catch (IOException error) {
            check(false, "FIXTURE_IO");
        }
        final String marker = System.getenv("FIXTURE_MARKER");
        check(marker != null && marker.matches("/tmp/fastjson-signal-[0-9]+"), "MARKER_PATH");
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            try {
                mark(marker + ".term", "TERM");
            } catch (IOException error) {
                throw new IllegalStateException("Shutdown hook marker failed", error);
            }
        }));
        try {
            mark(marker + ".ready", "1");
        } catch (IOException error) {
            check(false, "FIXTURE_IO");
        }
        new CountDownLatch(1).await();
    }
}
JAVA
  timeout --kill-after=2s 30s javac --release 8 -d "$work/classes" "$work/ShutdownHook.java"
  timeout --kill-after=2s 20s jar cfe "$work/shutdown-hook.jar" ShutdownHook -C "$work/classes" .
  chmod 0444 "$work/shutdown-hook.jar"
  # Capture stdout/stderr synchronously so immediate JVM errors survive container exit.
  # These synthetic probes have no business traffic and cap their file writes at 128 KiB.
  capture='ulimit -f 128
    umask 077
    exec >"$FIXTURE_MARKER.output" 2>&1'
  rehearse jvm-control "$candidate_ref" "$capture
    exec /usr/local/openjdk-8/bin/java -Xms32m -Xmx128m -jar \"\$FIXTURE_JAR\""
  if [[ -n "$agent_digest" ]]; then
    prepare_jvm_agent
  fi
  rehearse jvm-remedy "$candidate_ref" "$capture
    exec /home/springboot/init.sh start"
fi
