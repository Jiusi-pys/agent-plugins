#!/usr/bin/env bash
# Ubuntu per-user install. Keeps Beeper's existing login and service untouched.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ "$PWD" == "$HOME/projects/beeper-personal" ]] || { echo 'Use ~/projects/beeper-personal' >&2; exit 1; }
test -r "$HOME/.beeper/targets/server.json"
systemctl --user is-active --quiet beeper-profile-server.service
if ! systemctl --user is-active --quiet beeper-personal-http.service && [[ -n $(ss -Hlt 'sport = :8000') ]]; then
    echo 'Port 8000 already in use' >&2
    exit 1
fi
uvbin=$HOME/.local/share/beeper-personal/uv-env/bin/uv
if command -v uv >/dev/null; then
    uvbin=$(command -v uv)
elif [[ ! -x "$uvbin" ]]; then
    python3 -m venv "$(dirname "$(dirname "$uvbin")")"
    "$(dirname "$uvbin")/python" -m pip install 'uv==0.11.19'
fi
"$uvbin" sync --locked --no-dev --python /usr/bin/python3
chmod 700 scripts/run.sh
config=$HOME/.config/beeper-personal
units=$HOME/.config/systemd/user
mkdir -p "$config" "$units" "$HOME/.local/state/beeper-personal"
chmod 700 "$config" "$HOME/.local/state/beeper-personal"
for name in read write; do
    path="$config/$name.token"
    if [[ ! -e "$path" ]]; then
        (set -C; python3 -c 'import secrets; print(secrets.token_urlsafe(40))' > "$path")
    fi
    chmod 600 "$path"
done
if [[ ! -e "$config/networks" ]]; then
    printf '%s\n' WeChat Telegram > "$config/networks"
fi
archive="$HOME/.local/state/beeper-personal/archive.sqlite3"
if [[ -e "$archive" ]]; then
    .venv/bin/python - "$archive" <<'PYTHON'
import sqlite3, sys
with sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True) as db:
    if db.execute("PRAGMA user_version").fetchone()[0] != 2:
        sys.exit("Stop archive writers and run .venv/bin/python scripts/migrate_archive.py --offline first")
PYTHON
fi
if [[ -e "$units/beeper-personal-wechat-listener.service" ]]; then
    systemctl --user disable --now beeper-personal-wechat-listener.service
fi
for mode in worker sync http; do
    cat > "$units/beeper-personal-$mode.service" <<EOF
[Unit]
Description=Beeper Personal $mode
After=beeper-profile-server.service
Wants=beeper-profile-server.service

[Service]
Type=simple
ExecStart=%h/projects/beeper-personal/scripts/run.sh $mode
Restart=always
RestartSec=5
UMask=0077
NoNewPrivileges=true
LimitCORE=0
TimeoutStopSec=30

[Install]
WantedBy=default.target
EOF
done
cat > "$units/beeper-personal-backup.service" <<'EOF'
[Unit]
Description=Sync and verify the weekly Beeper chat archive backup
After=beeper-profile-server.service beeper-personal-sync.service
Wants=beeper-profile-server.service

[Service]
Type=oneshot
ExecStart=%h/projects/beeper-personal/scripts/run.sh archive-backup
Restart=on-failure
RestartSec=15min
TimeoutStartSec=infinity
UMask=0077
NoNewPrivileges=true
LimitCORE=0
EOF
cat > "$units/beeper-personal-backup.timer" <<'EOF'
[Unit]
Description=Back up the Beeper chat archive each Monday

[Timer]
OnCalendar=Mon *-*-* 03:00:00 Asia/Shanghai
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable beeper-personal-{worker,sync,http}.service
systemctl --user restart beeper-personal-sync.service
systemctl --user restart beeper-personal-worker.service
systemctl --user restart beeper-personal-http.service
if systemctl --user is-active --quiet beeper-personal-remote.service; then
    systemctl --user try-restart beeper-personal-remote.service
fi
if systemctl --user is-active --quiet beeper-personal-tunnel.service; then
    systemctl --user try-restart beeper-personal-tunnel.service
fi
for i in {1..30}; do
    if [[ $(curl --noproxy '*' -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8000/mcp || true) == 401 ]] &&
       systemctl --user is-active --quiet beeper-personal-worker.service &&
       systemctl --user is-active --quiet beeper-personal-sync.service; then
        .venv/bin/python scripts/check_mcp.py && systemctl --user enable --now beeper-personal-backup.timer && bash scripts/install-dashboard.sh && exit 0
    fi
    sleep 1
done
echo 'MCP startup check failed' >&2
exit 1
