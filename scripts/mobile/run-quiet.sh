#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
stage="$1"
shift
# Keep private output off the Actions command stream.
if "$@" >/dev/null 2>&1; then
  echo "PASS: $stage"
else
  echo "FAIL: $stage"
  exit 1
fi
