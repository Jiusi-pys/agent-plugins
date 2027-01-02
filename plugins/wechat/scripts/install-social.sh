#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
test "$PWD" = "$HOME/projects/beeper-personal"
test -x scripts/run.sh
test -r "$HOME/.local/state/beeper-personal/archive.sqlite3"
grep -Fxq WeChat "$HOME/.config/beeper-personal/networks"
dir="$HOME/.config/systemd/user"
mkdir -p "$dir"
for service in social-console social-tick; do
    cat > "$dir/beeper-personal-$service.service" <<EOF
[Unit]
Description=WeChat $service
After=beeper-personal-sync.service
StartLimitIntervalSec=0

[Service]
ExecStart=%h/projects/beeper-personal/scripts/run.sh $service
Restart=always
RestartSec=10
UMask=0077
NoNewPrivileges=true
LimitCORE=0
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6

[Install]
WantedBy=default.target
EOF
done
systemctl --user daemon-reload
systemctl --user enable --now beeper-personal-social-{console,tick}.service
