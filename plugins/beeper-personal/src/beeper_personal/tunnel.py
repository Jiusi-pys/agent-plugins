"""Supervise one private OpenAI MCP tunnel, never a public HTTP listener."""

import argparse
import getpass
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import time
import warnings
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

import httpx

VERSION = "v0.0.23"
ARCHIVE = f"tunnel-client-runtime-{VERSION}-linux-amd64.zip"
DIGEST = "0283587a666e73943e6c1ecfc650e8b63eafa57aa1bd5a87aa6623d531bc8cbd"
NAME = "tunnel-client-runtime"
HOME = Path.home()
PROJECT = HOME / "projects/beeper-personal"
CACHE = HOME / ".cache/beeper-personal/tunnel"
BIN = HOME / ".local/share/beeper-personal" / VERSION / NAME
CONFIG = HOME / ".config/beeper-personal/tunnel"
SERVICE = "beeper-personal-tunnel.service"
UNIT = HOME / ".config/systemd/user" / SERVICE
KEY = CONFIG / "runtime.key"
SETTINGS = CONFIG / "profile.yaml"
SOCKET = CONFIG / "health.sock"


def put(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        os.fchmod(f.fileno(), mode)
    os.replace(f.name, path)


def profile(tunnel_id, role):
    if not re.fullmatch(r"tunnel_[a-zA-Z0-9_-]{8,128}", tunnel_id):
        raise ValueError("Invalid tunnel ID")
    mode = {"read": "stdio", "write": "stdio-write"}[role]
    return {
        "config_version": 1,
        "control_plane": {
            "base_url": "https://api.openai.com",
            "tunnel_id": tunnel_id,
            "api_key": "file:" + str(KEY),
        },
        "mcp": {
            "commands": [{"channel": "main", "command": f"{PROJECT}/scripts/run.sh {mode}"}],
            "stdio_send_initialized_notification": True,
            "stdio_failure_policy": "exit",
        },
        "log": {"level": "warn", "format": "json"},
        "health": {"unix_socket": str(SOCKET)},
        "admin_ui": {"enabled": False},
        "tracing": {"enabled": False},
    }


def system(*args, check=True):
    return subprocess.run(["systemctl", "--user", *args], check=check).returncode


def install():
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise SystemExit("Requires Linux x86_64")
    if not os.access(PROJECT / "scripts/run.sh", os.X_OK):
        raise SystemExit("Install Beeper Personal in ~/projects/beeper-personal first")
    CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
    CONFIG.chmod(0o700)
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = CACHE / ARCHIVE
    if not archive.exists():
        url = f"https://github.com/openai/tunnel-client/releases/download/{VERSION}/{ARCHIVE}"
        data = subprocess.check_output(["curl", "--proto", "=https", "-fsSL", "--retry", "2", url])
        if hashlib.sha256(data).hexdigest() != DIGEST:
            raise SystemExit("Invalid download checksum")
        put(archive, data)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != DIGEST:
        raise SystemExit("Invalid cached runtime checksum")
    with ZipFile(archive) as z:
        put(BIN, z.read(NAME), 0o700)
        for doc in ("LICENSE", "NOTICE", ARCHIVE.replace(".zip", "-licenses.txt")):
            put(BIN.parent / doc, z.read(doc))
    subprocess.run([BIN, "--version"], check=True)
    # Clean environment prevents inherited API keys, tracing or endpoint overrides.
    unit = f"""[Unit]
Description=Beeper Personal private ChatGPT tunnel
After=beeper-profile-server.service
Wants=beeper-profile-server.service
ConditionPathExists={KEY}
ConditionPathExists={SETTINGS}

[Service]
Type=simple
WorkingDirectory={PROJECT}
ExecStart=/usr/bin/env -i HOME=%h PATH=/usr/bin:/bin LANG=C.UTF-8 {BIN} run --config {SETTINGS}
UMask=0077
NoNewPrivileges=true
LimitCORE=0
Restart=always
RestartSec=10
TimeoutStopSec=30
KillMode=control-group

[Install]
WantedBy=default.target
"""
    put(UNIT, unit.encode())
    system("daemon-reload")
    print("Runtime installed. Use connect in an interactive terminal to activate it.")


def summarize(control, mcp):
    details = control.get("details", {})
    child = mcp.get("details", {})
    tools = child.get("tools_list", {})
    return {
        "poll_ok": bool(
            control.get("status") == "ok"
            and details.get("last_success")
            and not details.get("consecutive_failures")
        ),
        "http_status": details.get("http_status"),
        "last_success": details.get("last_success"),
        "child_running": child.get("child_state") == "running",
        "initialized": child.get("initialize", {}).get("ok", False),
        "tools": tools.get("retained_count") if tools.get("ok") else None,
        "can_confirm": bool(tools.get("ok") and "confirm_message" in tools.get("tool_names", [])),
    }


def status():
    try:
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=str(SOCKET)),
            timeout=2,
            base_url="http://localhost",
            trust_env=False,
        ) as client:
            control = client.get("/health/control-plane").raise_for_status().json()
            mcp = client.get("/health/mcp").raise_for_status().json()
        return summarize(control, mcp)
    except (httpx.HTTPError, ValueError):
        return {"poll_ok": False, "child_running": False}


def connect(role, tunnel_id=None):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit("Use an interactive SSH terminal (ssh -t)")
    if not BIN.exists() or not UNIT.exists():
        raise SystemExit("Run install first")
    print("仅使用自己独享的个人组织和 ChatGPT 工作区。具备隧道使用权限的调用方可访问相同的工具。")
    print(f"权限 {'读写（包含发送和改期）' if role == 'write' else '只读'}，密钥保存到 {KEY}（600）。")
    print("仅接受 Tunnels Read + Use 的受限运行密钥，不要输入管理员密钥。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        if tunnel_id:
            print(f"预填 Tunnel ID 尾号 …{tunnel_id[-6:]}，请核对。")
        else:
            tunnel_id = getpass.getpass("Tunnel ID（输入隐藏）: ").strip()
        config = profile(tunnel_id, role)
        key = getpass.getpass("Runtime key（输入隐藏）: ").strip()
    if (
        len(key) < 24
        or not key.isascii()
        or not key.isprintable()
        or " " in key
        or key.startswith("sk-admin")
    ):
        raise SystemExit("Invalid runtime key")
    if input("确认仅本人有权使用该隧道，并保存凭据启动服务？输入 YES 继续: ").strip() != "YES":
        raise SystemExit("Cancelled, credentials unchanged")
    system("stop", SERVICE)
    put(KEY, key.encode())
    put(SETTINGS, json.dumps(config, indent=2).encode())
    system("enable", "--now", SERVICE)
    for _ in range(48):
        time.sleep(1)
        result = status()
        if result["poll_ok"] and result["child_running"]:
            print("隧道已成功轮询，等待 ChatGPT 发现工具。")
            return
        if result.get("http_status") in (401, 403, 404):
            system("disable", "--now", SERVICE)
            raise SystemExit("OpenAI rejected the tunnel or the key. Check membership and permissions.")
    raise SystemExit("No successful poll yet. Inspect status before using ChatGPT.")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    for command in ("install", "status", "disable"):
        commands.add_parser(command)
    connect_parser = commands.add_parser("connect")
    connect_parser.add_argument("role", choices=("read", "write"))
    connect_parser.add_argument("--tunnel-id", help="Preselect a non-secret tunnel ID")
    args = parser.parse_args()
    if args.action == "install":
        install()
    elif args.action == "connect":
        connect(args.role, args.tunnel_id)
    elif args.action == "status":
        print(json.dumps(status()))
    elif args.action == "disable":
        system("disable", "--now", SERVICE)


if __name__ == "__main__":
    main()
