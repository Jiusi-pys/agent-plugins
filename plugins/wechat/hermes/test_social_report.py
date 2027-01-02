"""Synthetic tests only. Run /usr/bin/python3 -IB hermes/test_social_report.py."""

import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock, patch

HERE = Path(__file__).resolve().parent


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, HERE / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bridge = module("social_report", "profile/social_report.py")
OWNER = "4242"
TOKEN = "23456:" + "A" * 35
TEXT = "合成摘要 MEDIA:/etc/passwd [[as_document]] https://example.invalid/"
REQUEST = {"report_id": "wechat:52", "text": TEXT}
TARGET = bridge.Destination(OWNER, TOKEN, "synthetic")
READY = bridge.result("ready")
SENT = bridge.result("sent", True)


def parser(stream):
    # setup_telegram emits single-line NAME=value assignments for its full policy.
    for line in stream:
        name, _, value = line.strip().partition("=")
        yield Record(key=name, value=value, original=Record(string=line), error=False)


@unittest.skipUnless(importlib.util.find_spec("yaml"), "Run with /usr/bin/python3 and PyYAML")
class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.setup = module("setup_telegram", "setup_telegram.py")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "profiles/social"
        self.home.mkdir(parents=True)
        self.settings = self.setup.policy(OWNER, TOKEN)
        cfg, env = self.setup.prepare(
            self.home,
            "platform_toolsets: {cli: [local], telegram: [local]}",
            "",
            self.settings,
            parser,
        )
        self.env = self.home / ".env"
        self.env.write_text(env)
        self.env.chmod(0o600)
        self.config = self.home / "config.yaml"
        self.config.write_text(cfg)

    def check(self):
        return bridge.credentials(self.home, self.setup, parser, self.settings)

    def test_frozen_setup_policy(self):
        before = self.env.read_bytes(), self.config.read_bytes()
        self.assertEqual(self.check(), (OWNER, TOKEN))
        self.assertEqual(before, (self.env.read_bytes(), self.config.read_bytes()))
        for key, bad in [
            ("TELEGRAM_ALLOWED_USERS", "4242,234"),
            ("TELEGRAM_ALLOWED_CHATS", "234"),
            ("TELEGRAM_ALLOW_ALL_USERS", "true"),
            ("TELEGRAM_HOME_CHANNEL", "234"),
            ("TELEGRAM_GROUP_ALLOWED_CHATS", "-123"),
            ("GATEWAY_ALLOWED_USERS", "*"),
            ("TELEGRAM_BOT_TOKEN", "23457:" + "z" * 35),
            ("TELEGRAM_ENABLED", "false"),
            ("TELEGRAM_BASE_URL", "https://example.invalid/"),
        ]:
            with (
                self.subTest(key=key),
                patch.dict(self.settings, {key: bad}),
                self.assertRaises(ValueError),
            ):
                self.check()
        with self.env.open("a") as handle:
            handle.write(f"TELEGRAM_ALLOWED_USERS={OWNER}\n")
        with self.assertRaises(ValueError):
            self.check()

    def test_policy_drift_pairing_and_disabled(self):
        yaml = self.setup.yaml
        original = self.config.read_text()
        for key, value in [
            ("allow_from", ["*"]),
            ("allowed_chats", ["0"]),
            ("enabled", False),
            ("group_policy", "enabled"),
            ("guest_mode", True),
            ("base_url", "https://example.invalid"),
        ]:
            with self.subTest(key=key):
                cfg = yaml.safe_load(original)
                cfg["telegram"][key] = value
                self.config.write_text(yaml.safe_dump(cfg))
                with self.assertRaises((ValueError, self.setup.Refused)):
                    self.check()
        self.config.write_text(original)
        folder = self.home / "pairing"
        folder.mkdir()
        (folder / "telegram-approved.json").write_text('{"another": {}}')
        with self.assertRaises(self.setup.Refused):
            self.check()

    def test_current_bot_must_belong_to_live_gateway(self):
        gateway = {"pid": 23, "start_time": 30, "hermes_home": str(self.root)}
        lock = self.home / "bot.lock"
        lock.write_text(json.dumps({**gateway, "metadata": {"platform": "telegram"}}))
        control, lock_path = Mock(return_value=gateway), Mock(return_value=lock)
        bridge.check_gateway(self.root, TOKEN, self.setup, control, lock_path)
        control.assert_called_once_with(self.root, "identify")
        lock_path.assert_called_once_with("telegram-bot-token", TOKEN)
        for key, bad in (("pid", 64), ("start_time", 60), ("hermes_home", str(self.home))):
            with self.subTest(field=key), patch.dict(gateway, {key: bad}), self.assertRaises(ValueError):
                bridge.check_gateway(self.root, TOKEN, self.setup, control, lock_path)


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.row = Record(
            source="telegram",
            profile_name="social",
            transport_profile="social",
            session_id="synthetic",
            session_key=f"agent:social:telegram:dm:{OWNER}",
            archived=False,
            hidden=False,
            ended_at=None,
            message_count=1,
            thread_id=None,
            chat_type="dm",
            chat_id=OWNER,
            user_id=OWNER,
            origin={
                "platform": "telegram",
                "profile": "social",
                "chat_id": OWNER,
                "user_id": OWNER,
                "chat_type": "dm",
            },
        )
        self.store = Mock()
        self.store.sessions.list_gateway_sessions.return_value = [Record(session=self.row)]
        self.store.routing.session_for_origin.return_value = "synthetic"

    def test_requires_single_live_owner_dm_on_both_profiles(self):
        self.assertEqual(bridge.active_session(self.store, OWNER), TARGET.session)
        for key, value in (
            ("profile_name", "default"),
            ("transport_profile", "default"),
            ("user_id", "other"),
            ("chat_id", "other"),
            ("thread_id", "1"),
            ("chat_type", "group"),
            ("source", "cli"),
            ("archived", True),
            ("hidden", True),
            ("ended_at", 1),
            ("message_count", 0),
            ("session_key", "agent:main:telegram:dm:4242"),
        ):
            with (
                self.subTest(key=key),
                patch.object(self.row, key, value),
                self.assertRaises(ValueError),
            ):
                bridge.active_session(self.store, OWNER)
        for key, value in (
            ("profile", "default"),
            ("user_id", "other"),
            ("chat_id", "other"),
            ("thread_id", "7"),
            ("chat_type", "channel"),
            ("platform", "cli"),
            ("shared_session", True),
        ):
            with (
                self.subTest(peer=key),
                patch.dict(self.row.origin, {key: value}),
                self.assertRaises(ValueError),
            ):
                bridge.active_session(self.store, OWNER)
        self.store.routing.session_for_origin.return_value = "different"
        with self.assertRaises(ValueError):
            bridge.active_session(self.store, OWNER)
        self.store.routing.session_for_origin.return_value = TARGET.session
        for n in (0, 2):
            self.store.sessions.list_gateway_sessions.return_value = [Record(session=self.row)] * n
            with self.assertRaises(ValueError):
                bridge.active_session(self.store, OWNER)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(os.environ, {"HOME": str(self.home), "SOCIAL_REPORT_ENABLED": "1"}, clear=True)
        )
        self.addCleanup(os.umask, os.umask(0o077))
        self.chat = Record(id=int(OWNER), type="private")
        self.bot = AsyncMock()
        self.bot.id = 23456
        self.bot.__aenter__.return_value = self.bot
        self.bot.get_chat.return_value = self.chat
        self.bot.send_message.return_value = Record(chat=self.chat, message_id=123)
        self.resolve = self.enterContext(patch.object(bridge, "resolve", return_value=TARGET))
        self.client = self.enterContext(patch.object(bridge, "telegram_client", return_value=self.bot))
        self.mirror = self.enterContext(patch.object(bridge, "mirror", return_value=True))
        self.db = self.home / "social-reports.sqlite3"

    def call(self, request=REQUEST, args=None):
        body = request if isinstance(request, bytes) else json.dumps(request).encode()
        return bridge.serve(self.home, args or ["--send"], io.BytesIO(body))

    def test_disabled_invalid_and_health_never_send(self):
        for flag in ("0", "true", ""):
            with patch.dict(os.environ, {"SOCIAL_REPORT_ENABLED": flag}):
                self.assertEqual(self.call(), bridge.result("disabled"))
        self.assertEqual(self.call(args=["--send", "oops"]), bridge.result("invalid"))
        for value in (
            b'{"report_id":"wechat:1","text":"A","text":"B"}',
            b"{",
            b" " * 32769,
            b"\xff",
            {**REQUEST, "target": OWNER},
            {**REQUEST, "report_id": "wechat:0"},
            {**REQUEST, "text": None},
            {**REQUEST, "text": "🕊" * 1801},
            {**REQUEST, "text": "\u200b"},
            {**REQUEST, "text": "x\0y"},
        ):
            self.assertEqual(self.call(value), bridge.result("invalid"))
        self.resolve.assert_not_called()
        self.assertEqual(self.call(args=["--health"]), READY)
        self.client.assert_not_called()
        self.mirror.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_success_exact_private_plain_text_and_mirror(self):
        self.assertEqual(self.call(), SENT)
        self.assertEqual(self.call(), bridge.result("duplicate", True))
        self.assertEqual(self.call({**REQUEST, "text": "changed"}), bridge.result("invalid"))
        self.client.assert_called_once_with(TOKEN)
        self.bot.get_chat.assert_awaited_once_with(chat_id=int(OWNER))
        self.bot.send_message.assert_awaited_once_with(
            chat_id=int(OWNER),
            text=TEXT,
            parse_mode=None,
            disable_web_page_preview=True,
            disable_notification=False,
            protect_content=True,
        )
        self.mirror.assert_called_once_with(TARGET, TEXT)
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        stored = self.db.read_bytes()
        for value in (TOKEN, REQUEST["report_id"], TARGET.session, TEXT):
            self.assertNotIn(value.encode(), stored)

    def test_inflight_crash_or_ambiguous_timeout_cannot_repeat(self):
        def timeout(**kwargs):
            with closing(sqlite3.connect(self.db)) as db:
                self.assertEqual(db.execute("SELECT sent, mirrored FROM receipts").fetchall(), [(0, 0)])
            raise TimeoutError(TOKEN + TEXT)

        self.bot.send_message.side_effect = timeout
        self.assertEqual(self.call(), bridge.result("unknown"))
        self.assertEqual(self.call(), bridge.result("unknown"))
        self.bot.send_message.assert_awaited_once()
        self.mirror.assert_not_called()

    def test_never_mirror_to_a_replaced_session_or_resend_after_mirror_failure(self):
        self.resolve.side_effect = [TARGET, TARGET, bridge.Destination(OWNER, TOKEN, "new")]
        self.assertEqual(self.call(), bridge.result("sent"))
        self.mirror.assert_not_called()
        self.resolve.side_effect = None
        self.mirror.side_effect = RuntimeError(TOKEN + TEXT)
        next_report = {**REQUEST, "report_id": "wechat:53"}
        self.assertEqual(self.call(next_report), bridge.result("sent"))
        self.assertEqual(self.call(next_report), bridge.result("duplicate"))
        self.assertEqual(self.bot.send_message.await_count, 2)

    def test_refuse_wrong_bot_chat_or_changed_policy_before_send(self):
        for obj, key, value in (
            (self.bot, "id", 22),
            (self.chat, "id", -234),
            (self.chat, "type", "group"),
        ):
            with patch.object(obj, key, value):
                self.assertEqual(self.call(), bridge.result("unavailable"))
        self.resolve.side_effect = [TARGET, RuntimeError(TOKEN)]
        self.assertEqual(self.call(), bridge.result("unavailable"))
        self.bot.send_message.assert_not_called()
        self.mirror.assert_not_called()
        self.resolve.side_effect = None
        self.assertEqual(self.call(), SENT)

    def test_wrong_receipt_remains_unknown(self):
        self.bot.send_message.return_value = Record(chat=Record(id=123, type="private"), message_id=10)
        self.assertEqual(self.call(), bridge.result("unknown"))
        self.assertEqual(self.call(), bridge.result("unknown"))
        self.bot.send_message.assert_awaited_once()
        self.mirror.assert_not_called()

    def test_concurrent_claim(self):
        gate = Barrier(2, timeout=5)

        def wait(**kwargs):
            gate.wait()
            return self.chat

        self.bot.get_chat.side_effect = wait
        with ThreadPoolExecutor(2) as workers:
            replies = list(workers.map(lambda _: self.call(), range(2)))
        self.assertEqual(replies.count(SENT), 1)
        self.assertTrue(all(r["status"] in {"sent", "duplicate", "unknown"} for r in replies))
        self.bot.send_message.assert_awaited_once()
        self.mirror.assert_called_once()


class RuntimeTests(unittest.TestCase):
    def test_installed_hermes_sdk_and_isolated_transcript(self):
        src = Path.home() / ".hermes/hermes-agent"
        if not (src / "pm/environments.py").is_file():
            self.skipTest("Hermes source not installed")
        with tempfile.TemporaryDirectory() as tmp:
            completed = subprocess.run(
                [sys.executable, "-IB", str(Path(__file__).resolve()), "--fixture", str(src)],
                check=False,
                env={
                    "HOME": tmp,
                    "HERMES_HOME": str(Path(tmp) / ".hermes/profiles/social"),
                    "HERMES_DISABLE_LAZY_INSTALLS": "1",
                    "HERMES_MANAGED_DIR": str(Path(tmp) / "managed"),
                    "SOCIAL_REPORT_ENABLED": "1",
                    "PATH": "/usr/bin:/bin",
                    "LANG": "C.UTF-8",
                },
                cwd=tmp,
                timeout=40,
                capture_output=True,
            )
            if completed.returncode != 0:
                self.fail("Hermes fixture failed. No real network or profile permitted.")


def runtime_fixture():
    """Exercise the installed Hermes/Telegram client with outbound sockets denied."""

    def isolate(event, args):
        if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
            raise AssertionError("Network blocked")

    sys.addaudithook(isolate)
    os.umask(0o077)
    src = Path(sys.argv[2])
    sys.path.insert(0, str(src))
    from pm.environments import committed_venv_under, venv_python

    venv = committed_venv_under(src, src.parent)
    if sys.argv[1] == "--fixture":
        python = str(venv_python(venv))
        os.execv(python, [python, "-IB", str(Path(__file__).resolve()), "--isolated", str(src)])
    home = Path.cwd() / ".hermes/profiles/social"
    if (
        home != Path(os.environ["HERMES_HOME"])
        or home != Path.home() / ".hermes/profiles/social"
        or not home.is_relative_to(Path(tempfile.gettempdir()))
        or home.exists()
    ):
        raise RuntimeError("Refuse existing or non-temporary home")
    home.mkdir(parents=True)
    import httpx
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, open_persistence_reader, profile_scope
    from plugins.platforms.telegram.telegram_network import TelegramFallbackTransport

    assert profile_scope().profile_dir == home
    origin = {
        "platform": "telegram",
        "profile": "social",
        "chat_id": OWNER,
        "user_id": OWNER,
        "chat_type": "dm",
    }
    with open_persistence(profile_scope()) as store:
        store.sessions.create(
            NewSession(
                session_id=TARGET.session,
                source="telegram",
                user_id=OWNER,
                chat_id=OWNER,
                chat_type="dm",
                session_key=f"agent:social:telegram:dm:{OWNER}",
                origin=origin,
                transport_profile="social",
                profile_name="social",
            )
        )
        store.messages.append(TARGET.session, NewMessage(role="user", content="fixture"))
    with open_persistence_reader(home) as store:
        assert bridge.active_session(store, OWNER) == TARGET.session
    seen = []

    async def fake_http(self, request):
        method = request.url.path.split("/")[-1]
        seen.append(method)
        chat = {"id": int(OWNER), "type": "private", "accent_color_id": 0, "max_reaction_count": 1}
        response = {
            "getMe": {"id": 23456, "first_name": "Bot", "is_bot": True},
            "getChat": chat,
            "sendMessage": {"message_id": 8, "date": 1000, "chat": chat, "text": TEXT},
        }[method]
        return httpx.Response(200, json={"ok": True, "result": response}, request=request)

    with (
        patch.object(TelegramFallbackTransport, "handle_async_request", fake_http),
        patch.object(bridge, "resolve", return_value=TARGET),
    ):
        body = json.dumps(REQUEST).encode()
        assert bridge.serve(home, ["--send"], io.BytesIO(body)) == SENT
        assert bridge.serve(home, ["--send"], io.BytesIO(body)) == bridge.result("duplicate", True)
    assert seen == ["getMe", "getChat", "sendMessage"]
    with open_persistence_reader(home) as store:
        assert store.messages.display_count(TARGET.session) == 2
        assert store.messages.latest_conversation_role(TARGET.session) == "assistant"
        assert store.messages.latest_dialogue_message(TARGET.session) == TEXT


if __name__ == "__main__":
    if sys.argv[1:2] in (["--fixture"], ["--isolated"]):
        runtime_fixture()
    else:
        unittest.main()
