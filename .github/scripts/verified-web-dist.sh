#!/usr/bin/env bash
# Keep candidate execution and output isolated from the public runner.
set +x
set -Eeuo pipefail
umask 077
exec 3>&1
exec >/dev/null 2>&1

stage=guard
work=
container=
test_number=0
cleanup() {
  local status=$?
  trap - EXIT
  if [[ -n "$container" ]]; then
    timeout 30s docker rm -f "$container" 3>&- || true
  fi
  if [[ -n "$work" ]]; then
    rm -rf -- "$work" 3>&- || true
  fi
  if (( status != 0 )); then
    case "$stage" in
      node-tests|chromium-tests) printf 'RESULT: FAIL stage=%s test=%d\n' "$stage" "$test_number" >&3 ;;
      *) printf 'RESULT: FAIL stage=%s\n' "$stage" >&3 ;;
    esac
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ "$#" == 0 && "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_ACTIONS:-}" == true ]]
[[ -z "${RUN_DEBUG:-}${RUNNER_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
root="${RUNNER_TEMP:?}/candidate"
source_dir="$root/source"
test_list="$root/approved-tests.txt"
[[ -d "$root" && ! -L "$root" && -d "$source_dir" && ! -L "$source_dir" ]]
[[ ! -e "$source_dir/.git" && ! -L "$source_dir/.git" ]]
[[ ! -e "$source_dir/node_modules" && ! -L "$source_dir/node_modules" ]]
[[ ! -e "$root/dist" && ! -L "$root/dist" ]]
[[ -d "$source_dir/tests" && ! -L "$source_dir/tests" && -f "$test_list" && ! -L "$test_list" ]]

stage=approved-inputs
cmp -s -- "$test_list" <(LC_ALL=C tr -d '\000' < "$test_list")
node_tests=()
browser_test=
declare -A seen=()
while IFS= read -r path || [[ -n "$path" ]]; do
  if [[ "$path" =~ ^tests/[A-Za-z0-9][A-Za-z0-9._-]*\.test\.js$ ]]; then
    node_tests+=("$path")
  elif [[ "$path" =~ ^tests/[A-Za-z0-9][A-Za-z0-9._-]*\.browser\.mjs$ && -z "$browser_test" ]]; then
    browser_test="$path"
  else
    exit 1
  fi
  [[ -z "${seen[$path]:-}" && -f "$source_dir/$path" && ! -L "$source_dir/$path" ]]
  seen["$path"]=1
done < "$test_list"
[[ "${#node_tests[@]}" -gt 0 && -n "$browser_test" ]]

for path in package.json pnpm-lock.yaml .npmrc; do
  [[ -f "$source_dir/$path" && ! -L "$source_dir/$path" ]]
done
cmp -s -- "$source_dir/.npmrc" <(LC_ALL=C tr -d '\000' < "$source_dir/.npmrc")
declare -A npmrc=()
while IFS= read -r setting || [[ -n "$setting" ]]; do
  case "$setting" in
    shell-emulator=true|shamefully-hoist=true|enable-pre-post-scripts=false|strict-peer-dependencies=false)
      [[ -z "${npmrc[$setting]:-}" ]]
      npmrc["$setting"]=1
      ;;
    *) exit 1 ;;
  esac
done < "$source_dir/.npmrc"
[[ "${#npmrc[@]}" == 4 ]]

work=$(mktemp -d "$root/web-work.XXXXXX")
container="verified-web-${work##*.}"
mkdir -p "$work/tools/node_modules" "$work/project"
cp -- "$source_dir/package.json" "$source_dir/pnpm-lock.yaml" "$source_dir/.npmrc" "$work/project/"

stage=install-tools
printf 'STATUS: %s\n' "$stage" >&3
install_tool() {
  local name="$1" version="$2" expected="$3"
  local archive="$work/tool.tgz" destination="$work/tools/node_modules/$name" actual
  curl --disable --fail --silent --show-error --retry 3 --max-time 90 --proto '=https' \
    "https://registry.npmjs.org/$name/-/$name-$version.tgz" --output "$archive"
  actual=$(openssl dgst -sha512 -binary "$archive" | openssl base64 -A)
  [[ "$actual" == "${expected#sha512-}" ]]
  mkdir -m 0700 "$destination"
  tar -xzf "$archive" --strip-components=1 --no-same-owner --no-same-permissions -C "$destination"
  rm -- "$archive"
}
install_tool pnpm 9.15.9 sha512-aARhQYk8ZvrQHAeSMRKOmvuJ74fiaR1p5NQO7iKJiClf1GghgbrlW1hBjDolO95lpQXsfF+UA+zlzDzTfc8lMQ==
install_tool playwright 1.57.0 sha512-ilYQj1s8sr2ppEJ2YVadYBN0Mb3mdo9J0wQ+UuDhzYqURwSoW4n1Xs5vs7ORwgDGmyEh33tRMeS8KhdkMoLXQw==
install_tool playwright-core 1.57.0 sha512-agTcKlMw/mjBWOnD6kFZttAAGHgi/Nw0CZ2o6JqWSbMlI219lAFLZZCyqByTsvVAJq5XA5H8cA6PrvBRpBWEuQ==

stage=container-image
printf 'STATUS: %s\n' "$stage" >&3
image=mcr.microsoft.com/playwright@sha256:8fb7af3bb488c51364d6554876a8eddf377736608327dbdf4177b4901faf7bc9
timeout --kill-after=10s 6m docker pull --platform linux/amd64 "$image"

run_container() {
  timeout --kill-after=10s 12m docker run --rm --name "$container" --init --pull never \
    --platform linux/amd64 --log-driver none --cap-drop ALL --security-opt=no-new-privileges \
    --read-only --user "$(id -u):$(id -g)" --pids-limit 512 --tmpfs /tmp --shm-size=1g \
    --env HOME=/tmp --env CI=true --env HUSKY=0 --env PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    --env PLAYWRIGHT_MODULE=/tools/node_modules/playwright \
    --mount "type=bind,source=$work/tools,target=/tools,readonly" \
    --workdir /work "$@" 3>&-
}

project_mount="type=bind,source=$work/project,target=/work"
stage=install-dependencies
printf 'STATUS: %s\n' "$stage" >&3
run_container --network bridge --mount "$project_mount" \
  --env npm_config_registry=https://registry.npmjs.org "$image" \
  node /tools/node_modules/pnpm/bin/pnpm.cjs install --frozen-lockfile --ignore-scripts --ignore-pnpmfile \
  --store-dir /tmp/pnpm-store

stage=prepare-offline
printf 'STATUS: %s\n' "$stage" >&3
run_container --network none --mount "$project_mount" \
  --mount "type=bind,source=$source_dir,target=/source,readonly" "$image" cp -a /source/. /work/

# Parse only bounded numeric locations and a closed error kind, never source or free-form text.
run_check() {
  local test_file="$1"
  shift
  local result="$work/check.log"
  if run_container --network none --mount "$project_mount,readonly" "$image" node "$@" "$test_file" >"$result" 2>&1; then
    return 0
  fi
  python3 - "$result" "$test_file" >&3 <<'DIAGNOSTIC'
import re, sys
with open(sys.argv[1], "rb") as log:
    data = log.read(262144)
labels = (b"ERR_ASSERTION", b"ERR_MODULE_NOT_FOUND", b"TypeError", b"ReferenceError", b"SyntaxError",
          b"TimeoutError", b"strict mode violation", b"browserType.launch", b"Target closed", b"ERR_UNKNOWN_FILE_EXTENSION")
kind = next((i for i, label in enumerate(labels, 1) if label in data), 0)
positions = re.findall(re.escape(sys.argv[2].encode()) + rb":([1-9][0-9]{0,5})(?::|\))", data)
print("CHECK_FAILED kind=%d line=%d" % (kind, int(positions[0]) if positions else 0))
DIAGNOSTIC
  return 1
}

stage=node-tests
node_failures=0
for path in "${node_tests[@]}"; do
  test_number=$(( test_number + 1 ))
  printf 'STATUS: %s test=%d\n' "$stage" "$test_number" >&3
  if ! run_check "$path" --test; then
    printf 'RESULT: FAIL stage=node-tests test=%d\n' "$test_number" >&3
    node_failures=$((node_failures + 1))
  fi
done
if (( node_failures )); then stage=node-summary; exit 1; fi

stage=web-build
printf 'STATUS: %s\n' "$stage" >&3
run_container --network none --mount "$project_mount" "$image" \
  node /tools/node_modules/pnpm/bin/pnpm.cjs build

stage=dist-check
printf 'STATUS: %s\n' "$stage" >&3
dist="$work/project/dist"
[[ -d "$dist" && ! -L "$dist" && -f "$dist/index.html" && ! -L "$dist/index.html" ]]
bad_dist_entry=$(find "$dist" \( -name '*.map' -o \( ! -type d ! -type f \) \) -printf x -quit)
[[ -z "$bad_dist_entry" ]]

stage=chromium-tests
test_number=1
printf 'STATUS: %s test=%d\n' "$stage" "$test_number" >&3
run_check "$browser_test"

stage=publish-local
mv -T -- "$dist" "$root/dist"
printf 'RESULT: PASS node-tests=%d chromium-tests=1\n' "${#node_tests[@]}" >&3
