#!/bin/bash
# Signs the packaged app with a stable identity so macOS remembers it between builds:
# the keychain's "Always Allow" and the Accessibility / Screen Recording grants then survive rebuilds.
# Uses $SHBEEB_SIGN_IDENTITY if set, otherwise the first "Developer ID Application" or "Apple Development"
# certificate in your keychain that Apple hasn't revoked. Falls back to ad-hoc signing (macOS will ask again
# after every build).
set -euo pipefail
APP="${1:-dist/Shbeeb Wallet-darwin-arm64/Shbeeb Wallet.app}"
[ -d "$APP" ] || { echo "sign-mac: $APP not found" >&2; exit 1; }

ID="${SHBEEB_SIGN_IDENTITY:-}"
if [ -z "$ID" ]; then
  probe=$(mktemp -d)
  trap 'rm -rf "$probe"' EXIT
  for candidate in $(security find-identity -v -p codesigning 2>/dev/null \
      | grep -E '"(Developer ID Application|Apple Development):' | sort -t'"' -k2 | awk '{print $2}'); do
    # A revoked certificate still shows as "valid" in the keychain; Gatekeeper reports CERT_REVOKED.
    cp /usr/bin/true "$probe/t" && codesign --force --sign "$candidate" --timestamp=none "$probe/t" 2>/dev/null || continue
    verdict=$(spctl -a -t exec -vv "$probe/t" 2>&1 || true)
    if [[ "$verdict" != *REVOKED* ]]; then ID="$candidate"; break; fi
  done
fi
if [ -z "$ID" ]; then
  echo "sign-mac: no signing certificate found; using ad-hoc signing (macOS will re-ask for permissions after each build)" >&2
  ID="-"
fi

xattr -cr "$APP"
# Sign inside-out: libraries, then frameworks and helper apps, then the app itself.
find "$APP/Contents" -type f \( -name "*.dylib" -o -name "*.node" \) -print0 |
  while IFS= read -r -d '' item; do codesign --force --sign "$ID" --timestamp=none "$item" >/dev/null; done
find "$APP/Contents/Frameworks" -maxdepth 1 \( -name "*.framework" -o -name "*.app" \) -print0 2>/dev/null |
  while IFS= read -r -d '' item; do codesign --force --sign "$ID" --timestamp=none "$item" >/dev/null; done
codesign --force --sign "$ID" --timestamp=none "$APP"
codesign --verify --deep --strict "$APP"
echo "sign-mac: signed with $( [ "$ID" = "-" ] && echo ad-hoc || codesign -dvv "$APP" 2>&1 | grep -m1 '^Authority=' | cut -d= -f2 )"
