"""Build the portable, management-only Hermes distribution from the shared skills."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "hermes/wechat"


def files():
    manifest = json.loads((ROOT / "plugin.json").read_text())
    del manifest["extensions"]
    manifest.update(description="查询微信本地归档，预览并确认联系人、规则与事项变更。")
    config = json.loads((ROOT / "mcp.json").read_text())
    config["mcpServers"]["wechat"]["args"] = [
        "-c",
        'exec "$HOME/projects/beeper-personal/scripts/run.sh" stdio-social',
    ]
    # The long-lived gateway reconnects only when the stdio configuration changes.
    src = ROOT / "src/beeper_personal"
    revision = hashlib.sha256()
    for name in (
        "management_tools.py",
        "followup_store.py",
        "followup_rules.py",
        "archive_schema.py",
        "archive_tools.py",
        "followups.py",
        "social_triage.py",
        "social_context.py",
        "social_audit.py",
        "social_apple.py",
        "social_plan.py",
        "social_lifecycle.py",
        "social_grants.py",
        "social_poll.py",
        "social_scheduler.py",
        "legacy_scheduler.py",
        "social_buffer.py",
        "social_transport.py",
        "social_digest.py",
        "social_evening.py",
        "social_leader.py",
        "sync.py",
        "archive.py",
        "wechat_listener.py",
        "migration.py",
    ):
        revision.update((src / name).read_bytes())
    config["mcpServers"]["wechat"]["env"] = {"WECHAT_SOCIAL_REVISION": revision.hexdigest()[:16]}
    for filename, data in [("plugin.json", manifest), ("mcp.json", config)]:
        yield filename, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    for skill in sorted((ROOT / "skills").glob("*/SKILL.md")):
        yield skill.relative_to(ROOT), skill.read_bytes()


if __name__ == "__main__":
    for name, content in files():
        dest = DEST / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
