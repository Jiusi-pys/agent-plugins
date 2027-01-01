import sys

import pytest

from beeper_personal import remote_admin
from beeper_personal.remote import public_host

ORIGIN = "https://personal.example.test"


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_admin, "CONFIG", tmp_path)
    monkeypatch.setattr(remote_admin, "DATA", tmp_path)
    monkeypatch.setattr(remote_admin, "SETTINGS", tmp_path / "remote.json")
    remote_admin.configure(ORIGIN, "read")
    return remote_admin


@pytest.mark.parametrize(
    "origin",
    [
        "http://unsafe.test",
        ORIGIN + "/",
        ORIGIN + "?token=bad",
        ORIGIN + "#bad",
        "https://user@personal.test",
        ORIGIN + "/mcp",
    ],
)
def test_requires_clean_https_origin(origin):
    with pytest.raises(ValueError):
        public_host(origin)


def test_config_change_revokes_and_reinstall_preserves(admin, monkeypatch):
    # A pending pairing must not survive a role change or an origin switch.
    events = []
    monkeypatch.setattr(admin.Store, "revoke_all", lambda self: events.append(self.resource))
    admin.configure(ORIGIN, "read")
    assert not events and not admin.settings()[1]
    admin.configure(ORIGIN, "write")
    assert events == [ORIGIN + "/mcp"] and admin.settings()[1]
    admin.configure("https://new.example.test", "write")
    assert events == [ORIGIN + "/mcp"] * 2
    assert admin.settings()[2].resource == "https://new.example.test/mcp"


def test_pair_requires_tty(admin, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["remote_admin", "pair"])
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(admin.Store, "pair", lambda self: pytest.fail("unexpected code generation"))
    with pytest.raises(SystemExit):
        admin.main()
    captured = capsys.readouterr()
    assert not captured.out and "interactive SSH" in captured.err
