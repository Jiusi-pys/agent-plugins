"""Run with /usr/bin/python3 -IB hermes/test_setup_telegram.py on a Hermes host.

Only the installed code and its dependency manifest are used. All profiles, Bot
API calls, gateway replies and token lock records are synthetic.
"""

import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
HERMES = Path.home() / ".hermes"
TOKEN = "53000:" + "z" * 35


@unittest.skipUnless(
    importlib.util.find_spec("yaml") and (HERMES / "hermes-agent/pm/environments.py").is_file(),
    "Local Hermes integration requires /usr/bin/python3 with PyYAML",
)
class SetupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=HERE)))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "HERMES_MANAGED_DIR": str(self.home / "managed"),
                    "TELEGRAM_ALLOW_ALL_USERS": "true",
                    "TELEGRAM_BOT_TOKEN": "foreign",
                },
                clear=True,
            )
        )
        spec = importlib.util.spec_from_file_location("setup_telegram", HERE / "setup_telegram.py")
        self.setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.setup)
        self.parser, _, _ = self.setup.load_runtime(HERMES)
        self.root = self.home / ".hermes"
        self.social = self.root / "profiles/social"
        self.social.mkdir(parents=True)
        self.env = self.social / ".env"
        self.config = self.social / "config.yaml"
        self.env.write_text(
            "export TELEGRAM_ALLOW_ALL_USERS=true\nOTHER='a\nb'\nGATEWAY_ALLOWED_USERS=*\n"
        )
        self.config.write_text(
            "platform_toolsets: {cli: [local], telegram: [local]}\n"
            "telegram: {enabled: false, guest_mode: true, allow_from: ['*']}\n"
            "mcp_servers: {wechat: {args: [stdio]}}\n"
        )
        for n, profile in enumerate([self.root, *(self.root / "profiles" / str(i) for i in range(3))]):
            profile.mkdir(exist_ok=True)
            (profile / ".env").write_text(
                f"export TELEGRAM_BOT_TOKEN='{40000 + n}:fake'\nTELEGRAM_ALLOWED_USERS=7089\n"
            )
        self.lock = self.home / "fake.lock"
        self.gateway = {"pid": 70, "start_time": 123, "hermes_home": str(self.root)}
        self.lock.write_text(json.dumps({**self.gateway, "metadata": {"platform": "telegram"}}))
        self.lock_path = Mock(return_value=self.lock)
        self.control = Mock(side_effect=self.answer)
        self.runtime = self.parser, self.control, self.lock_path
        self.prompt = self.enterContext(patch.object(self.setup.getpass, "getpass", return_value=TOKEN))
        self.api = self.enterContext(
            patch.object(
                self.setup,
                "query",
                side_effect=[
                    {"id": 53000, "is_bot": True, "username": "example_bot"},
                    {"url": ""},
                ],
            )
        )
        self.enterContext(patch.object(self.setup, "load_runtime", return_value=self.runtime))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def answer(self, root, verb, **kwargs):
        self.assertEqual(root, self.root)
        if verb == "identify":
            return self.gateway
        self.assertEqual(verb, "reconcile-platforms")
        self.assertEqual(kwargs["params"], {"home": str(self.social)})
        return {"applied": True, "profile": "social", "platforms": {"telegram": "connected"}}

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_success_and_reuse(self):
        before = self.snapshot()
        self.assertEqual(self.setup.main(), 0)
        self.assertNotIn(TOKEN, self.output.getvalue())
        self.assertEqual([c.args[1] for c in self.api.call_args_list], ["getMe", "getWebhookInfo"])
        self.lock_path.assert_called_once_with("telegram-bot-token", TOKEN)
        self.setup.install(self.root, TOKEN, self.runtime)
        for path, contents in before.items():
            if path.parent != self.social:
                self.assertEqual(path.read_bytes(), contents)
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.env.read_text().count(TOKEN), 1)
        self.assertNotIn(TOKEN, self.config.read_text())
        settings = self.setup.env_values(self.setup.parse_env(self.env.read_text(), self.parser))
        self.assertEqual(settings, {"OTHER": "a\nb", **self.setup.policy("7089", TOKEN)})
        config = self.setup.yaml.safe_load(self.config.read_text())
        self.assertEqual(config["telegram"]["allowed_chats"], ["7089"])
        self.assertEqual(config["telegram"]["unauthorized_dm_behavior"], "ignore")
        self.assertFalse(config["telegram"]["guest_mode"])
        self.assertEqual(config["mcp_servers"]["wechat"]["args"], ["stdio"])

    def test_upgrade_replaces_old_server_only_after_package_check(self):
        spec = importlib.util.spec_from_file_location("configure_social", HERE / "configure_social.py")
        config = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(config)
        run = self.home / "projects/beeper-personal/scripts/run.sh"
        run.parent.mkdir(parents=True)
        run.touch()
        package = self.social / "plugins/wechat"
        shutil.copytree(HERE / "wechat", package)
        self.config.write_text(self.config.read_text() + "plugins: {enabled: [wechat]}\n")
        old = self.config.read_bytes()
        env = self.env.read_bytes()
        (package / "mcp.json").write_text("{}")
        with self.assertRaises(SystemExit):
            config.main()
        self.assertEqual(self.config.read_bytes(), old)
        shutil.copyfile(HERE / "wechat/mcp.json", package / "mcp.json")
        config.main()
        result = self.setup.yaml.safe_load(self.config.read_text())
        self.assertNotIn("wechat", result["mcp_servers"])
        self.assertEqual(result["plugins"]["mcp_tools"]["wechat"]["include"], config.TOOLS)
        self.assertEqual(result["platform_toolsets"]["cli"], result["platform_toolsets"]["telegram"])
        self.assertEqual(self.env.read_bytes(), env)
        self.assertEqual(next((self.social / "backups").glob("wechat-*/config.yaml")).read_bytes(), old)

    def test_cancel_does_not_write(self):
        before = self.snapshot()
        self.prompt.return_value = ""
        self.assertEqual(self.setup.main(), 0)
        self.api.assert_not_called()
        self.control.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def assert_refused(self):
        before = self.snapshot()
        with self.assertRaises(self.setup.Refused):
            self.setup.main()
        self.assertEqual(before, self.snapshot())

    def test_webhook_blocked(self):
        self.api.side_effect = [{"id": 53000, "is_bot": True, "username": "bot"}, {"url": "occupied"}]
        self.assert_refused()
        self.control.assert_not_called()

    def test_other_profile_same_bot_with_rotated_token(self):
        (self.root / ".env").write_text("TELEGRAM_BOT_TOKEN=53000:old\nTELEGRAM_ALLOWED_USERS=7089\n")
        self.assert_refused()
        self.control.assert_not_called()

    def test_different_owners(self):
        (self.root / ".env").write_text("TELEGRAM_BOT_TOKEN=40000:x\nTELEGRAM_ALLOWED_USERS=12\n")
        self.assert_refused()
        self.control.assert_not_called()

    def test_old_pairing_not_authorized(self):
        pairing = self.social / "platforms/pairing"
        pairing.mkdir(parents=True)
        (pairing / "telegram-approved.json").write_text('{"9000": {}}')
        self.assert_refused()
        self.control.assert_not_called()

    def test_wrong_token_lock_rolls_back(self):
        self.lock.unlink()
        self.assert_refused()
        self.assertEqual(self.control.call_args.args[1], "reconcile-platforms")

    def test_failed_gateway_restores_absent_env(self):
        self.env.unlink()
        self.control.side_effect = [None, None]
        self.assert_refused()
        self.assertEqual(self.control.call_count, 2)


if __name__ == "__main__":
    unittest.main()
