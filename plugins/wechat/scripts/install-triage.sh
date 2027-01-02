#!/bin/bash
# Explicit opt-in to classifying new private messages with the social profile.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
test "$PWD" = "$HOME/projects/beeper-personal"
test -x scripts/run.sh
test -r "$HOME/.local/state/beeper-personal/archive.sqlite3"
grep -Fxq WeChat "$HOME/.config/beeper-personal/networks"
dir="$HOME/.config/systemd/user"
p="$HOME/.hermes/profiles/social/scripts"
test -r "$p/social_analyze.py"
test -r "$p/social_extract.py"
test -r "$p/social_plan.py"
env -i HOME="$HOME" LANG=C.UTF-8 PATH=/usr/local/bin:/usr/bin:/bin SOCIAL_REPORT_ENABLED=1 /usr/bin/python3 -IB "$p/social_report.py" --health
mkdir -p "$dir"
cat >"$dir/beeper-personal-social-triage.service" <<EOF
[Unit]
Description=WeChat private message analysis and selective Telegram reports for social
After=beeper-personal-sync.service
StartLimitIntervalSec=0

[Service]
ExecStart=%h/projects/beeper-personal/scripts/run.sh social-triage
Restart=always
RestartSec=5
UMask=0077
NoNewPrivileges=true
LimitCORE=0
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
KillMode=control-group
TimeoutStopSec=15

[Install]
WantedBy=default.target
EOF
sed -e 's/social-triage/social-context/g' -e 's/^Description=.*/Description=WeChat conversation analysis and local simulation/' \
  "$dir/beeper-personal-social-triage.service" > "$dir/beeper-personal-social-context.service"
sed -e 's/social-triage/social-digest/g' -e 's/^Description=.*/Description=Social evening report and owner feedback/' \
  "$dir/beeper-personal-social-triage.service" > "$dir/beeper-personal-social-digest.service"
systemctl --user daemon-reload
systemctl --user enable beeper-personal-social-{triage,context,digest}.service
scripts/run.sh social-enable
systemctl --user restart beeper-personal-social-{triage,context,digest}.service
