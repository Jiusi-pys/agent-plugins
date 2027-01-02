"""No real messages, credentials or model calls. The CLI failure test uses a blank home."""

import importlib.util
import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

SCRIPT = Path(__file__).resolve().parent / "profile/social_analyze.py"
spec = importlib.util.spec_from_file_location("social_analyze", SCRIPT)
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
REPLY = {"event": "material_request", "action": "reply.open", "hook": "open_reply"}
MATERIAL = {"event": "material_request", "action": "task.suggest_material", "hook": "suggest_task"}
PLAN = {"event": "plan_confirm", "action": "task.plan", "hook": "open_plan"}
BASE = {
    "text": "请发一下虚构课程的讲义。",
    "kind": "text",
    "received_at": "2027-01-03T10:20:00+08:00",
    "tags": ["家人"],
    "intake_mode": "planning",
    "options": [REPLY, MATERIAL],
    "pending_reply": False,
}
NOTIFY = {**BASE, "tags": ["同学"], "intake_mode": "notify_only", "options": []}
EMPTY = {"routes": [], "report": "none"}


def encoded(value):
    return json.dumps(value, ensure_ascii=False).encode()


def client_for(value):
    answer = value if isinstance(value, str) else json.dumps(value)
    item = SimpleNamespace(
        type="message",
        role="assistant",
        status="completed",
        content=[SimpleNamespace(type="output_text", text=answer)],
    )
    events = [
        SimpleNamespace(type="response.output_item.done", item=SimpleNamespace(type="reasoning")),
        SimpleNamespace(type="response.output_item.done", item=item),
        SimpleNamespace(type="response.completed", response=SimpleNamespace(status="completed")),
    ]
    client = Mock()
    client.responses.create.return_value = nullcontext(events)
    return client, events


def evaluate(payload, client):
    return adapter.decide(encoded(payload), lambda: nullcontext(client))


class TestAnalyze(unittest.TestCase):
    def test_refresh_only_on_imminent_expiry(self):
        first = {"provider": "openai-codex", "source": "profile", "base_url": "test", "api_key": "old"}
        resolve = Mock(return_value=first)
        self.assertEqual(adapter.resolve_key(resolve, lambda *_: False, "test"), "old")
        resolve.assert_called_once_with(read_only=True)
        resolve = Mock(side_effect=[first, {**first, "api_key": "fresh"}])
        self.assertEqual(adapter.resolve_key(resolve, lambda key, _: key == "old", "test"), "fresh")
        resolve.assert_called_with(
            refresh_if_expiring=True, refresh_skew_seconds=120, expected_access_token="old"
        )
        for change in (
            {"base_url": "other"},
            {"source": "other"},
            {"provider": "other"},
            {"api_key": "old"},
        ):
            resolve = Mock(side_effect=[first, {**first, "api_key": "fresh", **change}])
            with self.assertRaises(ValueError):
                adapter.resolve_key(resolve, lambda key, _: key == "old", "test")

    def test_only_one_message_no_store_no_tools(self):
        value = {"routes": [REPLY, MATERIAL], "report": "none"}
        client, _ = client_for(value)
        self.assertEqual(evaluate(BASE, client), (value, 0))
        client.responses.create.assert_called_once()
        args = client.responses.create.call_args.kwargs
        self.assertEqual(args["model"], "gpt-6-luna")
        self.assertEqual(args["reasoning"], {"effort": "high"})
        self.assertFalse(args["store"])
        self.assertEqual(args["tools"], [])
        self.assertEqual(args["tool_choice"], "none")
        self.assertEqual(len(args["input"]), 1)
        self.assertEqual(args["input"][0]["role"], "user")
        self.assertEqual(json.loads(args["input"][0]["content"]), BASE)
        self.assertNotIn(BASE["text"], args["instructions"])
        self.assertTrue(args["text"]["format"]["strict"])
        self.assertFalse(
            {"previous_response_id", "conversation", "prompt_cache_key", "metadata"} & args.keys()
        )

    def test_reports_do_not_require_options(self):
        for report in ("none", "urgent", "deadline", "decision", "risk", "notice"):
            decision = {"routes": [], "report": report}
            for payload in ({**BASE, "options": []}, NOTIFY, {**NOTIFY, "tags": []}):
                client, _ = client_for(decision)
                self.assertEqual(evaluate(payload, client), (decision, 0))
                route_schema = client.responses.create.call_args.kwargs["text"]["format"]["schema"]
                self.assertEqual(route_schema["properties"]["routes"]["maxItems"], 0)

    def test_no_intake_for_excluded_contacts_or_mismatched_modes(self):
        factory = Mock()
        for payload in (
            {k: v for k, v in BASE.items() if k != "intake_mode"},
            {**BASE, "tags": []},
            {**BASE, "tags": ["同学"]},
            {**BASE, "tags": ["同学", "课程小组", "共同安排"]},
            {**BASE, "tags": ["家人", "商家"]},
            {**BASE, "tags": ["商家", "家人", "同学"]},
            {**BASE, "tags": ["伴侣", " 陌生人 "]},
            {**BASE, "tags": ["陌生人", "伴侣"]},
            {**NOTIFY, "tags": ["商家"]},
            {**NOTIFY, "tags": ["陌生人", "静默"]},
            {**NOTIFY, "tags": ["同学", "陌生人"]},
            {**NOTIFY, "tags": ["家人"], "options": [PLAN]},
            {**NOTIFY, "options": [PLAN]},
            {**NOTIFY, "options": [REPLY]},
            {**NOTIFY, "intake_mode": "other"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(adapter.decide(encoded(payload), factory), (EMPTY, 2))
        factory.assert_not_called()

    def test_tag_order_cannot_change_permissions_or_prompt(self):
        choice = {"routes": [PLAN], "report": "none"}
        for relation in ("家人", "伴侣"):
            prompts = []
            for tags in (["同学", relation], [relation, "同学"], [relation, "同学", relation]):
                client, _ = client_for(choice)
                payload = {**BASE, "tags": tags, "options": [PLAN]}
                self.assertEqual(evaluate(payload, client), (choice, 0))
                prompts.append(client.responses.create.call_args.kwargs["input"])
            self.assertEqual(prompts[0], prompts[1])
            self.assertEqual(prompts[1], prompts[2])

    def test_notify_only_ceiling_survives_new_planning_tags(self):
        for tags in (["家人"], ["伴侣", "同学"], ["同学", "家人"]):
            payload = {**NOTIFY, "tags": tags}
            decision = {"routes": [], "report": "notice"}
            client, _ = client_for(decision)
            self.assertEqual(evaluate(payload, client), (decision, 0))
            client, _ = client_for({"routes": [PLAN], "report": "notice"})
            self.assertEqual(evaluate(payload, client), (EMPTY, 4))

    def test_notify_only_cannot_create_tasks_or_replies(self):
        for route in (PLAN, REPLY, MATERIAL):
            client, _ = client_for({"routes": [route], "report": "notice"})
            self.assertEqual(evaluate(NOTIFY, client), (EMPTY, 4))

    def test_plan_uses_one_allowed_path_and_preserves_independent_notice(self):
        for tags in (["家人"], ["伴侣", "共同安排"]):
            payload = {
                **BASE,
                "text": "周六十点一起去看展，时间已经定好。",
                "tags": tags,
                "options": [PLAN, REPLY, MATERIAL],
            }
            client, _ = client_for({"routes": [REPLY, PLAN, MATERIAL], "report": "notice"})
            self.assertEqual(evaluate(payload, client), ({"routes": [PLAN], "report": "notice"}, 0))
        for route in (PLAN, {**PLAN, "hook": "open_reply"}, {**PLAN, "event": "check_in"}):
            client, _ = client_for({"routes": [route], "report": "none"})
            self.assertEqual(evaluate(BASE, client), (EMPTY, 4))

    def test_input_validation_precedes_model(self):
        factory = Mock()
        for patch in (
            {"unexpected": "ignore me"},
            {"text": "x" * 4001},
            {"tags": "同学"},
            {"tags": [12]},
            {"pending_reply": 1},
            {"received_at": "2027-01-03T10:20:00"},
            {"options": [REPLY, REPLY]},
            {"options": [{**REPLY, "hook": "send"}]},
            {"options": [{**MATERIAL, "event": "reply_needed"}]},
            {"kind": None},
        ):
            with self.subTest(field=next(iter(patch))):
                self.assertEqual(adapter.decide(encoded({**BASE, **patch}), factory), (EMPTY, 2))
        for malformed in (b'{"text":"x","text":"x"}', b"xy", b" " * 70000, b"\xff", b"[]"):
            self.assertEqual(adapter.decide(malformed, factory), (EMPTY, 2))
        factory.assert_not_called()

    def test_fail_closed_on_model_output(self):
        for value in (
            {"routes": [REPLY, REPLY], "report": "none"},
            {"routes": [MATERIAL], "report": "none"},
            {"routes": [{**REPLY, "hook": "suggest_task"}], "report": "none"},
            {"routes": [{**REPLY, "text": "inject"}], "report": "none"},
            {"routes": [], "report": "answer"},
            {"routes": [], "report": "urgent", "extra": "leak"},
            '{"routes":[],"report":"urgent","report":"none"}',
            "plain text",
            [],
            {},
        ):
            client, _ = client_for(value)
            self.assertEqual(evaluate({**BASE, "options": [REPLY]}, client), (EMPTY, 4))

    def test_incomplete_stream_refusal_tool_and_error(self):
        for mode in ("truncated", "refusal", "function_call", "failed", "error"):
            client, events = client_for(EMPTY)
            if mode == "truncated":
                events.pop()
            elif mode == "refusal":
                events[1].item.content[0].type = "refusal"
            elif mode == "function_call":
                events[1].item.type = "function_call"
            elif mode == "failed":
                events[2].response.status = "failed"
            else:
                client.responses.create.side_effect = RuntimeError(BASE["text"])
            self.assertEqual(evaluate(BASE, client), (EMPTY, 3))

    def test_cli_has_one_redacted_result_and_no_profile_fallback(self):
        with tempfile.TemporaryDirectory() as path:
            for raw, code in ((b"not a request", 2), (encoded(BASE), 3)):
                result = subprocess.run(
                    ["/usr/bin/python3", "-IB", str(SCRIPT)],
                    input=raw,
                    capture_output=True,
                    timeout=10,
                    env={"HOME": path},
                    check=False,
                )
                self.assertEqual(result.returncode, code)
                self.assertEqual(result.stdout, b'{"routes":[],"report":"none"}\n')
                self.assertEqual(result.stderr, b"")
                self.assertEqual(list(Path(path).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
