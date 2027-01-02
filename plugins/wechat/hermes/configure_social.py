"""Upgrade this installation's existing dedicated social profile without replacing sessions."""

import hashlib
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

TOOLS = [
    "archive_status",
    "list_archived_chats",
    "get_archived_messages",
    "search_archived_messages",
    "list_wechat_followups",
    "get_wechat_followup",
    "list_wechat_contacts",
    "get_wechat_contact",
    "list_wechat_rules",
    "list_wechat_sources",
    "manage_wechat_contact",
    "manage_wechat_followup",
]


def write(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    os.chmod(tmp.name, mode)
    os.replace(tmp.name, path)


def main():
    os.umask(0o077)
    here = Path(__file__).resolve().parent
    home = Path.home()
    p = home / ".hermes/profiles/social"
    live = home / "projects/beeper-personal"
    if p.resolve() != p or not (p / "config.yaml").is_file() or not (live / "scripts/run.sh").is_file():
        raise SystemExit("先部署微信服务并创建独立的 Hermes social 身份。")
    settings = yaml.safe_load((p / "config.yaml").read_text())
    servers = settings.setdefault("mcp_servers", {})
    if set(servers) - {"wechat", "socialops"}:
        raise SystemExit("social 还配置了其他服务，请先核对工具权限。")

    def local(cmd, args, tools):
        return {
            "command": str(cmd),
            "args": list(map(str, args)),
            "tools": {"include": tools, "resources": False, "prompts": False},
            "sampling": {"enabled": False},
            "elicitation": {"enabled": False},
        }

    # Native entries shadow a same-name portable server, even across package upgrades.
    installed = p / "plugins/wechat"
    plugins = settings.setdefault("plugins", {})
    if "wechat" not in plugins.get("enabled", []) or "wechat" in plugins.get("disabled", []):
        raise SystemExit("请先安装并启用 social 专用 wechat 插件。")
    for filename in ("plugin.json", "mcp.json"):
        if (installed / filename).read_bytes() != (here / "wechat" / filename).read_bytes():
            raise SystemExit("已安装的清单与社交管家专用包不匹配。")
    servers.pop("wechat", None)
    plugins.setdefault("mcp_tools", {})["wechat"] = {"include": TOOLS, "enabled": True}
    servers["socialops"] = local(
        live / ".venv/bin/python",
        ["-I", "-B", p / "scripts/social_ops.py"],
        [
            "social_health",
            "social_handbook",
            "social_capabilities",
            "social_decisions",
            "social_request",
            "social_receipt",
        ],
    )
    # A tools-only change does not restart the existing stdio process on a live gateway.
    servers["socialops"]["env"] = {
        "SOCIAL_OPS_REVISION": hashlib.sha256((here / "profile/social_ops.py").read_bytes()).hexdigest()[
            :16
        ]
    }
    for platform in ("cli", "local", "api_server", "telegram"):
        settings.setdefault("platform_toolsets", {})[platform] = [
            "clarify",
            "mcp-wechat",
            "mcp-socialops",
        ]
    settings.setdefault("model", {})["default"] = "gpt-6-luna"
    agent = settings.setdefault("agent", {})
    agent["reasoning_effort"] = "high"
    disabled = set(agent.get("disabled_toolsets", []))
    disabled.update(
        (
            "terminal",
            "file",
            "code_execution",
            "delegation",
            "cronjob",
            "browser",
            "computer_use",
            "a2a",
            "web",
            "memory",
            "session_search",
            "messaging",
            "skills",
            "connections",
            "mobile_device",
            "kanban",
            "image_gen",
            "tts",
            "vision",
        )
    )
    agent["disabled_toolsets"] = sorted(disabled)
    settings.setdefault("terminal", {})["cwd"] = str(p / "workspace")
    changes = {
        p / "config.yaml": yaml.safe_dump(settings, allow_unicode=True, sort_keys=False).encode(),
        p / "SOUL.md": (here / "profile/SOUL.md").read_bytes(),
        p / "workspace/AGENTS.md": (here / "profile/AGENTS.md").read_bytes(),
        p / "scripts/social_report.py": (here / "profile/social_report.py").read_bytes(),
        p / "scripts/social_analyze.py": (here / "profile/social_analyze.py").read_bytes(),
        p / "scripts/social_plan.py": (here / "profile/social_plan.py").read_bytes(),
        p / "scripts/social_evening.py": (here / "profile/social_evening.py").read_bytes(),
        p / "scripts/social_extract.py": (here / "profile/social_extract.py").read_bytes(),
        p / "scripts/social_ops.py": (here / "profile/social_ops.py").read_bytes(),
        p / "scripts/setup_telegram.py": (here / "setup_telegram.py").read_bytes(),
    }
    backup = p / "backups" / datetime.now().strftime("wechat-%Y%m%d-%H%M%S-%f")
    backup.mkdir(mode=0o700, parents=True)
    for path in [*changes, p / ".env", p / "plugins/.install-metadata.json"]:
        if path.is_file():
            write(backup / path.relative_to(p), path.read_bytes())
    if (p / "plugins/wechat").is_dir():
        shutil.copytree(p / "plugins/wechat", backup / "plugins/wechat", symlinks=True)
    for path, data in changes.items():
        write(path, data)
    for launcher in ("social", "social-telegram"):
        write(home / ".local/bin" / launcher, (here / "profile" / launcher).read_bytes(), 0o700)
    print("Updated social management and handbook. Backup:", backup.name)


if __name__ == "__main__":
    main()
