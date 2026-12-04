#!/bin/zsh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_PATH="$ROOT_DIR/iCloud Downloader.app"
CONTENTS="$APP_PATH/Contents"
RES_DIR="$CONTENTS/Resources"
PY_BIN="/opt/homebrew/opt/icloudpd/libexec/bin/python"

if [[ ! -x "$PY_BIN" ]]; then
  echo "Error: Expected icloudpd Python runtime at $PY_BIN" >&2
  exit 1
fi

rm -rf "$APP_PATH" "$ROOT_DIR/iCloud Vault.app"

# Compile a genuine Mach-O stay-open macOS Cocoa applet bundle
/usr/bin/osacompile -l JavaScript -s -o "$APP_PATH" "$ROOT_DIR/src/native/app_window.js"

# Bundle backend, native sources, and frontend UI into Resources/src
mkdir -p "$RES_DIR/src"
cp -R "$ROOT_DIR/src/backend" "$RES_DIR/src/"
cp -R "$ROOT_DIR/src/native" "$RES_DIR/src/"
cp -R "$ROOT_DIR/src/ui" "$RES_DIR/src/"
find "$RES_DIR/src" -name "__pycache__" -type d -exec rm -rf {} +

# Generate macOS AppIcon.icns and replace default applet.icns
"$PY_BIN" "$ROOT_DIR/src/native/make_icon.py" "$RES_DIR/AppIcon.icns"
cp "$RES_DIR/AppIcon.icns" "$RES_DIR/applet.icns"

VERSION_STR="$(tr -d '[:space:]' < "$ROOT_DIR/VERSION" 2>/dev/null || echo "1.1.0")"

# Update Info.plist cleanly while preserving applet executable & stay-open flags
"$PY_BIN" - "$CONTENTS/Info.plist" "$VERSION_STR" << 'PYEDIT'
import plistlib
import sys
from pathlib import Path

plist_path = Path(sys.argv[1])
version_str = sys.argv[2]
data = plistlib.loads(plist_path.read_bytes())
data["CFBundleIdentifier"] = "com.local.iclouddownloader"
data["CFBundleName"] = "iCloud Downloader"
data["CFBundleDisplayName"] = "iCloud Downloader"
data["CFBundleIconFile"] = "AppIcon"
data["CFBundleShortVersionString"] = version_str
data["CFBundleVersion"] = "2"
data["LSMinimumSystemVersion"] = "13.0"
data["NSHighResolutionCapable"] = True
data["OSAAppletShowStartupScreen"] = False
data["OSAAppletStayOpen"] = True
data["NSAppTransportSecurity"] = {"NSAllowsLocalNetworking": True}
plist_path.write_bytes(plistlib.dumps(data))
PYEDIT

# Re-sign bundle ad-hoc so macOS Gatekeeper / LaunchServices validates modified Info.plist & Resources
/usr/bin/codesign --force --deep --sign - "$APP_PATH"
echo "Built $APP_PATH successfully."
