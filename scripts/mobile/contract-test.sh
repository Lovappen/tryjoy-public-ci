#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
for script in ./*.sh; do
  bash -n "$script"
done

export GITHUB_REPOSITORY=Lovappen/tryjoy-public-ci GITHUB_EVENT_NAME=workflow_dispatch
export GITHUB_REF=refs/heads/main IS_FORK=false RUNNER_ENVIRONMENT=github-hosted
export SOURCE_REPOSITORY=Lovappen/synthetic-fixture PLATFORM=android MODE=verify
export SOURCE_SHA=1111111111111111111111111111111111111111
export APPROVED_SHA="$SOURCE_SHA"

bash guard.sh
PLATFORM=ios MODE=sign bash guard.sh
PLATFORM=ios MODE=prepare bash guard.sh

reject() {
  if "$@" >/dev/null 2>&1; then
    echo 'FAIL: rejected state was admitted'
    exit 1
  fi
}

reject env APPROVED_SHA= bash guard.sh
reject env SOURCE_SHA=main bash guard.sh
reject env SOURCE_SHA=2222222222222222222222222222222222222222 bash guard.sh
reject env SOURCE_REPOSITORY=another-owner/synthetic-fixture bash guard.sh
reject env GITHUB_REF=refs/heads/other bash guard.sh
reject env GITHUB_EVENT_NAME=push bash guard.sh
reject env IS_FORK=true bash guard.sh
reject env RUNNER_ENVIRONMENT=self-hosted bash guard.sh
reject env RUN_DEBUG=1 bash guard.sh
reject env PLATFORM=unknown bash guard.sh
reject env MODE=unknown bash guard.sh
reject env PLATFORM=android MODE=prepare bash guard.sh

(
  xcodebuild() {
    [[ "$*" == '-version' ]]
    printf 'Xcode %s\nBuild version synthetic\n' "$TEST_XCODE"
  }
  xcrun() {
    [[ "$*" == '--sdk iphoneos --show-sdk-version' ]]
    printf '%s\n' "$TEST_IOS_SDK"
  }
  export -f xcodebuild xcrun
  TEST_XCODE=27.2 TEST_IOS_SDK=27.2 bash check-ios-toolchain.sh
  reject env TEST_XCODE=26.5 TEST_IOS_SDK=27.2 bash check-ios-toolchain.sh
  reject env TEST_XCODE=27.2 TEST_IOS_SDK=26.5 bash check-ios-toolchain.sh
  reject env TEST_XCODE=27.2 TEST_IOS_SDK=unknown bash check-ios-toolchain.sh
)

fixture='synthetic private process output'
[[ "$(bash run-quiet.sh fixture printf '%s\n' "$fixture")" == 'PASS: fixture' ]]
if output="$(bash run-quiet.sh fixture bash -c 'printf "%s\n" "$1" >&2; exit 1' bash "$fixture")"; then
  exit 1
fi
[[ "$output" == 'FAIL: fixture' ]]
echo 'PASS: mobile workflow synthetic contracts'
