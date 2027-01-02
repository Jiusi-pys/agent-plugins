#!/bin/bash
# Run as the Mac desktop user after build-mac.sh. Keep the pair, login item and previous signed app.
set -eu
umask 077
cd "$(dirname "$0")"
base="$HOME/Library/Application Support/WeChatReminderBridge"
app="$HOME/Applications/WeChat Reminder Bridge.app"
new="$PWD/WeChat Reminder Bridge.app"
label='local.jiusi.wechat-eventkit'
unit="$HOME/Library/LaunchAgents/$label.plist"
test "$(stat -f %Su /dev/console)" = "$(id -un)"
test -s "$base/pair.json" && test ! -L "$base/pair.json" || exit 1
test -f "$unit"
test -d "$app"
test ! -L "$app"
test "$(plutil -extract Label raw "$unit")" = "$label"
test "$(plutil -extract ProgramArguments.2 raw "$unit")" = "$app"
for bundle in "$new" "$app"; do
  codesign --verify --strict "$bundle"
  test "$(plutil -extract CFBundleIdentifier raw "$bundle/Contents/Info.plist")" = "$label"
done
test "$(plutil -extract CFBundleShortVersionString raw "$new/Contents/Info.plist")" = 0.3.0
stage=$(mktemp -d "$HOME/Applications/.wechat-upgrade.XXXXXX")
trap 'rm -rf "$stage"' EXIT
ditto "$new" "$stage/current.app"
codesign --verify --strict "$stage/current.app"
backup=$(mktemp -d "$base/previous.XXXXXX")
ditto "$app" "$backup/WeChat Reminder Bridge.app"
codesign --verify --strict "$backup/WeChat Reminder Bridge.app"
# Ask only the old copy at the expected path to quit. Never kill unrelated apps.
xcrun swift - "$app" <<'SWIFT'
import AppKit
let app = URL(fileURLWithPath:CommandLine.arguments[1]).standardizedFileURL.path
let previous = NSRunningApplication.runningApplications(withBundleIdentifier:"local.jiusi.wechat-eventkit")
    .filter { $0.bundleURL?.standardizedFileURL.path == app }
for instance in previous { _ = instance.terminate() }
let deadline = Date().addingTimeInterval(8)
while previous.contains(where: { !$0.isTerminated }) && Date() < deadline {
    RunLoop.current.run(until:Date().addingTimeInterval(0.1))
}
if previous.contains(where: { !$0.isTerminated }) { exit(1) }
SWIFT
mv "$app" "$stage/old.app"
if ! mv "$stage/current.app" "$app" || ! codesign --verify --strict "$app" || ! /usr/bin/open -g "$app"; then
  if test -d "$app"; then mv "$app" "$stage/rejected.app"; fi
  mv "$stage/old.app" "$app"
  /usr/bin/open -g "$app"
  exit 1
fi
printf 'Started EventKit 0.3.0. Verify authorization and social_bound. Backup: %s\n' "$backup"
