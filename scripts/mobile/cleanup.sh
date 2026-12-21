#!/usr/bin/env bash
set -euo pipefail

work="$RUNNER_TEMP/mobile-ci"
cleanup_status=0
if [[ -f "$work/installed-profiles" ]]; then
  while IFS= read -r profile; do
    rm -f "$profile" || cleanup_status=1
  done < "$work/installed-profiles"
fi
if [[ -f "$work/signing.keychain-db" ]]; then
  security delete-keychain "$work/signing.keychain-db" || cleanup_status=1
fi
rm -rf "$work" || cleanup_status=1
exit "$cleanup_status"
