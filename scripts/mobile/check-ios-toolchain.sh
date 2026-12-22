#!/usr/bin/env bash
set -euo pipefail

xcode_output="$(xcodebuild -version)"
xcode_version="${xcode_output%%$'\n'*}"
xcode_version="${xcode_version#Xcode }"
sdk_version="$(xcrun --sdk iphoneos --show-sdk-version)"

require_version_27() {
  local component="$1" version="$2"
  if [[ ! "$version" =~ ^([1-9][0-9]*)(\.[0-9]+)*$ ]] || (( BASH_REMATCH[1] < 27 )); then
    echo "::error::$component 27 or later is required (found: $version)"
    exit 1
  fi
}

require_version_27 Xcode "$xcode_version"
require_version_27 'iPhoneOS SDK' "$sdk_version"
printf 'Xcode %s, iPhoneOS SDK %s\n' "$xcode_version" "$sdk_version"
