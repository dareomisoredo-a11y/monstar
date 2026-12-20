#!/bin/bash
# Build the native Monstar.app bundle (Swift + WKWebView).
# Usage: desktop/build.sh [output app path]
set -euo pipefail

APP="${1:-/Applications/Monstar.app}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT

echo "Compiling Monstar (native macOS app)…"
swiftc -O -swift-version 5 \
  -framework Cocoa -framework WebKit \
  -o "$BUILD_DIR/Monstar" "$SCRIPT_DIR/main.swift"

mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
# Remove stale resources/scripts from earlier builds (e.g. old AppleScript launcher)
rm -rf "$APP/Contents/Resources/Scripts" "$APP/Contents/Resources/applet.icns" "$APP/Contents/Resources/applet.rsrc" "$APP/Contents/_CodeSignature"
rm -f "$APP/Contents/MacOS/applet"
cp "$BUILD_DIR/Monstar" "$APP/Contents/MacOS/Monstar"
cp "$SCRIPT_DIR/Info.plist" "$APP/Contents/Info.plist"
printf 'APPL????' > "$APP/Contents/PkgInfo"
if [ -f "$SCRIPT_DIR/Monstar.icns" ]; then
  cp "$SCRIPT_DIR/Monstar.icns" "$APP/Contents/Resources/Monstar.icns"
fi
chmod +x "$APP/Contents/MacOS/Monstar"

codesign --force --deep --sign - "$APP" >/dev/null
codesign --verify --deep --strict "$APP"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" >/dev/null 2>&1 || true

echo "Built $APP"
