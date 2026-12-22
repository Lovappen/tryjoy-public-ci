#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
work="$RUNNER_TEMP/mobile-ci"
cd "$work/source"
case "$1" in
  inputs)
    gh release download mobile-online-deps-3289 --repo "$SOURCE_REPOSITORY" -p pinned.tar.gz -D "$work"
    (cd "$work" && shasum -a 256 -c source/tools/online/deps.sha256)
    mkdir .online-deps
    tar -xzf "$work/pinned.tar.gz" -C .online-deps
    ;;
  profiles)
    bundle exec ruby tools/online/install.rb "$work/signing-source" "$MATCH_SOURCE_SHA"
    ;;
  build)
    mkdir "$work/delivery"
    printf '%s' "${RECIPIENT:?}" | base64 --decode > "$work/cert.pem"
    seal() {
      openssl cms -encrypt -binary -aes-256-cbc -outform DER -in "$1" -out "$work/$2.tmp" "$work/cert.pem"
      mv "$work/$2.tmp" "$work/delivery/$2.cms"
    }
    if [[ "$PLATFORM" == android ]]; then
      printf '%s' "${TFI_JKS_BASE64:?}" | base64 --decode > meta.jks
      unset TFI_JKS_BASE64
      ext=apk
    else
      ext=ipa
    fi
    if ! bash tools/online/build.sh > "$work/build.log" 2>&1; then
      tail -n 350 "$work/build.log" > "$work/tail.log"
      seal "$work/tail.log" diagnostic
      echo 'FAIL: platform build'
      exit 1
    fi
    test -s "$work/app.$ext"
    shasum -a 256 "$work/app.$ext" | cut -d' ' -f1
    seal "$work/app.$ext" package
    ;;
  *) exit 1 ;;
esac
