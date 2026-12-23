#!/usr/bin/env bash
set +x
set -Eeuo pipefail
exec 3>&1
exec >/dev/null 2>&1

stage=guard
work=
test_number=0
cleanup() {
  local status=$?
  trap - EXIT
  if [[ -n "$work" ]]; then
    rm -rf -- "$work" 3>&-
  fi
  if (( status != 0 )); then
    if [[ "$stage" == node-tests ]]; then
      printf 'RESULT: FAIL stage=node-tests test=%d\n' "$test_number" >&3
    else
      printf 'RESULT: FAIL stage=%s\n' "$stage" >&3
    fi
  fi
  exit "$status"
}
trap cleanup EXIT

[[ "$#" == 2 && "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_ACTIONS:-}" == true ]]
[[ -z "${RUN_DEBUG:-}${RUNNER_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]
source_dir=$(cd -- "$1" && pwd -P)
mkdir -p -- "$2"
tool_dir=$(cd -- "$2" && pwd -P)
umask 077
work=$(mktemp -d "$tool_dir/verified-web-dist.XXXXXX")
mkdir -p "$work/tmp" "$work/tools"
mkdir -p "$work/home"
touch "$work/npmrc" "$work/global-npmrc"
cd -- "$source_dir"
[[ -f package.json && -f pnpm-lock.yaml && ! -L dist ]]

# Keep subprocess output and credentials out of the public job log and subprocess environment.
run_clean() {
  env -i PATH="$work/tools/node_modules/.bin:$PATH" HOME="$work/home" LANG=C.UTF-8 CI=true HUSKY=0 \
    TMPDIR="$work/tmp" npm_config_cache="$work/npm-cache" \
    npm_config_userconfig="$work/npmrc" npm_config_globalconfig="$work/global-npmrc" \
    PLAYWRIGHT_BROWSERS_PATH="$work/playwright-browsers" \
    PLAYWRIGHT_MODULE="$work/tools/node_modules/playwright" \
    "$@" 3>&-
}

stage=install-tools
printf 'STATUS: install-tools\n' >&3
run_clean npm install --prefix "$work/tools" --no-save --no-audit --no-fund \
  pnpm@9.15.9 playwright@1.57.0

stage=install-dependencies
printf 'STATUS: install-dependencies\n' >&3
run_clean pnpm install --frozen-lockfile --store-dir "$work/pnpm-store"

stage=node-tests
printf 'STATUS: node-tests\n' >&3
tests=(
  tests/vipGrantReclaim.test.js
  tests/userDlcGrantManualBatch.test.js
  tests/userDlcGrantPages.test.js
  tests/userDlcGrantMenuConfig.test.js
  tests/userDlcGrantUtils.test.js
  tests/userDlcGrantApiConfig.test.js
  tests/benefitGrant.test.js
  tests/refundRequestMerchantOrder.test.js
)
for test_path in "${tests[@]}"; do
  test_number=$((test_number + 1))
  run_clean node --test "$test_path"
done
printf 'STATUS: node-tests passed=%d\n' "$test_number" >&3

stage=web-build
printf 'STATUS: web-build\n' >&3
run_clean pnpm build

stage=dist-clean
printf 'STATUS: dist-clean\n' >&3
[[ -d dist && ! -L dist && -f dist/index.html ]]
find dist -type f -name '*.map' -delete
[[ -z "$(find dist -type l -print -quit)" ]]

stage=chromium-install
printf 'STATUS: chromium-install\n' >&3
run_clean playwright install --with-deps --only-shell chromium

stage=chromium-tests
printf 'STATUS: chromium-tests\n' >&3
run_clean node tests/vipGrantReclaim.browser.mjs
printf 'RESULT: PASS node-tests=%d chromium-tests=1\n' "$test_number" >&3
