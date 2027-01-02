"""Personal automation controls, using a temporary archive and a simulated Mac only."""

import pytest
import test_social_grants as fixtures
from starlette.testclient import TestClient

from beeper_personal import apple_actions
from beeper_personal import social_grants as grants
from beeper_personal import social_web as web

ctx = fixtures.ctx
demo = fixtures.demo
BINDING = "be" * 16


@pytest.fixture
def portal(demo, monkeypatch):
    demo.mac = {"ready": True, "binding": BINDING}
    demo.payload["execution"] = "apple"
    monkeypatch.setattr(web, "milliseconds", lambda: demo.now)
    monkeypatch.setattr(web, "allowed", lambda *_: True)
    monkeypatch.setattr(apple_actions, "apple_status", lambda *_: demo.mac.copy())
    with TestClient(web.create_app(demo.data, fixtures.HOST), base_url=fixtures.URL) as client:
        key = client.get("/api/lifecycle").json()["csrf"]
        client.headers.update({"origin": fixtures.URL, "x-social-csrf": key})
        yield client
    assert not (demo.data / "eventkit/actions.sqlite3").exists()
    assert not demo.posts and not demo.q.jobs()


def test_apple_preview_pin_at_approval_and_offline_revoke(demo, portal):
    data = portal.get("/api/lifecycle").json()
    assert data["apple_ready"] and not data["automatic_writes"]
    draft = portal.post("/api/grant-preview", json=demo.payload).json()
    assert draft["execution"] == "apple" and draft["list"] == "社交"
    assert not grants.automatic_writes(demo.db, demo.now)
    approval = {"token": draft["token"], "approve": True}
    demo.mac["ready"] = False
    assert portal.post("/api/grant-approve", json=approval).status_code == 400
    demo.mac = {"ready": True, "binding": "da" * 16}
    assert portal.post("/api/grant-approve", json=approval).status_code == 400
    assert not grants.automatic_writes(demo.db, demo.now)
    demo.mac["binding"] = BINDING
    rule = portal.post("/api/grant-approve", json=approval).json()
    assert rule["automatic_writes"] and rule["execution"] == "apple"
    assert portal.post("/api/grant-approve", json=approval).status_code == 400
    demo.mac["ready"] = False
    active = portal.get("/api/lifecycle").json()
    assert not active["apple_ready"] and active["automatic_writes"]
    assert active["grants"][0]["id"] == rule["id"]
    assert BINDING not in str([data, draft, rule, active])
    assert "binding_digest" not in str([data, draft, rule, active])
    revoke = {"id": rule["id"], "revoke": True}
    assert portal.post("/api/grant-revoke", json=revoke).status_code == 200
    assert not portal.get("/api/lifecycle").json()["automatic_writes"]


def test_no_client_supplied_pin_or_implicit_upgrade(demo, portal):
    path = "/api/grant-preview"
    demo.mac["ready"] = False
    assert portal.post(path, json=demo.payload).status_code == 400
    demo.mac["ready"] = True
    assert portal.post(path, json={**demo.payload, "binding": BINDING}).status_code == 400
    assert portal.post(path + "?binding=" + BINDING, json=demo.payload).status_code == 400
    demo.payload.pop("execution")
    draft = portal.post(path, json=demo.payload).json()
    assert draft["execution"] == "simulation"
    approval = {"token": draft["token"], "approve": True}
    for fields in ({"binding": BINDING}, {"execution": "apple"}, {"approve": 1}):
        assert portal.post("/api/grant-approve", json={**approval, **fields}).status_code == 400
    rule = portal.post("/api/grant-approve", json=approval).json()
    assert not rule["automatic_writes"] and rule["execution"] == "simulation"
    assert not grants.apple_binding(demo.db, rule["id"])
