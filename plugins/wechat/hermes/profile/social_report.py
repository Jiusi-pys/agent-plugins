"""Private social triage bridge. No model tool, target argument, routing fallback or retries.

Install beside setup_telegram.py. Run /usr/bin/python3 -IB social_report.py
--health (local checks only) or --send with one JSON object on stdin:
{"report_id":"wechat:<positive integer>" or "digest:YYYY-MM-DD","text":"..."}.
--digest-feedback reads recent authenticated commands only. Set SOCIAL_REPORT_ENABLED=1
only for the trusted triage worker. A reserved but unconfirmed report is never sent again.
"""

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass(frozen=True, repr=False)
class Destination:
    owner: str
    token: str
    session: str


def require(condition):
    if not condition:
        raise ValueError


def result(status, mirrored=False):
    return {"ok": status in ("ready", "sent", "duplicate"), "status": status, "mirrored": mirrored}


def parse_request(stream):
    def unique(pairs):
        require(len(dict(pairs)) == len(pairs))
        return dict(pairs)

    raw = stream.read(32769)
    require(len(raw) <= 32768)
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(data, dict) and set(data) == {"report_id", "text"})
    key, text = data["report_id"], data["text"]
    require(
        isinstance(key, str)
        and re.fullmatch(r"wechat:[1-9][0-9]{0,18}|digest:[0-9]{4}-[0-9]{2}-[0-9]{2}", key)
    )
    require(isinstance(text, str) and len(text.encode("utf-16-le")) <= 7200)
    require(any(not c.isspace() and unicodedata.category(c)[0] != "C" for c in text))
    require(not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text))
    return key, text


def credentials(home, setup, parser, effective):
    """The installed setup's complete single-owner policy must already hold, without writing it."""
    env_path = home / ".env"
    require(env_path.stat().st_uid == os.getuid() and not env_path.stat().st_mode & 0o077)
    raw, cfg = setup.read(env_path), setup.read(home / "config.yaml")
    bindings = setup.parse_env(raw, parser)
    env = setup.env_values(bindings)
    owner, token = env["TELEGRAM_ALLOWED_USERS"], env["TELEGRAM_BOT_TOKEN"]
    require(re.fullmatch(r"[1-9][0-9]{0,18}", owner))
    require(re.fullmatch(r"[1-9][0-9]{0,18}:[a-zA-Z0-9_-]{30,100}", token))
    require(owner != token.partition(":")[0])
    policy = setup.policy(owner, token)
    for name, value in policy.items():
        require(sum(b.key == name for b in bindings) == 1)
        require(env[name] == value and effective.get(name, "") == value)
    expected, _ = setup.prepare(home, cfg, raw, policy, parser)
    config = setup.yaml.safe_load(cfg)
    require(config == setup.yaml.safe_load(expected) and config["telegram"]["enabled"] is True)
    require(not any(effective.get(k) for k in ("TELEGRAM_BASE_URL", "TELEGRAM_BASE_FILE_URL")))
    require(effective.get("TELEGRAM_ENABLED", "true").lower() in ("true", "yes", "1", "on"))
    return owner, token


def active_session(store, owner):
    """Check every peer field. Hermes session_for_origin can return a sole non-matching user."""
    (entry,) = store.sessions.list_gateway_sessions(platform="telegram", active_only=True)
    row = entry.session
    require(row.source == "telegram" and row.profile_name == row.transport_profile == "social")
    require(not row.archived and not row.hidden and row.ended_at is None and row.message_count > 0)
    require(row.chat_type == "dm" and not row.thread_id and row.user_id == row.chat_id == owner)
    require(row.session_key == f"agent:social:telegram:dm:{owner}")
    peer = row.origin
    require(peer["platform"] == "telegram" and peer["chat_type"] == "dm")
    require(peer["chat_id"] == peer["user_id"] == owner and peer.get("profile") == "social")
    require(not peer.get("shared_session") and not peer.get("thread_id"))
    sid = store.routing.session_for_origin(
        platform="telegram", chat_id=owner, user_id=owner, thread_id=""
    )
    require(sid and sid == row.session_id)
    return sid


def check_gateway(root, token, setup, control, lock_path):
    gateway = control(root, "identify") or {}
    lock = json.loads(setup.read(lock_path("telegram-bot-token", token)))
    require(gateway.get("pid") and gateway.get("start_time") and gateway.get("hermes_home") == str(root))
    require(all(gateway[k] == lock[k] for k in ("pid", "start_time", "hermes_home")))
    require(lock["metadata"]["platform"] == "telegram")


def resolve(home):
    import setup_telegram as setup
    from dotenv.parser import parse_stream
    from gateway.control_socket import query_gateway_control
    from gateway.relay import relay_fronted_platforms
    from gateway.status import _get_scope_lock_path
    from hermes_cli.secret_snapshot import build_profile_secret_snapshot
    from persistence_assembly import open_persistence_reader, profile_scope

    require(profile_scope().profile_dir == home and profile_scope().name == "social")
    effective = build_profile_secret_snapshot(home, process_home=False).values
    owner, token = credentials(home, setup, parse_stream, effective)
    check_gateway(home.parent.parent, token, setup, query_gateway_control, _get_scope_lock_path)
    # This standalone worker has no in-process adapters. Refuse any relay route.
    require("telegram" not in relay_fronted_platforms())
    with open_persistence_reader(home, patience_s=2, record_init_error=False) as store:
        return Destination(owner, token, active_session(store, owner))


def telegram_client(token):
    # Hermes' own standalone Telegram transport with no IP replay, redirects, media
    # extraction, text splitting, formatting, proxy override, or automatic retry.
    from plugins.platforms.telegram.telegram_network import build_ptb_requests
    from telegram import Bot
    from telegram.request import HTTPXRequest

    def request(**kwargs):
        kwargs["httpx_kwargs"].update(follow_redirects=False, trust_env=False)
        return HTTPXRequest(**kwargs)

    api, updates = build_ptb_requests(request, fallback_ips=[], proxy_url=None)
    return Bot(token=token, request=api, get_updates_request=updates)


def mirror(dest, text):
    from gateway.mirror import mirror_to_session

    return mirror_to_session(
        "telegram",
        dest.owner,
        text,
        source_label="social-triage",
        user_id=dest.owner,
        role="assistant",
        session_id=dest.session,
    )


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def previous(db, key, body):
    row = db.execute("SELECT body, sent, mirrored FROM receipts WHERE k=?", (key,)).fetchone()
    if row is None:
        return None
    if row[0] != body:
        return result("invalid")
    return result("duplicate", bool(row[2])) if row[1] == 1 else result("unknown")


async def deliver(home, db, dest, report_id, text):
    key = digest(report_id)
    body = digest("\0".join((dest.owner, dest.token.partition(":")[0], text)))
    db.execute("PRAGMA synchronous=FULL")
    db.execute("""CREATE TABLE IF NOT EXISTS receipts(
        k TEXT PRIMARY KEY, body TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
        mirrored INTEGER NOT NULL DEFAULT 0)""")
    if prior := previous(db, key, body):
        return prior
    claimed = sent = mirrored = False
    try:
        async with asyncio.timeout(35), telegram_client(dest.token) as bot:
            require(str(bot.id) == dest.token.partition(":")[0])
            chat = await bot.get_chat(chat_id=int(dest.owner))
            require(chat.type == "private" and str(chat.id) == dest.owner)
            require(resolve(home) == dest)
            # Autocommit BEFORE the one non-idempotent request. Failures after this point
            # cannot prove non-delivery. Never resend, even after a crash or lost reply.
            inserted = db.execute(
                "INSERT INTO receipts(k,body) VALUES(?,?) ON CONFLICT(k) DO NOTHING", (key, body)
            )
            if not inserted.rowcount:
                return previous(db, key, body) or result("unknown")
            claimed = True
            message = await bot.send_message(
                chat_id=int(dest.owner),
                text=text,
                parse_mode=None,
                disable_web_page_preview=True,
                disable_notification=False,
                protect_content=True,
            )
            require(message.chat.type == "private" and str(message.chat.id) == dest.owner)
            require(type(message.message_id) is int and message.message_id > 0)
            sent = True
            db.execute("UPDATE receipts SET sent=1 WHERE k=?", (key,))
            if report_id.startswith("digest:"):
                # No feedback without a matching post to this bot, owner and DM.
                db.execute("""CREATE TABLE IF NOT EXISTS digest_posts(
                    k TEXT PRIMARY KEY,scope TEXT NOT NULL,platform_id INTEGER NOT NULL,
                    sent_ms INTEGER NOT NULL)""")
                db.execute(
                    "INSERT INTO digest_posts VALUES(?,?,?,?)",
                    (key, _scope(dest), message.message_id, time.time_ns() // 1_000_000),
                )
            # A /new or identity change in flight must not mirror into another conversation.
            if resolve(home) == dest and mirror(dest, text) is True:
                mirrored = True
                db.execute("UPDATE receipts SET mirrored=1 WHERE k=?", (key,))
    except Exception:  # noqa: BLE001 - third-party errors may contain secrets
        if not sent:
            return result("unknown" if claimed else "unavailable")
    return result("sent", mirrored)


def _scope(dest):
    return digest("\0".join((dest.owner, dest.token.partition(":")[0], dest.session)))


def _commands(db, dest, rows, now):
    """Accept only original, post-delivery owner messages from this exact active Telegram DM."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='digest_posts'").fetchone():
        return []
    commands = []
    for row in rows:
        if (
            row.role != "user"
            or row.session_id != dest.session
            or row.observed
            or row.display_kind
            or row.compressed_summary
            or row.tool_call_id
            or row.tool_calls
            or not isinstance(row.content, str)
            or not re.fullmatch(r"[1-9][0-9]{0,17}", str(row.platform_message_id))
        ):
            continue
        # Match the admission identity generated by Hermes gateway/run_turn_prepare.py.
        # Internal, synthetic and imported transcript rows do not prove ownership.
        namespace = ["telegram", "social", None, dest.owner, None, str(row.platform_message_id)]
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(namespace)))
        if (
            not isinstance(row.display_metadata, dict)
            or row.display_metadata.get("gateway_input_owner") != key
        ):
            continue
        match = re.fullmatch(
            r"社交提醒 ([0-9]{4}-[0-9]{2}-[0-9]{2})/([1-9][0-9]{0,4}) ([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2})",
            row.content.strip(),
        )
        if not match:
            continue
        day, number, when = match.groups()
        post = db.execute(
            """SELECT platform_id,sent_ms FROM digest_posts JOIN receipts USING(k)
               WHERE k=? AND scope=? AND sent=1""",
            (digest("digest:" + day), _scope(dest)),
        ).fetchone()
        stamp = int(row.timestamp * 1000)
        if (
            not post
            or int(row.platform_message_id) <= post[0]
            or not post[1] < stamp <= now
            or now - stamp > 600_000
        ):
            continue
        try:
            due = int(
                datetime.strptime(when, "%Y-%m-%d %H:%M")
                .replace(tzinfo=ZoneInfo("Asia/Shanghai"))
                .timestamp()
                * 1000
            )
        except (ValueError, OverflowError):
            continue
        if now < due < 253402214399000:
            commands.append({"day": day, "number": int(number), "due_ms": due, "issued_ms": stamp})
    return commands


def _feedback(home, db, dest):
    from persistence.conversation.messages import TranscriptRead
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(home, patience_s=2, record_init_error=False) as store:
        require(active_session(store, dest.owner) == dest.session)
        rows = store.messages.read_transcript(dest.session, TranscriptRead(limit=64, latest=True))
    require(resolve(home) == dest)
    return {
        "ok": True,
        "status": "verified",
        "commands": _commands(db, dest, rows, time.time_ns() // 1_000_000),
    }


def serve(home, args, stream):
    if args not in (["--health"], ["--send"], ["--digest-feedback"]):
        return result("invalid")
    if os.environ.get("SOCIAL_REPORT_ENABLED") != "1":
        return result("disabled")
    if args == ["--send"]:
        try:
            report = parse_request(stream)
        except (TypeError, ValueError, RecursionError):
            return result("invalid")
    try:
        require(home.resolve() == home and home.stat().st_uid == os.getuid())
        fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # Cooperate with setup_telegram.install's exclusive profile lock.
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            dest = resolve(home)
            path = home / "social-reports.sqlite3"
            require(not path.is_symlink())
            if path.exists():
                st = path.stat()
                require(path.is_file() and st.st_nlink == 1 and st.st_uid == os.getuid())
                require(not st.st_mode & 0o077)
            if args == ["--health"]:
                return result("ready")
            if args == ["--digest-feedback"]:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                    return _feedback(home, db, dest)
            with closing(sqlite3.connect(path, timeout=3, isolation_level=None)) as db:
                return asyncio.run(deliver(home, db, dest, *report))
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 - third-party errors may contain secrets
        return result("unavailable")


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    if args not in (["--health"], ["--send"], ["--digest-feedback"]):
        return result("invalid")
    if os.environ.get("SOCIAL_REPORT_ENABLED") != "1":
        return result("disabled")
    root = Path.home() / ".hermes"
    home = root / "profiles/social"
    os.environ["HERMES_HOME"] = str(home)
    os.environ["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    src = root / "hermes-agent"
    sys.path.insert(0, str(src))
    from pm.environments import committed_venv_under, venv_python

    venv = committed_venv_under(src, root)
    require(venv)
    if Path(sys.prefix).resolve() != venv.resolve():
        python = str(venv_python(venv))
        os.execv(python, [python, "-IB", str(Path(__file__).resolve()), *args])
    sys.path.append(str(Path(__file__).resolve().parent))
    # The setup script normally runs under system Python and imports PyYAML.
    # Hermes ships the same safe_load/safe_dump interface in hermes_yaml.
    import hermes_yaml

    sys.modules.setdefault("yaml", hermes_yaml)
    # Check the installed runtime before reporting ready. Never initialize a Bot on --health.
    from gateway.mirror import mirror_to_session
    from plugins.platforms.telegram.telegram_network import build_ptb_requests
    from telegram import Bot

    require(all(callable(f) for f in (mirror_to_session, build_ptb_requests, Bot)))
    return serve(home, args, sys.stdin.buffer)


if __name__ == "__main__":
    import contextlib

    logging.disable(logging.CRITICAL)
    # No exception strings, SDK diagnostics, target identifiers, or chat content on either stream.
    with (
        open(os.devnull, "w") as sink,
        contextlib.redirect_stderr(sink),
        contextlib.redirect_stdout(sink),
    ):
        try:
            response = main()
        except Exception:  # noqa: BLE001 - third-party errors may contain secrets
            response = result("unavailable")
    print(json.dumps(response), flush=True)
    sys.exit(0 if response["ok"] else 1)
