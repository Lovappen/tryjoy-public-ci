#!/usr/bin/env bash
set -Eeuo pipefail
exec 3>&1
stage=guard
trap 'printf "RESULT: FAIL stage=%s\n" "$stage" >&3' ERR
exec >/dev/null 2>&1

[[ "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_ACTIONS:-}" == true ]]
[[ -z "${RUN_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
[[ "$GITHUB_RUN_ID" =~ ^[0-9]+$ ]]

# Docker Official Image, linux/amd64 manifests for 6.2.19-bookworm and 6.2.24-bookworm.
old_image=docker.io/library/redis@sha256:2892d67e5a1c3c104ee042fb4a21ebbff76abd94e4e78ee408c16e80945bd9be
new_image=docker.io/library/redis@sha256:4c5a489dc30054ba72a774903257f6ac401ebb01b801244305e08d8e6793118e
fixture_password=synthetic-rehearsal-only

umask 077
work=$(mktemp -d "$RUNNER_TEMP/isolated-redis.XXXXXX")
export DOCKER_CONFIG="$work/docker"
mkdir "$DOCKER_CONFIG"
container=

cleanup() {
  if [[ -n "$container" ]]; then
    timeout --kill-after=2s 15s docker rm --force "$container" || true
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT

stage=pull-official-images
timeout --kill-after=5s 2m docker pull --platform linux/amd64 "$old_image"
timeout --kill-after=5s 2m docker pull --platform linux/amd64 "$new_image"

client() {
  timeout --kill-after=2s 6s docker exec --env "REDISCLI_AUTH=$fixture_password" \
    "$container" redis-cli --raw "$@"
}

start_redis() {
  local image=$1 version=$2 storage=$3 mode=$4 appendonly=no
  if [[ "$mode" == aof ]]; then
    appendonly=yes
  fi
  container="redis-rehearsal-$GITHUB_RUN_ID-$mode"
  timeout --kill-after=2s 20s docker run --detach --name "$container" --pull never \
    --platform linux/amd64 --network none --read-only --user "$(id -u):$(id -g)" \
    --cap-drop ALL --security-opt no-new-privileges --log-driver none --restart no \
    --memory 128m --memory-swap 128m --pids-limit 32 --cpus 1 \
    --mount "type=bind,src=$storage,dst=/data" --entrypoint redis-server "$image" \
    --bind 127.0.0.1 --protected-mode yes --requirepass "$fixture_password" \
    --dir /data --save "" --dbfilename dump.rdb \
    --appendonly "$appendonly" --appendfilename appendonly.aof --appendfsync always
  local deadline=$((SECONDS + 20)) info denied
  until [[ "$(client PING)" == PONG ]]; do
    [[ "$SECONDS" -lt "$deadline" ]]
    sleep 1
  done
  info=$(client INFO server | tr -d '\r')
  grep -Fxq "redis_version:$version" <<<"$info"
  denied=$(timeout --kill-after=2s 6s docker exec "$container" redis-cli --raw PING)
  [[ "$denied" == 'NOAUTH Authentication required.' ]]
}

stop_redis() {
  timeout --kill-after=2s 15s docker stop --time 8 "$container"
  [[ "$(timeout --kill-after=2s 5s docker inspect --format '{{.State.ExitCode}} {{.State.OOMKilled}}' "$container")" == '0 false' ]]
  timeout --kill-after=2s 10s docker rm "$container"
  container=
}

rehearse() {
  local mode=$1 ttl storage="$work/$1" backup="$work/$1-backup"
  mkdir "$storage"
  stage="$mode-baseline"
  start_redis "$old_image" 6.2.19 "$storage" "$mode"
  [[ "$(client SET rehearsal:cache cached-value)" == OK ]]
  [[ "$(client SET rehearsal:ttl ttl-value EX 120)" == OK ]]
  [[ "$(client HSET rehearsal:object field original)" == 1 ]]
  if [[ "$mode" == rdb ]]; then
    [[ "$(client SAVE)" == OK ]]
  fi
  stop_redis
  stage="$mode-persistence-source"
  if [[ "$mode" == rdb ]]; then
    [[ -s "$storage/dump.rdb" && ! -e "$storage/appendonly.aof" ]]
  else
    [[ -s "$storage/appendonly.aof" && ! -e "$storage/dump.rdb" ]]
  fi
  cp -R -- "$storage" "$backup"

  stage="$mode-upgrade-read"
  start_redis "$new_image" 6.2.24 "$storage" "$mode"
  [[ "$(client GET rehearsal:cache)" == cached-value ]]
  [[ "$(client HGET rehearsal:object field)" == original ]]
  [[ "$(client GET rehearsal:ttl)" == ttl-value ]]
  ttl=$(client TTL rehearsal:ttl)
  [[ "$ttl" =~ ^[0-9]+$ && "$ttl" -gt 0 && "$ttl" -le 120 ]]
  stage="$mode-upgrade-write"
  [[ "$(client SET rehearsal:cache new-value)" == OK ]]
  [[ "$(client SET rehearsal:expires temporary EX 1)" == OK ]]
  local deadline=$((SECONDS + 6))
  until [[ "$(client EXISTS rehearsal:expires)" == 0 ]]; do
    [[ "$SECONDS" -lt "$deadline" ]]
    sleep 1
  done
  if [[ "$mode" == rdb ]]; then
    [[ "$(client SAVE)" == OK ]]
  fi
  stop_redis
  stage="$mode-candidate-restart"
  start_redis "$new_image" 6.2.24 "$storage" "$mode"
  [[ "$(client GET rehearsal:cache)" == new-value ]]
  [[ "$(client HGET rehearsal:object field)" == original ]]
  [[ "$(client EXISTS rehearsal:expires)" == 0 ]]
  stop_redis

  stage="$mode-preupgrade-backup-restore"
  start_redis "$old_image" 6.2.19 "$backup" "$mode"
  [[ "$(client GET rehearsal:cache)" == cached-value ]]
  [[ "$(client HGET rehearsal:object field)" == original ]]
  stop_redis
  printf 'RESULT: PASS Redis %s upgrade, restart and preupgrade backup restore\n' "$mode" >&3
}

rehearse rdb
rehearse aof
