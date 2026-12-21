#!/usr/bin/env bash
set -Eeuo pipefail
exec 3>&1
stage=guard
trap 'printf "RESULT: FAIL stage=%s\n" "$stage" >&3' ERR
exec >/dev/null 2>&1

[[ "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_ACTIONS:-}" == true ]]
[[ -z "${RUN_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ ]]

# Apache-maintained 4.9.7 image from Docker Hub, linux/amd64.
image=docker.io/apache/rocketmq@sha256:c0ffc9f5abd3ee8fb59682f9f2c84abba031f0a83500d60a7330ade2d9b7ccca
network="rocketmq-smoke-$GITHUB_RUN_ID"
namesrv="$network-namesrv"
broker="$network-broker"
broker_ip=172.29.250.10
module=/home/rocketmq/rocketmq-4.9.7/bin
topic=MiddlewareRehearsal
message=synthetic-middleware-smoke-payload

umask 077
work=$(mktemp -d "$RUNNER_TEMP/isolated-rocketmq.XXXXXX")
export DOCKER_CONFIG="$work/docker"
mkdir "$DOCKER_CONFIG"
network_created=false
cleanup() {
  if [[ "$network_created" == true ]]; then
    timeout --kill-after=2s 15s docker rm --force --volumes "$broker" "$namesrv" || true
    timeout --kill-after=2s 15s docker network rm "$network" || true
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT

stage=pull-apache-image
timeout --kill-after=5s 2m docker pull --platform linux/amd64 "$image"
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
CONFIG
chmod 0444 "$work/broker.conf"

limits=(--platform linux/amd64 --pull never --network "$network" --cap-drop ALL
  --security-opt no-new-privileges --log-driver none --restart no --cpus 2 --pids-limit 160)

stage=start-nameserver
timeout --kill-after=2s 25s docker run --detach --name "$namesrv" "${limits[@]}" \
  --network-alias namesrv --memory 2g --memory-swap 2g \
  --env 'JAVA_OPT_EXT=-Xms256m -Xmx256m -Xmn64m' \
  --entrypoint sh "$image" "$module/mqnamesrv"
stage=start-broker
timeout --kill-after=2s 25s docker run --detach --name "$broker" "${limits[@]}" \
  --ip "$broker_ip" --memory 2g --memory-swap 2g \
  --env 'JAVA_OPT_EXT=-Xms512m -Xmx512m' \
  --mount "type=bind,src=$work/broker.conf,dst=/tmp/rehearsal.conf,readonly" \
  --entrypoint sh "$image" "$module/mqbroker" -n namesrv:9876 -c /tmp/rehearsal.conf

admin() {
  timeout --kill-after=2s 16s docker exec "$namesrv" sh "$module/mqadmin" "$@" -n namesrv:9876
}

stage='broker-registration'
deadline=$((SECONDS + 75))
until output=$(admin clusterList) && grep -Fwq RehearsalBroker <<<"$output"; do
  [[ "$SECONDS" -lt "$deadline" ]]
  sleep 2
done

stage=isolated-topic
output=$(admin updateTopic -b "$broker_ip:10911" -t "$topic" -r 1 -w 1)
grep -Fq "create topic to $broker_ip:10911 success." <<<"$output"

stage=send-synthetic-message
deadline=$((SECONDS + 55))
until output=$(admin sendMessage -t "$topic" -p "$message" -b RehearsalBroker -i 0) \
    && grep -Fwq SEND_OK <<<"$output"; do
  [[ "$SECONDS" -lt "$deadline" ]]
  sleep 2
done

stage=receive-synthetic-message
deadline=$((SECONDS + 55))
until output=$(admin consumeMessage -t "$topic" -g MiddlewareRehearsalGroup \
      -b RehearsalBroker -i 0 -o 0 -c 1) \
    && grep -Fxq 'Consume ok' <<<"$output" \
    && grep -Fq "BODY: $message" <<<"$output"; do
  [[ "$SECONDS" -lt "$deadline" ]]
  sleep 2
done
printf 'RESULT: PASS RocketMQ broker registered and synthetic message round-trip\n' >&3
