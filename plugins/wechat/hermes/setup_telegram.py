#!/usr/bin/python3 -IB
"""Bind a dedicated Telegram bot to an existing Hermes 1.1 social profile."""

import fcntl
import getpass
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
import warnings
from pathlib import Path

import yaml


class Refused(Exception):
    """Only fixed, non-sensitive messages may be displayed."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def query(token, method):
    # Never follow a redirect with a credential embedded in the request path.
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=b"")
    with urllib.request.build_opener(NoRedirect).open(req, timeout=15) as response:
        result = json.load(response)
    if result.get("ok") is not True or not isinstance(result.get("result"), dict):
        raise ValueError
    return result["result"]


def load_runtime(root):
    # Use Hermes's own dotenv parser and socket client, without invoking its CLI bootstrap.
    src = root / "hermes-agent"
    sys.path.insert(0, str(src))
    from pm.environments import committed_venv_under, site_packages

    venv = committed_venv_under(src, root)
    if venv:
        sys.path.append(str(site_packages(venv)))
    from dotenv.parser import parse_stream
    from gateway.control_socket import query_gateway_control
    from gateway.status import _get_scope_lock_path

    return parse_stream, query_gateway_control, _get_scope_lock_path


def read(path):
    if path.is_symlink():
        raise Refused("配置文件使用了符号链接，无法确认身份隔离。")
    return path.read_text(encoding="utf-8-sig") if path.exists() else ""


def parse_env(text, parse_stream):
    bindings = list(parse_stream(io.StringIO(text)))
    if any(entry.error for entry in bindings):
        raise Refused("请先修正 Hermes 的 .env 格式。")
    return bindings


def env_values(bindings):
    return {b.key: b.value for b in bindings if b.key and b.value is not None}


def telegram_blocks(config):
    for container in (config, config.get("gateway") or {}):
        for parent in (container, container.get("platforms") or {}):
            block = parent.get("telegram")
            if isinstance(block, dict):
                yield block
                if isinstance(block.get("extra"), dict):
                    yield block["extra"]


def owner_id(root, bot_id, parse_stream):
    owners = []
    profiles = root / "profiles"
    for home in (root, *profiles.iterdir()):
        if not home.is_dir() or home == profiles / "social":
            continue
        if home.is_symlink():
            raise Refused("其他 Hermes 身份使用了符号链接，无法确认隔离。")
        bindings = parse_env(read(home / ".env"), parse_stream)
        env = env_values(bindings)
        tokens = [b.value for b in bindings if b.key == "TELEGRAM_BOT_TOKEN" and b.value]
        grants = [env.get("TELEGRAM_ALLOWED_USERS")]
        for name in ("config.yaml", "gateway.json"):
            cfg = yaml.safe_load(read(home / name)) or {}
            for container in (cfg, cfg.get("gateway") or {}):
                for route in container.get("profile_routes") or []:
                    if route.get("platform") == "telegram" and route.get("profile") == "social":
                        raise Refused("其他机器人已配置到 social 的路由，请先解除共享。")
            for block in telegram_blocks(cfg):
                for key in ("token", "bot_token"):
                    if block.get(key) and block[key] != "${TELEGRAM_BOT_TOKEN}":
                        tokens.append(str(block[key]))
                if block.get("allow_from") != "${TELEGRAM_ALLOWED_USERS}":
                    grants.append(block.get("allow_from"))
        if not tokens:
            continue
        if any(t.strip().partition(":")[0] == bot_id for t in tokens):
            raise Refused("该机器人已有其他角色使用，请创建独立的 Bot。")
        ids = {
            str(v).strip()
            for g in grants
            if g
            for v in (g if isinstance(g, list) else str(g).split(","))
            if str(v).strip()
        }
        if len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", next(iter(ids))):
            raise Refused("某个 Telegram 身份没有唯一的数字用户白名单。")
        owners.append(ids.pop())
    if len(owners) != 4 or len(set(owners)) != 1:
        raise Refused("未找到恰好四个共同允许同一用户的 Telegram 身份。")
    return owners[0]


def policy(owner, token):
    # allowed_chats is a hard group gate. An empty list opens groups. A positive
    # DM id cannot match a group, supergroup or channel (all have negative ids).
    return {
        "TELEGRAM_ALLOWED_USERS": owner,
        "TELEGRAM_ALLOWED_CHATS": owner,
        "TELEGRAM_GROUP_ALLOWED_USERS": "",
        "TELEGRAM_GROUP_ALLOWED_CHATS": "",
        "TELEGRAM_ALLOW_ALL_USERS": "false",
        "GATEWAY_ALLOW_ALL_USERS": "false",
        "GATEWAY_ALLOWED_USERS": "",
        "TELEGRAM_GUEST_MODE": "false",
        "TELEGRAM_ALLOW_BOTS": "none",
        "TELEGRAM_OBSERVE_UNMENTIONED_GROUP_MESSAGES": "false",
        "TELEGRAM_WEBHOOK_URL": "",
        "TELEGRAM_HOME_CHANNEL": "",
        "TELEGRAM_BOT_TOKEN": token,
    }


def prepare(social, old_config, old_env, settings, parse_stream):
    owner = settings["TELEGRAM_ALLOWED_USERS"]
    for pairing in (social / "pairing", social / "platforms/pairing"):
        if set(json.loads(read(pairing / "telegram-approved.json") or "{}")) - {owner}:
            raise Refused("social 已批准其他 Telegram 用户，请先撤销额外配对。")
    cfg = yaml.safe_load(old_config)
    tools = cfg.get("platform_toolsets") or {}
    if tools.get("cli") is None or tools.get("telegram") != tools["cli"]:
        raise Refused("请先将 social 的 Telegram 工具权限设为与 CLI 一致。")
    legacy = json.loads(read(social / "gateway.json") or "{}")
    if any(telegram_blocks(legacy)) or legacy.get("profile_routes"):
        raise Refused("请先移除 social 旧 gateway.json 中的 Telegram 配置或路由。")
    for container in (cfg, cfg.get("gateway") or {}):
        if any(r.get("platform") == "telegram" for r in container.get("profile_routes") or []):
            raise Refused("social 存在 Telegram 转发路由，请先确认身份隔离。")
        if "allow_all_users" in container:
            container["allow_all_users"] = False
    gates = {
        "allow_from": [owner],
        "allowed_chats": [owner],
        "group_allow_from": [],
        "group_allowed_chats": [],
        "allow_bots": "none",
        "dm_policy": "allowlist",
        "group_policy": "disabled",
        "unauthorized_dm_behavior": "ignore",
        "guest_mode": False,
        "observe_unmentioned_group_messages": False,
    }
    if cfg.get("telegram") is None:
        cfg["telegram"] = {}
    for block in telegram_blocks(cfg):
        if block.get("base_url") or block.get("base_file_url"):
            raise Refused("social 使用了自定义 Telegram 服务地址，已停止配置。")
        for key in ("token", "bot_token", "home_channel"):
            block.pop(key, None)
        block.update(gates)
        if "enabled" in block:
            block["enabled"] = True
    cfg["telegram"]["enabled"] = True
    new_config = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
    # Preserve unrelated keys, comments and multiline values in the .env.
    bindings = parse_env(old_env, parse_stream)
    kept = "".join(b.original.string for b in bindings if b.key not in settings)
    if kept and not kept.endswith("\n"):
        kept += "\n"
    new_env = kept + "".join(f"{k}={v}\n" for k, v in settings.items())
    if env_values(parse_env(new_env, parse_stream)) != {**env_values(bindings), **settings}:
        raise Refused("新配置无法被 Hermes 完整读取。")
    return new_config, new_env


def replace(path, text):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".social-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def reconcile(root, social, token, control, lock_path):
    for _ in range(4):
        answer = control(root, "reconcile-platforms", params={"home": str(social)}, timeout=16) or {}
        if answer.get("pending"):
            time.sleep(1)
            continue
        if not answer.get("applied") or answer.get("profile") != "social":
            return False
        if (answer.get("platforms") or {}).get("telegram") != "connected":
            return False
        # "connected" alone might refer to an old token. Check this token's
        # adapter lock belongs to the same live gateway instance.
        gateway = control(root, "identify") or {}
        lock = json.loads(read(lock_path("telegram-bot-token", token)) or "{}")
        return bool(
            gateway.get("pid")
            and all(lock.get(k) == gateway.get(k) for k in ("pid", "start_time", "hermes_home"))
            and lock.get("metadata", {}).get("platform") == "telegram"
        )
    return False


def install(root, token, runtime):
    parse_stream, control, lock_path = runtime
    social = root / "profiles/social"
    if social.resolve() != social or not (social / "config.yaml").is_file():
        raise Refused("请先创建独立的 social 身份。")
    config, env = social / "config.yaml", social / ".env"
    fd = os.open(social, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owner = owner_id(root, token.partition(":")[0], parse_stream)
        old_config, old_env = read(config), read(env)
        had_env = env.exists()
        settings = policy(owner, token)
        new_config, new_env = prepare(social, old_config, old_env, settings, parse_stream)
        # Publish all restrictions first. The token arrives in a single atomic rename.
        try:
            replace(config, new_config)
            replace(env, new_env)
            from hermes_cli.secret_snapshot import build_profile_secret_snapshot

            effective = build_profile_secret_snapshot(social, process_home=False).values
            if any(effective.get(k, "") != v for k, v in settings.items()):
                raise Refused("Hermes 的有效环境覆盖了 social 设置。")
            if not reconcile(root, social, token, control, lock_path):
                raise Refused("网关未确认 social 的新机器人连接。")
        except BaseException:
            if read(env) == new_env:
                if had_env:
                    replace(env, old_env)
                else:
                    env.unlink()
            if read(config) == new_config:
                replace(config, old_config)
            control(root, "reconcile-platforms", params={"home": str(social)}, timeout=16)
            raise
    finally:
        os.close(fd)


def main():
    print("社交管家 · Telegram 独立机器人\n")
    print("请用 Telegram @BotFather 的 /newbot 创建独立机器人。")
    print("将沿用其他四个 Hermes 身份共同允许的唯一用户，只接收其私聊。")
    print("输入不回显。验证成功后将更新 social 的机器人并立即连接。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        token = getpass.getpass("粘贴 Bot Token 并回车（空行取消）> ").strip()
    if not token:
        return 0
    if not re.fullmatch(r"[1-9][0-9]{4,17}:[A-Za-z0-9_-]{25,110}", token):
        raise Refused("令牌格式不符，请重新运行并粘贴完整令牌。")
    try:
        info = query(token, "getMe")
        if info.get("is_bot") is not True or str(info.get("id")) != token.partition(":")[0]:
            raise ValueError
        username = info["username"]
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", username):
            raise ValueError
        if query(token, "getWebhookInfo")["url"] != "":
            raise Refused("机器人已配置 Webhook，请改用空闲机器人。")
    except Refused:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused("Telegram 验证失败，请检查网络与令牌后重试。") from None
    root = Path.home() / ".hermes"
    install(root, token, load_runtime(root))
    print(f"已连接 @{username}。请用获准账号打开私聊并发送 /start。")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\n已取消。")
        sys.exit(130)
    except Refused as exc:
        print(exc)
        sys.exit(1)
    except Exception:  # noqa: BLE001 -- last boundary, no uncaught exception may echo a token
        # Exceptions from HTTP, YAML or Hermes may include credentials.
        print("未完成配置，请检查本机 Hermes 环境、文件权限与网关状态。")
        sys.exit(1)
