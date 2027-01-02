"""Build the portable, management-only Hermes distribution from the shared skills."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "hermes/wechat"


def files():
    manifest = json.loads((ROOT / "plugin.json").read_text())
    del manifest["extensions"]
    manifest.update(version="1.2.0", description="查询微信本地归档，预览并确认联系人、规则与事项变更。")
    config = json.loads((ROOT / "mcp.json").read_text())
    config["mcpServers"]["wechat"]["args"] = [
        "-c",
        'exec "$HOME/projects/beeper-personal/scripts/run.sh" stdio-social',
    ]
    for filename, data in [("plugin.json", manifest), ("mcp.json", config)]:
        yield filename, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    for skill in sorted((ROOT / "skills").glob("*/SKILL.md")):
        yield skill.relative_to(ROOT), skill.read_bytes()


if __name__ == "__main__":
    for name, content in files():
        dest = DEST / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
