#!/usr/bin/env bash
# Run after schema migration, never open the dashboard on a public interface.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ "$PWD" == "$HOME/projects/beeper-personal" ]] || exit 1
if ! grep -Fxq WeChat "$HOME/.config/beeper-personal/networks"; then
    echo "WeChat not enabled, skipping local dashboard"
    exit 0
fi
if ! systemctl --user is-active --quiet beeper-personal-dashboard.service && [[ -n $(ss -Hlt 'sport = :8765') ]]; then
    echo 'Port 8765 already in use' >&2
    exit 1
fi
units="$HOME/.config/systemd/user"
cat > "$units/beeper-personal-dashboard.service" <<'EOF'
[Unit]
Description=WeChat local follow-up dashboard (simulation only)
After=beeper-personal-sync.service
Wants=beeper-personal-sync.service

[Service]
Type=exec
ExecStart=%h/projects/beeper-personal/scripts/run.sh dashboard
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
LimitCORE=0
RestrictAddressFamilies=AF_UNIX AF_INET
IPAddressDeny=any
IPAddressAllow=localhost

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable beeper-personal-dashboard.service
systemctl --user restart beeper-personal-dashboard.service
for i in {1..30}; do
    if curl --noproxy '*' -fsS -o /dev/null 'http://127.0.0.1:8765/api/state' 2>/dev/null; then
        echo 'Dashboard ready at http://127.0.0.1:8765/'
        exit 0
    fi
    sleep 1
done
echo 'Dashboard failed startup check' >&2
exit 1
