"""Role and evening views on a synthetic archive, with no delivery or network."""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import test_management_tools as tools
import test_scheduler_views as views
from test_mcp import READER, WRITER, call

from beeper_personal import followup_store as store
from beeper_personal import social_buffer, social_evening, social_lifecycle, social_triage, social_view

archive = tools.archive
owner = views.owner
DAY = 86_400_000
PIN = "a" * 32


def with_tags(archive, *tags):
    with store.connect(archive, write=True) as db, db:
        db.execute("DELETE FROM person_tags WHERE person_id='p'")
        db.executemany("INSERT INTO person_tags VALUES('p',?,0)", [(tag,) for tag in tags])


@pytest.fixture
def roles(archive):
    now = store.milliseconds()
    with store.connect(archive, write=True) as db:
        social_triage.enable(db, now - 2 * DAY)
        with db:
            social_buffer.install_roles(db, now - 2 * DAY)
    return now


@pytest.fixture
def plan(archive, roles):
    night = (
        datetime.fromtimestamp(roles / 1000, ZoneInfo("Asia/Shanghai")) - timedelta(days=1)
    ).replace(hour=21, minute=49, second=0, microsecond=0)
    now = int(night.timestamp() * 1000)
    with store.connect(archive, write=True) as db:
        with db:
            db.execute("UPDATE messages SET ts=?,text='晚上家庭聚餐吗？' WHERE msg_pk=2", (now,))
            social_lifecycle.capture(
                db, db.execute("SELECT * FROM messages WHERE msg_pk=2").fetchone(), now
            )
        assert social_evening.run_one(
            db,
            clock=lambda: now + 660_000,
            extract=lambda p: {
                "plans": [
                    {
                        "kind": "meal",
                        "state": "open",
                        "topic": "家庭聚餐",
                        "evidence": [1],
                        "ref": None,
                        "due_ms": None,
                    }
                ]
            },
        )
    return night.date().isoformat()


@pytest.fixture
def portal(owner, monkeypatch):
    key = owner.get("/api/control").json()["csrf"]
    owner.headers.update({"origin": f"http://{views.HOST}:8766", "x-social-csrf": key})
    monkeypatch.setattr(
        social_evening.apple_actions,
        "apple_status",
        lambda *_: {"ready": True, "social_writable": True, "binding": PIN},
    )
    return owner


@pytest.mark.parametrize(
    ("tags", "mode", "wait"),
    [
        (("classmate", "friend"), "review", 5),
        (("classmate", "close_friend"), "important", 0),
        (("partner", "close_friend"), "family", 0),
        (("family", "leader"), "leader", None),
        (("merchant", "leader"), "filter", None),
        (("stranger",), "archive", None),
    ],
)
def test_resolved_role_controls_grant_scope_and_old_plans(archive, roles, portal, tags, mode, wait):
    with_tags(archive, *tags)
    catalog = portal.get("/api/board-state?scope=relationships").json()
    assert catalog["role_enabled"]
    assert next(t["name"] for t in catalog["tags"] if t["tag_id"] == "leader") == "领导"
    private = portal.get("/api/view").json()
    assert private["role_enabled"] and not private["flows"]
    person = private["users"][0]
    assert person["analysis_progress"]["mode"] == mode
    assert not person["report_allowed"] and not person["active_rules"]
    assert social_view.snapshot(archive.parent)["tags"]["领导"] == int("leader" in tags)
    with tools.gateway(archive) as api:
        row = call(api, views.RULES, READER, person_id="p")
        assert row["role_enabled"] and row["analysis_mode"] == mode
        assert not row["effective_event_ids"] and not any(s["enabled"] for s in row["subscriptions"])
        assert not row["report_allowed"]
        assert not row["inbox_policy"]["analysis_policy"]["automatic_local_plans"]
    current = portal.get("/api/lifecycle").json()
    if mode in ("filter", "archive"):
        assert not current["targets"]
        return
    target = current["targets"][0]
    assert target["role"] == mode and target["effective_wait_minutes"] == wait
    caps = ["leader.create"] if mode == "leader" else ["reply.create", "reply.complete"]
    spec = {
        "person_id": "p",
        "account_id": "a",
        "chat_id": "d",
        "wait_minutes": 5,
        "daily_cap": 8,
        "allow_night": False,
        "execution": "apple",
        "expires_ms": roles + DAY,
        "capabilities": caps,
    }
    for override in (
        {"allow_night": True},
        {"daily_cap": 9},
        {"capabilities": ["game.create"]},
        {"capabilities": ["reply.create"] if mode == "leader" else ["leader.create"]},
    ):
        assert portal.post("/api/grant-preview", json={**spec, **override}).status_code == 400
    draft = portal.post("/api/grant-preview", json=spec).json()
    assert draft["role"] == mode and draft["effective_wait_minutes"] == wait
    assert (
        portal.post("/api/grant-approve", json={"token": draft["token"], "approve": True}).status_code
        == 200
    )
    active = portal.get("/api/view").json()["users"][0]
    assert active["report_allowed"] == (mode == "leader")
    assert active["active_rules"][0]["effective_capabilities"] == caps
    with tools.gateway(archive) as api:
        row = call(api, views.RULES, READER, person_id="p")
        assert row["lifecycle"]["rules"][0]["effective_capabilities"] == caps
        assert row["report_allowed"] == (mode == "leader")
        assert row["lifecycle"]["rules"][0]["effective_wait_minutes"] == wait
        if mode == "leader":
            assert row["analysis_progress"]["leader_allowed"]


def test_evening_evidence_only_on_control_and_read_only_digest(archive, owner, plan):
    assert "晚间计划候选" in owner.get("/digest").text
    assert "选择此项并确认提醒时间" in owner.get("/control").text
    url = "/api/evening?day=" + plan
    cards = owner.get(url)
    assert cards.headers["cache-control"] == "no-store"
    assert cards.json()["plans"][0]["evidence"][0]["text"] == "晚上家庭聚餐吗？"
    assert "csrf" not in cards.text
    result = owner.get("/api/digest?day=" + plan)
    assert result.json()["evening"]["plans"][0]["title"] == "同名 · 家庭聚餐"
    assert "evidence" not in result.text and "晚上家庭聚餐吗" not in result.text
    assert owner.get(url + "&private=true").status_code == 400
    assert owner.get(url + "&day=" + plan).status_code == 400
    assert owner.get(url, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert (
        owner.post(
            "/api/evening-preview", json={"id": 1, "due_ms": store.milliseconds() + DAY}
        ).status_code
        == 403
    )
    with tools.gateway(archive) as api:
        for token in (READER, WRITER):
            payload = call(api, views.RULES, token, digest=True, day=plan)
            summary = payload["digest"]["evening"]["plans"][0]
            assert set(summary) == {"id", "role", "state", "due_ms", "last_ms", "kind"}
            assert all(
                k not in json.dumps(payload, ensure_ascii=False)
                for k in ("同名", "家庭聚餐", "evidence", "csrf", "binding")
            )
    with store.connect(archive) as db:
        assert not db.execute("SELECT 1 FROM social_evening_previews").fetchall()
        assert not db.execute("SELECT 1 FROM social_effects").fetchall()


def test_explicit_single_control_approval_and_replay_protection(archive, portal, roles, plan):
    path = "/api/evening-preview"
    body = {"id": 1, "due_ms": roles + DAY}
    assert portal.post(path + "?x=1", json=body).status_code == 400
    for override in (
        {"id": True},
        {"due_ms": False},
        {"due_ms": 0},
        {"title": "伪造标题"},
        {"binding": PIN},
    ):
        assert portal.post(path, json={**body, **override}).status_code == 400
    for bad in (
        {"origin": "https://invalid.test"},
        {"x-social-csrf": "bad"},
        {"sec-fetch-site": "cross-site"},
    ):
        assert portal.post(path, json=body, headers=bad).status_code == 403
    draft = portal.post(path, json=body).json()
    assert draft["id"] == 1 and draft["due_ms"] == body["due_ms"] and draft["target_list"] == "社交"
    assert PIN not in str(draft)
    assert portal.get("/api/evening?day=" + plan).json()["plans"][0]["state"] == "open"
    approve = "/api/evening-approve"
    payload = {"token": draft["token"], "approve": True}
    for bad in ({"approve": 1}, {"approve": False}, {"due_ms": roles + 2 * DAY}, {"token": "unknown"}):
        assert portal.post(approve, json={**payload, **bad}).status_code == 400
    assert portal.post(approve, json=payload).json() == {"id": 1, "state": "approved"}
    assert portal.post(approve, json=payload).status_code == 400
    assert portal.get("/api/digest?day=" + plan).json()["evening"]["plans"][0]["state"] == "approved"
    with store.connect(archive) as db:
        assert not db.execute("SELECT 1 FROM social_grants").fetchall()


def test_role_change_blocks_evening_approval(archive, portal, roles, plan):
    draft = portal.post("/api/evening-preview", json={"id": 1, "due_ms": roles + DAY}).json()
    with_tags(archive, "leader")
    assert (
        portal.post("/api/evening-approve", json={"token": draft["token"], "approve": True}).status_code
        == 400
    )
    item = portal.get("/api/evening?day=" + plan).json()["plans"][0]
    assert item["state"] == "withdrawn" and not item["evidence"] and not item["alias"]


def test_dismiss_is_explicit_independent_and_final(portal, roles, plan):
    draft = portal.post("/api/evening-preview", json={"id": 1, "due_ms": roles + DAY}).json()
    route = "/api/evening-dismiss"
    assert portal.post(route, json={"id": 1, "dismiss": 1}).status_code == 400
    assert portal.post(route, json={"id": 1, "dismiss": True}).json() == {"id": 1, "state": "dismissed"}
    assert (
        portal.post("/api/evening-approve", json={"token": draft["token"], "approve": True}).status_code
        == 400
    )
    assert portal.get("/api/evening?day=" + plan).json()["plans"][0]["state"] == "dismissed"
