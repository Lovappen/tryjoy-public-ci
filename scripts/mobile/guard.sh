#!/usr/bin/env bash
set +x
set -euo pipefail

if [[ "${GITHUB_REPOSITORY:-}" != Lovappen/tryjoy-public-ci ||
      "${GITHUB_EVENT_NAME:-}" != workflow_dispatch ||
      "${GITHUB_REF:-}" != refs/heads/main ||
      "${IS_FORK:-}" != false ||
      "${RUNNER_ENVIRONMENT:-}" != github-hosted ||
      -n "${RUN_DEBUG:-}${RUNNER_DEBUG:-}${ACTIONS_STEP_DEBUG:-}${ACTIONS_RUNNER_DEBUG:-}" ]]; then
  echo 'FAIL: mobile workflow execution policy'
  exit 1
fi

if [[ ! "${SOURCE_REPOSITORY:-}" =~ ^Lovappen/[a-zA-Z0-9_.-]+$ ||
      ! "${SOURCE_SHA:-}" =~ ^[a-f0-9]{40}$ ||
      "${SOURCE_SHA:-}" != "${APPROVED_SHA:-}" ||
      ! "${PLATFORM:-}" =~ ^(android|ios)$ ||
      ! "${MODE:-}" =~ ^(verify|prepare|sign)$ ||
      ( "$MODE" == prepare && "$PLATFORM" != ios ) ]]; then
  echo 'FAIL: mobile workflow approval or input'
  exit 1
fi

echo 'PASS: mobile workflow guard'
