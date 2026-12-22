#!/usr/bin/env bash
set -Eeuo pipefail
exec 3>&1
stage=guard
trap 'printf "RESULT: FAIL stage=%s\n" "$stage" >&3' ERR
exec >/dev/null 2>&1

[[ "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_ACTIONS:-}" == true ]]
[[ -z "${RUN_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ ]]

# Apache-maintained images from Docker Hub, linux/amd64.
old_image=docker.io/apache/rocketmq@sha256:79b41e2956de07c576949bedf8f9bc5eac9f1eeb72362b89ee2344219e5a46b1
new_image=docker.io/apache/rocketmq@sha256:c0ffc9f5abd3ee8fb59682f9f2c84abba031f0a83500d60a7330ade2d9b7ccca
network="rocketmq-smoke-$GITHUB_RUN_ID"
namesrv="$network-namesrv"
broker="$network-broker"
extractor="$network-extractor"
broker_ip=172.29.250.10
store="$network-store"
topic=MiddlewareRehearsal
before=synthetic-before-rocketmq-upgrade
after=synthetic-after-rocketmq-upgrade

umask 077
work=$(mktemp -d "$RUNNER_TEMP/isolated-rocketmq.XXXXXX")
export DOCKER_CONFIG="$work/docker"
mkdir "$DOCKER_CONFIG"
network_created=false
store_created=false
cleanup() {
  timeout --kill-after=2s 15s docker rm --force --volumes "$extractor" || true
  if [[ "$network_created" == true ]]; then
    timeout --kill-after=2s 15s docker rm --force --volumes "$broker" "$namesrv" || true
    timeout --kill-after=2s 15s docker network rm "$network" || true
  fi
  if [[ "$store_created" == true ]]; then
    timeout --kill-after=2s 15s docker volume rm "$store" || true
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT

stage=pull-apache-images
for image in "$old_image" "$new_image"; do
  timeout --kill-after=5s 2m docker pull --platform linux/amd64 "$image"
done
stage=pin-fastjson
launch_root=/home/rocketmq/rocketmq-4.9.7
new_lib="$work/rocketmq-4.9.7-lib"
mkdir -m 0755 "$new_lib"
timeout --kill-after=2s 20s docker create --name "$extractor" --network none \
  --platform linux/amd64 --pull never "$new_image"
timeout --kill-after=2s 30s docker cp "$extractor:$launch_root/lib/." "$new_lib"
chmod 0755 "$new_lib"
timeout --kill-after=2s 15s docker rm --volumes "$extractor"
old_fastjson="$new_lib/fastjson-1.2.69_noneautotype.jar"
new_fastjson="$new_lib/fastjson-1.2.84.jar"
printf '%s  %s\n' 6d6a42c8a9861f74892ff282694f673683a2b69c7bb622afc46f0a74e8377a7a "$old_fastjson" |
  sha256sum --check --status
rm -- "$old_fastjson"
curl --disable --fail --silent --show-error --proto '=https' \
  --connect-timeout 10 --max-time 35 \
  'https://repo.maven.apache.org/maven2/com/alibaba/fastjson/1.2.84/fastjson-1.2.84.jar' \
  -o "$new_fastjson"
printf '%s  %s\n' 31ec9e36ea2f5304c466a72638344b21171e64483d783c3b71d8e4ab0e72733d "$new_fastjson" |
  sha256sum --check --status
fastjson_files=("$new_lib"/fastjson*.jar)
[[ "${#fastjson_files[@]}" == 1 && "${fastjson_files[0]}" == "$new_fastjson" ]]
chmod 0644 "$new_fastjson"
stage=isolated-network
timeout --kill-after=2s 15s docker network create --internal --subnet 172.29.250.0/24 "$network"
network_created=true

cat >"$work/broker.conf" <<CONFIG
brokerClusterName=MiddlewareRehearsalCluster
brokerName=RehearsalBroker
brokerId=0
brokerIP1=$broker_ip
brokerRole=ASYNC_MASTER
flushDiskType=SYNC_FLUSH
autoCreateTopicEnable=false
storePathRootDir=/store
storePathCommitLog=/store/commitlog
CONFIG
chmod 0444 "$work/broker.conf"

limits=(--platform linux/amd64 --pull never --network "$network" --cap-drop ALL
  --security-opt no-new-privileges --log-driver none --restart no --cpus 2 --pids-limit 160)

store_mount="type=volume,src=$store,dst=/store,volume-nocopy"
stage=private-store
timeout --kill-after=2s 15s docker volume create "$store"
store_created=true
timeout --kill-after=2s 20s docker run --rm --platform linux/amd64 --pull never \
  --network none --cap-drop ALL --cap-add CHOWN --security-opt no-new-privileges \
  --user 0:0 --mount "$store_mount" --entrypoint chown "$old_image" 3000:3000 /store

start() {
  local image=$1 version=$2
  module="/home/rocketmq/rocketmq-$version/bin"
  local safe_mode='' patched_mount=()
  admin_env=()
  if [[ "$version" == 4.9.7 ]]; then
    safe_mode=' -Dfastjson.parser.safeMode=true'
    patched_mount=(--mount "type=bind,src=$new_lib,dst=$launch_root/lib,readonly")
    admin_env=(--env "JAVA_OPT=$safe_mode")
  fi
  stage="start-nameserver-$version"
  timeout --kill-after=2s 25s docker run --detach --name "$namesrv" "${limits[@]}" \
    --network-alias namesrv --memory 2g --memory-swap 2g \
    --env "JAVA_OPT_EXT=-Xms256m -Xmx256m -Xmn64m$safe_mode" "${patched_mount[@]}" \
    --entrypoint sh "$image" "$module/mqnamesrv"
  stage="start-broker-$version"
  timeout --kill-after=2s 25s docker run --detach --name "$broker" "${limits[@]}" \
    --ip "$broker_ip" --memory 2g --memory-swap 2g \
    --env "JAVA_OPT_EXT=-Xms512m -Xmx512m$safe_mode" "${patched_mount[@]}" \
    --mount "type=bind,src=$work/broker.conf,dst=/tmp/rehearsal.conf,readonly" \
    --mount "$store_mount" --entrypoint sh "$image" "$module/mqbroker" \
    -n namesrv:9876 -c /tmp/rehearsal.conf
  stage="broker-registration-$version"
  local output deadline=$((SECONDS + 75))
  until output=$(admin clusterList) && grep -Fwq RehearsalBroker <<<"$output"; do
    [[ "$SECONDS" -lt "$deadline" ]]
    sleep 2
  done
  if [[ "$version" == 4.9.7 ]]; then
    stage=verify-patched-daemon-classpaths
    local container
    for container in "$namesrv" "$broker"; do
      local role=broker
      [[ "$container" != "$namesrv" ]] || role=nameserver
      stage="verify-patched-$role"
      local result=0
      # The container shell expands its own /proc paths and positional arguments.
      # shellcheck disable=SC2016
      timeout --kill-after=2s 15s docker exec "$container" sh -ceu '
        for path in /proc/[0-9]*/cmdline; do
          executable=$(readlink "${path%/cmdline}/exe" 2>/dev/null) || continue
          case "$executable" in */java) ;; *) continue ;; esac
          if tr "\000" "\n" <"$path" 2>/dev/null | grep -xE "org\.apache\.rocketmq\.(namesrv\.NamesrvStartup|broker\.BrokerStartup)" >/dev/null; then
            args=$(tr "\000" "\n" <"$path")
            printf "%s\n" "$args" | grep -Fx -- "-Dfastjson.parser.safeMode=true" >/dev/null || exit 21
            lib=/home/rocketmq/rocketmq-4.9.7/lib
            classpath=$(printf "%s\n" "$args" | awk "/^(-cp|-classpath|--class-path)$/ {getline; print; exit}")
            actual_lib=$(readlink -f "$lib")
            process_dir=$(readlink "${path%/cmdline}/cwd") || exit 22
            printf "%s\n" "$classpath" | tr ":" "\n" | (
              found=false
              while IFS= read -r entry; do
                case "$entry" in "") continue ;; /*) ;; *) entry="$process_dir/$entry" ;; esac
                case "${entry##*/}" in
                  "*"|fastjson-1.2.84.jar)
                    parent=$(readlink -f "${entry%/*}" 2>/dev/null) || continue
                    if test "$parent" = "$actual_lib"; then found=true; fi
                    ;;
                  fastjson*.jar) exit 1 ;;
                esac
              done
              test "$found" = true
            ) || {
              found=false
              for fd in "${path%/cmdline}"/fd/*; do
                if test "$fd" -ef "$lib/fastjson-1.2.84.jar"; then found=true; break; fi
              done
              test "$found" = true || exit 22
            }
            set -- "$lib"/fastjson*.jar
            test "$#" -eq 1 && test "$1" = "$lib/fastjson-1.2.84.jar" || exit 23
            printf "%s  %s\n" 31ec9e36ea2f5304c466a72638344b21171e64483d783c3b71d8e4ab0e72733d "$1" |
              sha256sum --check --status || exit 24
            exit 0
          fi
        done
        exit 25
      ' || result=$?
      case "$result" in
        0) ;;
        21) stage+="-safemode-missing" ;;
        22) stage+="-library-path-missing" ;;
        23) stage+="-unexpected-jar-set" ;;
        24) stage+="-jar-checksum" ;;
        25) stage+="-java-process-missing" ;;
        *) stage+="-probe-execution" ;;
      esac
      [[ "$result" == 0 ]]
    done
  fi
}

admin() {
  timeout --kill-after=2s 16s docker exec "${admin_env[@]}" "$namesrv" sh "$module/mqadmin" "$@" -n namesrv:9876
}

send() {
  local output
  output=$(admin sendMessage -t "$topic" -p "$1" -b RehearsalBroker -i 0)
  grep -Fwq SEND_OK <<<"$output"
}

receive() {
  local offset=$1 message=$2 output deadline=$((SECONDS + 55))
  until output=$(admin consumeMessage -t "$topic" -g MiddlewareRehearsalGroup \
      -b RehearsalBroker -i 0 -o "$offset" -c 1) \
      && grep -Fxq 'Consume ok' <<<"$output" \
      && grep -Eq "BODY: $message$" <<<"$output"; do
    [[ "$SECONDS" -lt "$deadline" ]]
    sleep 2
  done
}

stop() {
  local image=$1 version=$2 status
  stage="clean-stop-$version"
  timeout --kill-after=2s 15s docker exec "$broker" test -f /store/abort
  timeout --kill-after=2s 15s docker exec "$broker" sh "$module/mqshutdown" broker
  status=$(timeout --kill-after=2s 60s docker wait "$broker")
  [[ "$status" == 0 || "$status" == 143 ]]
  timeout --kill-after=2s 15s docker inspect --format '{{json .State}}' "$broker" |
    jq -e '.OOMKilled == false and .Error == "" and .Running == false'
  timeout --kill-after=2s 15s docker run --rm --platform linux/amd64 --pull never \
    --network none --cap-drop ALL --security-opt no-new-privileges --user 3000:3000 \
    --mount "$store_mount,readonly" --entrypoint sh "$image" -ceu \
    'test ! -e /store/abort && test -s /store/config/topics.json'
  timeout --kill-after=2s 15s docker rm --volumes "$broker"
  timeout --kill-after=2s 15s docker rm --force --volumes "$namesrv"
}

start "$old_image" 4.9.4
stage=isolated-topic
output=$(admin updateTopic -b "$broker_ip:10911" -t "$topic" -r 1 -w 1)
grep -Fq "create topic to $broker_ip:10911 success." <<<"$output"
stage=write-original
send "$before"
stage=read-original
receive 0 "$before"

stop "$old_image" 4.9.4

start "$new_image" 4.9.7
stage=read-original-after-upgrade
receive 0 "$before"
stage=write-upgraded
send "$after"
stage=read-upgraded
receive 1 "$after"
stop "$new_image" 4.9.7
start "$new_image" 4.9.7
stage=read-both-after-patched-restart
receive 0 "$before"
receive 1 "$after"
printf 'RESULT: PASS patched RocketMQ 4.9.7 SafeMode retained both synthetic messages after restart\n' >&3
