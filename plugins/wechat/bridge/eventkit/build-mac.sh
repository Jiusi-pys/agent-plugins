#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")"
app="WeChat Reminder Bridge.app"
mkdir -p "$app/Contents/MacOS"
cp Info.plist "$app/Contents/"
plutil -lint "$app/Contents/Info.plist"
xcrun swiftc -swift-version 5 -target "$(uname -m)-apple-macosx14.0" -framework EventKit -framework AppKit Bridge.swift -o "$app/Contents/MacOS/WeChatReminderBridge"
codesign --force --sign - "$app"
codesign --verify --strict "$app"
echo 'EventKit bridge compiled and signed'
