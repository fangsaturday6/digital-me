#!/bin/zsh
# 编译 me 工作台并装到 ~/Applications/me.app。用法：client/build.sh <用户名>
set -euo pipefail
user="${1:?用法：client/build.sh <用户名>}"
here="${0:A:h}"; root="${here:h}"
port=$(sed -nE 's/^port *= *([0-9]+).*/\1/p' "$root/users/$user/config.toml")
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
app="$tmp/me.app"; mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$tmp/me.iconset"
swiftc -O -o "$app/Contents/MacOS/me" "$here/main.swift"
swiftc -o "$tmp/icon" "$here/icon.swift"; "$tmp/icon" "$tmp/1024.png"
for s in 16 32 128 256 512; do
  sips -z $s $s "$tmp/1024.png" --out "$tmp/me.iconset/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) "$tmp/1024.png" --out "$tmp/me.iconset/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$tmp/me.iconset" -o "$app/Contents/Resources/me.icns"
cat > "$app/Contents/Info.plist" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>me</string><key>CFBundleDisplayName</key><string>me</string>
<key>CFBundleIdentifier</key><string>com.$user.me.client</string><key>CFBundleExecutable</key><string>me</string>
<key>CFBundleIconFile</key><string>me</string><key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.0</string><key>CFBundleVersion</key><string>1</string>
<key>CFBundleDevelopmentRegion</key><string>zh_CN</string>
<key>LSMinimumSystemVersion</key><string>13.0</string><key>NSHighResolutionCapable</key><true/>
<key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
<key>MePort</key><string>${port:-8766}</string><key>MeService</key><string>com.$user.me.serve</string>
</dict></plist>
P
codesign --force -s - "$app" 2>/dev/null
dest="$HOME/Applications/me.app"; mkdir -p "$HOME/Applications"
osascript -e "quit app id \"com.$user.me.client\"" >/dev/null 2>&1 || true
rm -rf "$dest"; cp -R "$app" "$dest"
echo "已装到 $dest"
