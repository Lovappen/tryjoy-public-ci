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
  stage="start-nameserver-$version"
  timeout --kill-after=2s 25s docker run --detach --name "$namesrv" "${limits[@]}" \
    --network-alias namesrv --memory 2g --memory-swap 2g \
    --env 'JAVA_OPT_EXT=-Xms256m -Xmx256m -Xmn64m' \
    --entrypoint sh "$image" "$module/mqnamesrv"
  stage="start-broker-$version"
  timeout --kill-after=2s 25s docker run --detach --name "$broker" "${limits[@]}" \
    --ip "$broker_ip" --memory 2g --memory-swap 2g \
    --env 'JAVA_OPT_EXT=-Xms512m -Xmx512m' \
    --mount "type=bind,src=$work/broker.conf,dst=/tmp/rehearsal.conf,readonly" \
    --mount "$store_mount" --entrypoint sh "$image" "$module/mqbroker" \
    -n namesrv:9876 -c /tmp/rehearsal.conf
  stage="broker-registration-$version"
  local output deadline=$((SECONDS + 75))
  until output=$(admin clusterList) && grep -Fwq RehearsalBroker <<<"$output"; do
    [[ "$SECONDS" -lt "$deadline" ]]
    sleep 2
  done
}

admin() {
  timeout --kill-after=2s 16s docker exec "$namesrv" sh "$module/mqadmin" "$@" -n namesrv:9876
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

start "$old_image" 4.9.4
stage=isolated-topic
output=$(admin updateTopic -b "$broker_ip:10911" -t "$topic" -r 1 -w 1)
grep -Fq "create topic to $broker_ip:10911 success." <<<"$output"
stage=write-original
send "$before"
stage=read-original
receive 0 "$before"

stage=clean-stop-original-broker
timeout --kill-after=2s 15s docker exec "$broker" test -f /store/abort
timeout --kill-after=2s 15s docker exec "$broker" sh "$module/mqshutdown" broker
status=$(timeout --kill-after=2s 60s docker wait "$broker")
[[ "$status" == 0 || "$status" == 143 ]]
timeout --kill-after=2s 15s docker inspect --format '{{json .State}}' "$broker" |
  jq -e '.OOMKilled == false and .Error == "" and .Running == false'
timeout --kill-after=2s 15s docker run --rm --platform linux/amd64 --pull never \
  --network none --cap-drop ALL --security-opt no-new-privileges --user 3000:3000 \
  --mount "$store_mount,readonly" --entrypoint sh "$old_image" -ceu \
  'test ! -e /store/abort && test -s /store/config/topics.json'
timeout --kill-after=2s 15s docker rm --volumes "$broker"
timeout --kill-after=2s 15s docker rm --force --volumes "$namesrv"

start "$new_image" 4.9.7
stage=read-original-after-upgrade
receive 0 "$before"
stage=write-upgraded
send "$after"
stage=read-upgraded
receive 1 "$after"
printf 'RESULT: PASS RocketMQ 4.9.4 to 4.9.7 retained the original message and accepted a new message\n' >&3
