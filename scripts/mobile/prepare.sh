#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

work="$RUNNER_TEMP/mobile-ci"
fetch_commit() {
  local repo="$1" sha="$2" folder="$3"
  [[ "$repo" =~ ^Lovappen/[a-zA-Z0-9_.-]+$ && "$sha" =~ ^[a-f0-9]{40}$ ]]
  mkdir -p "$folder"
  git -C "$folder" init
  git -C "$folder" remote add origin "https://github.com/$repo.git"
  if [[ "$folder" == "$work/source" ]]; then
    # Fastlane derives the build number from the full commit ancestry.
    git -C "$folder" config remote.origin.promisor true
    git -C "$folder" config remote.origin.partialclonefilter blob:none
    git -C "$folder" fetch --filter=blob:none origin "$sha"
  else
    git -C "$folder" fetch --depth=1 origin "$sha"
  fi
  git -C "$folder" checkout --detach FETCH_HEAD
  [[ "$(git -C "$folder" rev-parse HEAD)" == "$sha" ]]
}

download_asset() {
  local repo="$1" asset="$2" digest="$3"
  [[ "$repo" =~ ^Lovappen/[a-zA-Z0-9_.-]+$ && "$digest" =~ ^[a-f0-9]{64}$ ]]
  GH_TOKEN="$SOURCE_TOKEN" gh release download 1.0.0 --repo "$repo" \
    --pattern "$asset" --dir "$work"
  printf '%s  %s\n' "$digest" "$work/$asset" | shasum -a 256 --check
}

export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS="$work/askpass"
case "$1" in
  source)
    : "${SOURCE_TOKEN:?}"
    mkdir -p "$work/source"
    cat > "$work/askpass" <<'ASKPASS'
#!/usr/bin/env bash
case "$1" in
  "Username for 'https://github.com':"*) printf '%s\n' x-access-token ;;
  "Password for 'https://x-access-token@github.com':"*) printf '%s\n' "$SOURCE_TOKEN" ;;
  *) exit 1 ;;
esac
ASKPASS
    chmod 700 "$work/askpass"
    fetch_commit "$SOURCE_REPOSITORY" "$SOURCE_SHA" "$work/source"
    ;;
  signing-source)
    : "${SOURCE_TOKEN:?}"
    fetch_commit "$MATCH_SOURCE_REPOSITORY" "$MATCH_SOURCE_SHA" "$work/signing-source"
    ;;
  dependencies)
    : "${SOURCE_TOKEN:?}"
    cd "$work/source"
    if [[ "$PLATFORM" == android && "${USE_FUNAPP_PREBUILT_UNITY:-}" == 1 ]]; then
      GH_TOKEN="$SOURCE_TOKEN" python3 tools/prepare_domestic_android_unity.py
    else
      asset="unity_workspace_${PLATFORM}.zip"
      download_asset "$UNITY_REPOSITORY" "$asset" "$UNITY_SHA256"
      unzip -qo "$work/$asset"
      rm "$work/$asset"
    fi
    if [[ "$PLATFORM" == ios ]]; then
      [[ -f unity_workspace/ios/artifacts/UnityFramework.podspec ]]
      asset="intiface-central-artifacts-ios.zip"
      download_asset "$INTIFACE_REPOSITORY" "$asset" "$INTIFACE_SHA256"
      unzip -qo "$work/$asset" -d "$work/intiface"
      rm "$work/$asset"
      target="common_lib/binary/intiface-central-artifacts/ios"
      mkdir -p "$target"
      mv "$work/intiface/intiface_engine_flutter_bridge.xcframework" "$work/intiface/intiface.podspec" "$target/"
    else
      [[ -d unity_workspace/android/unityLibrary ]]
      "${ANDROID_HOME:?}/cmdline-tools/latest/bin/sdkmanager" 'platforms;android-36' 'ndk;28.1.13356709'
    fi

    if [[ "${USE_ACTION_FLUTTER:-}" == 1 ]]; then exit 0; fi
    dart pub global activate fvm 3.2.1
    export PATH="$HOME/.pub-cache/bin:$PATH"
    fvm install
    ;;
  gems)
    cd "$work/source"
    bundle install --jobs 4 --retry 3
    ;;
  *) exit 1 ;;
esac
