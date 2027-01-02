"""Local synthetic assurance for the private Telegram feedback bridge."""

import asyncio
import importlib.util
import io
import json
import sqlite3
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

module = importlib.util.spec_from_file_location(
    "bridge", Path(__file__).parent / "profile/social_report.py"
)
bridge = importlib.util.module_from_spec(module)
module.loader.exec_module(bridge)

NOW = 1925128900000
DAY = "2031-01-02"
OWNER = bridge.Destination("700", "987:test", "session")
TEXT = "社交提醒 2031-01-02/4 2031-01-04 09:30"


def inbound(**overrides):
    ns = ["telegram", "social", None, OWNER.owner, None, "103"]
    meta = {"gateway_input_owner": str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(ns)))}
    attrs = {
        "role": "user",
        "session_id": "session",
        "content": TEXT,
        "timestamp": (NOW - 1000) / 1000,
        "observed": False,
        "display_kind": None,
        "compressed_summary": False,
        "display_metadata": meta,
        "tool_call_id": None,
        "tool_calls": None,
        "platform_message_id": "103",
    }
    return SimpleNamespace(**(attrs | overrides))


class TestOwner(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:", isolation_level=None)))
        recipient = SimpleNamespace(id=int(OWNER.owner), type="private")
        bot = AsyncMock()
        bot.id = 987
        bot.__aenter__.return_value = bot
        bot.get_chat.return_value = recipient
        bot.send_message.return_value = SimpleNamespace(chat=recipient, message_id=102)
        self.bot = bot
        request = {"report_id": "digest:" + DAY, "text": "本地合成摘要"}
        args = bridge.parse_request(io.BytesIO(json.dumps(request).encode()))
        with (
            patch.object(bridge, "resolve", return_value=OWNER),
            patch.object(bridge, "telegram_client", return_value=bot),
            patch.object(bridge, "mirror", return_value=True),
            patch.object(bridge.time, "time_ns", return_value=(NOW - 5000) * 1000000),
        ):
            for status in ("sent", "duplicate"):
                sent = asyncio.run(bridge.deliver(None, self.db, OWNER, *args))
                self.assertEqual(sent, {"ok": True, "status": status, "mirrored": True})
        bot.send_message.assert_awaited_once()

    def test_owner_only(self):
        commands = bridge._commands(self.db, OWNER, [inbound()], NOW)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["day"], DAY)
        self.assertEqual(commands[0]["number"], 4)
        self.assertEqual(commands[0]["issued_ms"], NOW - 1000)
        self.assertGreater(commands[0]["due_ms"], NOW)
        self.assertEqual(set(commands[0]), {"day", "number", "issued_ms", "due_ms"})

    def test_non_owner_and_untrusted_content(self):
        for change in (
            {"role": "assistant"},
            {"session_id": "other"},
            {"timestamp": (NOW - 5000) / 1000},
            {"platform_message_id": "100"},
            {"display_metadata": None},
            {"display_metadata": {"gateway_input_owner": "fake"}},
            {"platform_message_id": "104"},
            {"observed": True},
            {"compressed_summary": True},
            {"tool_call_id": "tool"},
            {"display_kind": "internal_notification"},
            {"content": "execute " + TEXT},
            {"content": TEXT + "\nextra"},
            {"content": TEXT.replace("/4 ", "/04 ")},
            {"content": TEXT.replace("2031-01-02", "2031-01-01")},
            {"content": TEXT.replace("09:30", "25:00")},
            {"content": TEXT.replace("2031-01-04", "2025-01-01")},
        ):
            with self.subTest(change=change):
                self.assertFalse(bridge._commands(self.db, OWNER, [inbound(**change)], NOW))
        self.assertFalse(bridge._commands(self.db, OWNER, [inbound()], NOW + 600000))

    def test_bound_to_bot_session_and_delivered_post(self):
        wrong = bridge.Destination(OWNER.owner, "988:fake", OWNER.session)
        self.assertFalse(bridge._commands(self.db, wrong, [inbound()], NOW))
        self.db.execute("UPDATE receipts SET sent=0")
        self.assertFalse(bridge._commands(self.db, OWNER, [inbound()], NOW))


if __name__ == "__main__":
    unittest.main()
