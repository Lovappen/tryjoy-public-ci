#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

verify_script="$(cd "$(dirname "$0")" && pwd)/verify-package.sh"
work="$RUNNER_TEMP/mobile-ci"
cd "$work/source"
export PATH="$HOME/.pub-cache/bin:$PATH"
export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS="$work/askpass"
export GIT_CONFIG_COUNT=3
export GIT_CONFIG_KEY_0=url.https://github.com/.insteadOf GIT_CONFIG_VALUE_0=git@github.com:
export GIT_CONFIG_KEY_1=url.https://github.com/.insteadOf GIT_CONFIG_VALUE_1=git@Lovappen.github.com:
export GIT_CONFIG_KEY_2=url.https://github.com/.insteadOf GIT_CONFIG_VALUE_2=ssh://git@github.com/
export FASTLANE_SKIP_UPDATE_CHECK=1 FASTLANE_OPT_OUT_USAGE=1 CI=true

case "$PLATFORM" in
  ios)
    : "${MATCH_PASSWORD:?}" "${APP_STORE_CN_JSON_B64:?}" "${MATCH_SOURCE_SHA:?}"
    export ASC_KEY_JSON_PATH="$work/asc-key.json"
    printf '%s' "$APP_STORE_CN_JSON_B64" | base64 --decode > "$ASC_KEY_JSON_PATH"
    unset APP_STORE_CN_JSON_B64
    if [[ "$MODE" == prepare ]]; then
      : "${IOS_ADHOC_CERTIFICATE_ID:?}" "${IOS_ADHOC_DEVICE_IDS:?}"
      bundle exec ruby tools/signing/prepare_metafun_adhoc.rb --create "$work/signing-source" "$MATCH_SOURCE_SHA"
      rm "$ASC_KEY_JSON_PATH"
      exit 0
    fi
    bundle exec ruby tools/signing/install_metafun_signing.rb "$work/signing-source" "$MATCH_SOURCE_SHA"
    rm "$ASC_KEY_JSON_PATH"
    unset ASC_KEY_JSON_PATH MATCH_PASSWORD
    bundle exec fastlane ios build_metafun_adhoc
    ;;
  android)
    : "${TFI_JKS_BASE64:?}" "${ANDROID_KEYSTORE_PASSWORD:?}" "${ANDROID_KEY_PASSWORD:?}"
    export ANDROID_KEYSTORE_PATH="$work/android.jks"
    printf '%s' "$TFI_JKS_BASE64" | base64 --decode > "$ANDROID_KEYSTORE_PATH"
    [[ -s "$ANDROID_KEYSTORE_PATH" ]]
    unset TFI_JKS_BASE64
    bundle exec fastlane android build_metafun_beta
    ;;
  *) exit 1 ;;
esac

bash "$verify_script"
