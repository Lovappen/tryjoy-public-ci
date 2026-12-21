#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
shopt -s nullglob

work="$RUNNER_TEMP/mobile-ci"
cd "$work/source"

case "$PLATFORM" in
  android)
    packages=(*/build/app/outputs/apk/Beta/release/app-Beta-release.apk)
    [[ "${#packages[@]}" == 1 && -f "${packages[0]}" ]]
    signer="$(find "${ANDROID_HOME:?}/build-tools" -maxdepth 2 -type f -name apksigner |
      sort -V | tail -n 1)"
    [[ -x "$signer" ]]
    keytool -exportcert -keystore "$ANDROID_KEYSTORE_PATH" \
      -storepass:env ANDROID_KEYSTORE_PASSWORD -alias "${ANDROID_KEY_ALIAS:-meta}" \
      -file "$work/android-signer.der"
    expected="$(shasum -a 256 "$work/android-signer.der" | awk '{print $1}')"
    certs="$("$signer" verify --print-certs "${packages[0]}")"
    actual="$(printf '%s\n' "$certs" | awk '/^Signer #[0-9]+ certificate SHA-256 digest: / {print tolower($NF)}')"
    [[ "$expected" =~ ^[a-f0-9]{64}$ && "$actual" == "$expected" ]]
    ;;
  ios)
    packages=(*/build/Beta-Release/Runner_*_adhoc.ipa)
    [[ "${#packages[@]}" == 1 && -f "${packages[0]}" ]]
    mkdir "$work/verify-ipa"
    unzip -q "${packages[0]}" -d "$work/verify-ipa"
    apps=("$work"/verify-ipa/Payload/*.app)
    [[ "${#apps[@]}" == 1 && -d "${apps[0]}" ]]
    extensions=("${apps[0]}"/PlugIns/*.appex)
    [[ "${#extensions[@]}" == 2 ]]
    codesign --verify --deep --strict "${apps[0]}"

    index=0
    components=()
    for component in "${apps[0]}" "${extensions[@]}"; do
      components+=("$component")
      prefix="$work/verify-ipa/component-$index"
      codesign --verify --strict "$component"
      codesign --display --extract-certificates="$prefix-cert-" "$component"
      security cms -D -i "$component/embedded.mobileprovision" > "$prefix.plist"
      index=$((index + 1))
    done

    python3 - "$work" "${components[@]}" <<'PY'
import plistlib
import sys
from pathlib import Path

work = Path(sys.argv[1])
installed = {}
for entry in (work / "installed-profiles").read_text().splitlines():
    path = Path(entry)
    if path.suffix != ".mobileprovision" or path.stem in installed:
        raise SystemExit("Invalid installed profile manifest")
    installed[path.stem] = path.read_bytes()
if len(installed) != 3:
    raise SystemExit("Expected three installed profiles")

used = set()
for index in range(3):
    prefix = work / "verify-ipa" / f"component-{index}"
    with prefix.with_suffix(".plist").open("rb") as handle:
        profile = plistlib.load(handle)
    leaf = prefix.with_name(prefix.name + "-cert-0").read_bytes()
    uuid = profile["UUID"]
    embedded = Path(sys.argv[index + 2]) / "embedded.mobileprovision"
    if uuid in used or embedded.read_bytes() != installed.get(uuid):
        raise SystemExit("Unexpected embedded profile")
    if leaf not in profile.get("DeveloperCertificates", []):
        raise SystemExit("Signature does not match the embedded profile")
    used.add(uuid)
if used != set(installed):
    raise SystemExit("Embedded profiles differ from the installed set")
PY
    ;;
  *) exit 1 ;;
esac
