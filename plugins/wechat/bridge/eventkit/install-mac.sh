#!/bin/bash
set -eu
umask 077
base="$HOME/Library/Application Support/WeChatReminderBridge"
app="$HOME/Applications/WeChat Reminder Bridge.app"
label='local.jiusi.wechat-eventkit'
unit="$HOME/Library/LaunchAgents/$label.plist"
domain="gui/$(id -u)"
test "$(stat -f %Su /dev/console)" = "$(id -un)"
test -s "$base/pair.json"
mkdir -p "$HOME/Applications" "$HOME/Library/LaunchAgents"
if [ -e "$app" ] || [ -e "$unit" ]; then echo 'Existing installation, no overwrite'; exit 2; fi
ditto "$base/build/WeChat Reminder Bridge.app" "$app"
codesign --verify --strict "$app"
plutil -create xml1 "$unit"
plutil -insert Label -string "$label" "$unit"
plutil -insert ProgramArguments -array "$unit"
plutil -insert ProgramArguments.0 -string /usr/bin/open "$unit"
plutil -insert ProgramArguments.1 -string "-g" "$unit"
plutil -insert ProgramArguments.2 -string "$app" "$unit"
plutil -insert RunAtLoad -bool YES "$unit"
plutil -lint "$unit"
launchctl bootstrap "$domain" "$unit"
echo 'Registered login agent'
