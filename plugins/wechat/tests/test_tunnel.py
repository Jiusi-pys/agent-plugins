"""Exercise the private tunnel without a runtime, credentials, systemd, or network."""

import json
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from beeper_personal import tunnel

TUNNEL = "tunnel_local_test-123"
RUNTIME_KEY = "dummy-runtime-value-for-tests-only"
SUCCESS = "2026-12-31T12:34:56Z"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    home = PurePosixPath("/test-owner")
    config = home / ".config/beeper-personal/tunnel"
    monkeypatch.setattr(tunnel, "PROJECT", home / "projects/beeper-personal")
    monkeypatch.setattr(tunnel, "KEY", config / "runtime.key")
    monkeypatch.setattr(tunnel, "SETTINGS", config / "profile.yaml")
    monkeypatch.setattr(tunnel, "SOCKET", config / "health.sock")
    for path in ("BIN", "UNIT"):
        monkeypatch.setattr(tunnel, path, SimpleNamespace(exists=lambda: True))
    monkeypatch.setattr(
        tunnel,
        "sys",
        SimpleNamespace(
            stdin=SimpleNamespace(isatty=lambda: True), stdout=SimpleNamespace(isatty=lambda: True)
        ),
    )
    monkeypatch.setattr(tunnel, "time", SimpleNamespace(sleep=Mock()))
    monkeypatch.setattr(tunnel.getpass, "getpass", Mock(side_effect=[TUNNEL, RUNTIME_KEY]))
    monkeypatch.setattr("builtins.input", Mock(return_value="YES"))
    actions = Mock()
    monkeypatch.setattr(tunnel, "system", actions.system)
    monkeypatch.setattr(tunnel, "put", actions.put)
    monkeypatch.setattr(tunnel, "status", actions.status)
    actions.status.return_value = {"poll_ok": True, "child_running": True}
    return actions


@pytest.mark.parametrize(("role", "command"), [("read", "stdio"), ("write", "stdio-write")])
def test_profile_is_private_stdio(role, command):
    profile = tunnel.profile(TUNNEL, role)
    assert profile["control_plane"] == {
        "base_url": "https://api.openai.com",
        "tunnel_id": TUNNEL,
        "api_key": "file:" + str(tunnel.KEY),
    }
    assert profile["mcp"] == {
        "commands": [{"channel": "main", "command": f"{tunnel.PROJECT}/scripts/run.sh {command}"}],
        "stdio_send_initialized_notification": True,
        "stdio_failure_policy": "exit",
    }
    assert profile["health"] == {"unix_socket": str(tunnel.SOCKET)}
    assert profile["admin_ui"]["enabled"] is False
    assert profile["tracing"]["enabled"] is False
    assert profile["log"] == {"level": "warn", "format": "json"}


@pytest.mark.parametrize(
    "invalid",
    ["", "invalid_test0001", "tunnel_1234567", "tunnel_" + "x" * 129, TUNNEL + "/data", TUNNEL + "\n"],
)
def test_invalid_tunnel_id(invalid):
    with pytest.raises(ValueError, match="Invalid tunnel ID"):
        tunnel.profile(invalid, "read")


@pytest.mark.parametrize(
    "control",
    [
        {},
        {"status": "ok", "details": {"http_status": 200}},
        {"status": "error", "details": {"last_success": SUCCESS}},
        {"status": "ok", "details": {"last_success": SUCCESS, "consecutive_failures": 1}},
    ],
)
def test_poll_must_have_succeeded(control):
    result = tunnel.summarize(control, {"details": {"child_state": "running"}})
    assert not result["poll_ok"]
    assert result["tools"] is None and not result["can_confirm"]


@pytest.mark.parametrize("write", [False, True])
def test_discovered_permissions(write):
    tools = ["archive_status", "list_accounts"]
    if write:
        tools.append("confirm_message")
    control = {"status": "ok", "details": {"last_success": SUCCESS, "consecutive_failures": 0}}
    details = {
        "child_state": "running",
        "initialize": {"ok": True},
        "tools_list": {"ok": True, "retained_count": len(tools), "tool_names": tools},
    }
    result = tunnel.summarize(control, {"details": details})
    assert result["poll_ok"] and result["child_running"] and result["initialized"]
    assert result["tools"] == len(tools)
    assert result["can_confirm"] is write


def test_failed_discovery_does_not_expose_stale_write_permission():
    stale = {"ok": False, "retained_count": 1, "tool_names": ["confirm_message"]}
    result = tunnel.summarize({}, {"details": {"tools_list": stale}})
    assert result["tools"] is None and result["can_confirm"] is False


@pytest.mark.parametrize("stream", ["stdin", "stdout"])
def test_connect_requires_both_terminals(isolated, monkeypatch, stream):
    monkeypatch.setattr(getattr(tunnel.sys, stream), "isatty", lambda: False)
    with pytest.raises(SystemExit, match="interactive"):
        tunnel.connect("write")
    tunnel.getpass.getpass.assert_not_called()
    assert not isolated.mock_calls


@pytest.mark.parametrize("response", ["", "yes", "NO"])
def test_connect_requires_explicit_approval(isolated, monkeypatch, response):
    monkeypatch.setattr("builtins.input", Mock(return_value=response))
    with pytest.raises(SystemExit, match="Cancelled"):
        tunnel.connect("write")
    assert not isolated.mock_calls


@pytest.mark.parametrize("key", ["short", "sk-admin-" + RUNTIME_KEY, RUNTIME_KEY + " extra"])
def test_connect_rejects_wrong_key_before_changes(isolated, key):
    tunnel.getpass.getpass.side_effect = [TUNNEL, key]
    with pytest.raises(SystemExit, match="Invalid runtime key"):
        tunnel.connect("read")
    assert not isolated.mock_calls


def test_preselected_tunnel_still_requires_hidden_key_and_confirmation(isolated, capsys):
    tunnel.getpass.getpass.side_effect = [RUNTIME_KEY]
    tunnel.connect("write", TUNNEL)
    assert tunnel.getpass.getpass.call_count == 1
    assert json.loads(isolated.put.call_args_list[1].args[1]) == tunnel.profile(TUNNEL, "write")
    out, err = capsys.readouterr()
    assert TUNNEL[-6:] in out and TUNNEL not in out and RUNTIME_KEY not in out + err


def test_connect_writes_separate_key_after_approval_and_waits_for_poll(isolated, capsys):
    isolated.status.side_effect = [
        {"poll_ok": False, "child_running": True},
        {"poll_ok": True, "child_running": False},
        {"poll_ok": True, "child_running": True},
    ]
    tunnel.connect("write")
    saved = isolated.put.call_args_list[1].args[1]
    assert isolated.mock_calls == [
        call.system("stop", tunnel.SERVICE),
        call.put(tunnel.KEY, RUNTIME_KEY.encode()),
        call.put(tunnel.SETTINGS, saved),
        call.system("enable", "--now", tunnel.SERVICE),
        call.status(),
        call.status(),
        call.status(),
    ]
    assert json.loads(saved) == tunnel.profile(TUNNEL, "write")
    assert RUNTIME_KEY.encode() not in saved
    out, err = capsys.readouterr()
    assert RUNTIME_KEY not in out + err and TUNNEL not in out + err


@pytest.mark.parametrize("code", [401, 403, 404])
def test_rejected_poll_disables_service(isolated, code):
    isolated.status.return_value = {"poll_ok": False, "child_running": True, "http_status": code}
    with pytest.raises(SystemExit, match="rejected"):
        tunnel.connect("read")
    assert isolated.system.call_args == call("disable", "--now", tunnel.SERVICE)
    isolated.status.assert_called_once()


def test_poll_timeout_is_not_success(isolated):
    isolated.status.return_value = {"poll_ok": False, "child_running": True}
    with pytest.raises(SystemExit, match="No successful poll"):
        tunnel.connect("read")
