#!/usr/bin/env bash
# Build Ultron.app (menu-bar app + ⌥Space popup) and install it to ~/Applications.
#   macos/build.sh            build + install + launch
#   macos/build.sh --no-open  build + install only
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
APP="${ULTRON_APP_DIR:-$HOME/Applications}/Ultron.app"

swift build -c release --package-path "$HERE/UltronBar"
BIN="$(swift build -c release --package-path "$HERE/UltronBar" --show-bin-path)/UltronBar"

pkill -x UltronBar 2>/dev/null || true
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/UltronBar"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Ultron</string>
  <key>CFBundleDisplayName</key><string>Ultron</string>
  <key>CFBundleIdentifier</key><string>dev.openultron.menubar</string>
  <key>CFBundleExecutable</key><string>UltronBar</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSMicrophoneUsageDescription</key><string>Ultron listens when you press the mic button to talk to it.</string>
  <key>NSAppleEventsUsageDescription</key><string>Ultron controls apps you ask it to (open, quit, media, Finder).</string>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
  <key>UltronRepo</key><string>$REPO</string>
</dict></plist>
PLIST
codesign --force --sign - "$APP" >/dev/null
echo "Installed $APP"
if [[ "${1:-}" != "--no-open" ]]; then open "$APP"; fi
