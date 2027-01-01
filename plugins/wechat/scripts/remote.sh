#!/usr/bin/env bash
# Separate user service. Never change DNS, public routing, or existing Beeper services.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD/src"
admin=(.venv/bin/python -B -m beeper_personal.remote_admin)
unit=beeper-personal-remote.service
case "${1:-}" in
    install)
        shift
        [[ "$PWD" == "$HOME/projects/beeper-personal" ]] || { echo 'Use ~/projects/beeper-personal' >&2; exit 1; }
        test -x scripts/run.sh
        test -r "$HOME/.beeper/targets/server.json"
        systemctl --user is-active --quiet beeper-profile-server.service
        if ! systemctl --user is-active --quiet "$unit" && [[ -n $(ss -Hlt 'sport = :8001') ]]; then
            echo 'Port 8001 already in use' >&2
            exit 1
        fi
        "${admin[@]}" configure "$@"
        units="$HOME/.config/systemd/user"
        mkdir -p "$units"
        cat > "$units/$unit" <<'UNIT'
[Unit]
Description=Beeper Personal remote MCP OAuth gateway
After=beeper-profile-server.service
Wants=beeper-profile-server.service

[Service]
Type=simple
ExecStart=%h/projects/beeper-personal/scripts/run.sh remote
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
LimitCORE=0
TimeoutStopSec=30

[Install]
WantedBy=default.target
UNIT
        systemctl --user daemon-reload
        systemctl --user enable "$unit"
        systemctl --user restart "$unit"
        for i in {1..30}; do
            if [[ $(curl --noproxy '*' -s -o /dev/null -w "%{http_code}" -H "Host: ${1#https://}" http://127.0.0.1:8001/mcp || true) == 401 ]] &&
                systemctl --user is-active --quiet "$unit"; then
                "${admin[@]}" status
                exit 0
            fi
            sleep 1
        done
        echo 'Remote gateway startup check failed' >&2
        exit 1
        ;;
    pair|status|revoke-all) exec "${admin[@]}" "$@" ;;
    check)
        shift
        exec .venv/bin/python -B scripts/check_remote.py "$@"
        ;;
    funnel)
        # Explicit opt-in only. Do not overwrite existing Serve/Funnel routing.
        systemctl --user is-active --quiet "$unit"
        origin=$(tailscale status --json | python3 -c 'import sys,json; print("https://"+json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
        "${admin[@]}" status | python3 -c 'import sys,json
if json.load(sys.stdin)["resource"] != sys.argv[1] + "/mcp":
    sys.exit("Configured HTTPS origin does not match this Tailscale node")' "$origin"
        tailscale serve status --json | python3 -c 'import sys,json
if json.load(sys.stdin) != {}:
    sys.exit("Existing Serve/Funnel routing found. Check tailscale serve status first.")'
        .venv/bin/python -B scripts/check_remote.py
        echo "Public HTTPS: $origin/mcp -> 127.0.0.1:8001 (OAuth required)"
        exec sudo tailscale funnel --bg --https=443 http://127.0.0.1:8001
        ;;
    disable)
        systemctl --user disable --now "$unit"
        "${admin[@]}" revoke-all
        ;;
    *) echo 'Usage: scripts/remote.sh install https://HOST [read|write] | check [--exercise|--public] | funnel | pair | status | revoke-all | disable' >&2; exit 2 ;;
esac
