"""Exercise owner, approval and transport boundaries with synthetic accounts only."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from test_social_actions import AUTO, SEND

from beeper_personal import social_approval as approvals
from beeper_personal import social_triage
from beeper_personal import social_web as web
from beeper_personal.followups import process_message
from beeper_personal.social_view import snapshot

pytest_plugins = ("test_social_actions",)
HOST = "100.77.88.99"
URL = f"http://{HOST}:8766"


@pytest.fixture
def browser(ctx, monkeypatch):
    monkeypatch.setattr(approvals, "now_ms", lambda: ctx.now)
    monkeypatch.setattr(web, "allowed", lambda *_: True)
    with TestClient(web.create_app(ctx.data, HOST), base_url=URL) as c:
        c.headers.update({"origin": URL, "x-social-csrf": c.get("/api/control").json()["csrf"]})
        yield c


def test_exclusive_owner(monkeypatch, tmp_path):
    with pytest.raises(ValueError):
        web.create_app(tmp_path, "0.0.0.0")
    other = SimpleNamespace(host="100.77.88.11")
    monkeypatch.setattr(web, "_identity", lambda host: 1 if host == HOST else 2)
    assert not web.allowed(HOST, 8766, other)
    monkeypatch.setattr(web, "_identity", lambda host: 1)
    assert web.allowed(HOST, 8766, other)
    assert not web.allowed(HOST, 8766, SimpleNamespace(host="127.0.0.1"))
    with TestClient(web.create_app(tmp_path, HOST), base_url=URL) as c:
        assert c.get("/api/control", headers={"x-forwarded-for": HOST}).status_code == 403


def test_board_pages_and_anonymous_counts(ctx, browser):
    ctx.db.execute("insert into person_tags values('p','family',0)")
    ctx.db.commit()
    for page in web.PAGES:
        r = browser.get(page)
        assert r.status_code == 200 and "__NONCE__" not in r.text
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert "unsafe-inline" not in r.headers["content-security-policy"]
    view = browser.get("/api/view").json()
    assert len(view["events"]) == 9 and len(view["actions"]) == 9 and len(view["hooks"]) == 7
    assert len(view["flows"]) == 7 and "csrf" not in view
    assert view["users"][0]["intake_mode"] == "planning"
    plan = next(f for f in view["flows"] if f["action_id"] == "task.plan")
    assert (plan["event_id"], plan["handler"]) == ("plan_confirm", "open_plan")
    assert next(h for h in view["hooks"] if h["handler"] == "open_plan")["mode"] == "local"
    stats = snapshot(ctx.data)
    assert "阿林" not in str(stats) and "private history" not in str(stats)
    assert stats["flows"] == 7 and stats["bound"] == 1


def test_notify_only_has_reports_and_saved_settings_but_no_planning_paths(ctx, browser):
    social_triage.enable(ctx.db, ctx.now)
    ctx.incoming("notice")
    with ctx.db:
        ctx.db.execute("INSERT INTO person_tags VALUES ('p','classmate',0)")
        ctx.db.execute("INSERT INTO person_subscriptions VALUES ('p','plan_confirm',1,NULL)")
        ctx.db.execute(
            """INSERT INTO social_triage(msg_pk,person_id,queued_ms,state,notice,reason)
                          SELECT msg_pk,'p',?,'decided','sent','notice' FROM messages WHERE id='notice'""",
            (ctx.now,),
        )
    view = browser.get("/api/view").json()
    assert view["users"][0]["intake_mode"] == "notify_only"
    assert view["users"][0]["report_allowed"] and not view["flows"]
    assert view["analysis"]["records"][0]["notice"] == "sent"
    assert not view["analysis"]["records"][0]["routes"] and not snapshot(ctx.data)["flows"]
    with ctx.db:
        ctx.db.execute("INSERT INTO person_tags VALUES('p','silent',0)")
    user = browser.get("/api/view").json()["users"][0]
    assert user["intake_mode"] == "notify_only" and user["muted"] and not user["report_allowed"]
    with ctx.db:
        ctx.db.execute("DELETE FROM person_tags WHERE tag_id='classmate'")
        ctx.db.execute("INSERT INTO person_tags VALUES('p','stranger',0)")
    user = browser.get("/api/view").json()["users"][0]
    assert user["intake_mode"] == "excluded" and user["excluded"] and not user["report_allowed"]
    assert "按需通知" in browser.get("/decisions").text


def test_muted_partner_can_create_local_plan_without_reporting(ctx, browser):
    with ctx.db:
        ctx.db.execute("INSERT INTO person_tags VALUES('p','partner',0),('p','silent',0)")
    ctx.incoming("plan", text="明天早上九点在校门口见。")
    with ctx.db:
        pk = ctx.db.execute("SELECT msg_pk FROM messages WHERE id='plan'").fetchone()[0]
        process_message(ctx.db, pk, ctx.now, selected={("plan_confirm", "task.plan", "open_plan")})
    view = browser.get("/api/view").json()
    assert view["users"][0]["intake_mode"] == "planning" and not view["users"][0]["report_allowed"]
    assert any(f["action_id"] == "task.plan" and f["muted"] for f in view["flows"])
    item = browser.get("/api/board-state").json()["items"][0]
    assert item["planned"] and item["kind"] == "task" and item["stage"] == "active"
    assert item["title"].startswith("本地计划")
    assert not ctx.q.jobs()


def test_no_implicit_approval(ctx, browser):
    assert (
        browser.post("/api/preview", json=SEND, headers={"origin": "https://invalid.test"}).status_code
        == 403
    )
    assert browser.post("/api/preview", json=SEND, headers={"x-social-csrf": "bad"}).status_code == 403
    assert browser.post("/api/preview", json={**SEND, "approve": True}).status_code == 400
    assert browser.get("/api/control", headers={"host": "localhost"}).status_code == 403
    uid = browser.post("/api/preview", json=SEND).json()["request_id"]
    assert browser.get("/api/control").json()["pending"][0]["preview"]["text"] == SEND["text"]
    assert not ctx.q.jobs()
    for val in (1, "false", None):
        assert browser.post("/api/decide", json={"request_id": uid, "approve": val}).status_code == 400
    assert (
        browser.post("/api/decide", json={"request_id": uid, "approve": False}).json()["state"]
        == "rejected"
    )
    assert browser.post("/api/decide", json={"request_id": uid, "approve": True}).status_code == 400
    assert not ctx.q.jobs()


def test_expired_request_and_identical_concurrent_accept(ctx, browser):
    req = approvals.stage(ctx.data, AUTO, "social")
    ctx.now += 31000
    with pytest.raises(ValueError):
        approvals.decide(ctx.data, req["request_id"], True)
    assert not ctx.status()["rules"]
    ctx.q.claim()
    uid = approvals.stage(ctx.data, SEND, "social")["request_id"]

    def submit(_):
        try:
            return approvals.decide(ctx.data, uid, True)["state"]
        except ValueError:
            return "denied"

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(pool.map(submit, range(3))) == ["denied", "denied", "queued"]
    assert len(ctx.q.jobs()) == 1 and not ctx.posts


def test_reminder_requires_owner_and_live_receipt(ctx, browser, monkeypatch):
    calls = []
    monkeypatch.setattr(approvals, "apple_status", lambda *_: {"ready": True})

    def submit(*args, **kwargs):
        calls.append(kwargs)
        return {"status": "pending"}

    monkeypatch.setattr(approvals, "create_reminder", submit)
    draft = approvals.stage(
        ctx.data, {"op": "reminder", "title": "私有标题", "due_ms": ctx.now + 80000}, "social"
    )
    assert not calls
    uid = draft["request_id"]
    assert (
        browser.post("/api/decide", json={"request_id": uid, "approve": True}).json()["state"]
        == "issued"
    )
    assert len(calls) == 1
    monkeypatch.setattr(approvals, "reminder_status", lambda *_: {"status": "created"})
    assert approvals.inspect(ctx.data, uid)["state"] == "created"
    assert browser.post("/api/decide", json={"request_id": uid, "approve": True}).status_code == 400
    assert len(calls) == 1


def test_private_editors_reuse_validated_management_only(ctx, browser):
    for path in ("relationships", "followups"):
        content = browser.get("/control/" + path).text
        assert "仅本机" not in content and "本人私网" in content
        assert "/api/board-" in content and "__NONCE__" not in content
        assert "X-Social-CSRF" in content and "X-Wechat-Dashboard" not in content
    view = browser.get("/api/board-state?scope=relationships").json()
    person = view["people"][0]
    person.update(op="person", tags=["family"], alias="QA")
    assert (
        browser.post("/api/board-change", json=person, headers={"X-Social-CSRF": "bad"}).status_code
        == 403
    )
    assert browser.post("/api/board-change", json=person).json()["ok"]
    assert browser.get("/api/view").json()["users"][0]["alias"] == "QA"
    assert browser.post("/api/board-change", json=SEND).status_code == 400
    assert not ctx.q.jobs() and not ctx.posts


def test_combined_relationships_unique_paths(ctx, browser):
    with ctx.db:
        ctx.db.execute(
            "INSERT INTO person_tags VALUES ('p','family',0),('p','classmate',0),('p','partner',0)"
        )
    view = browser.get("/api/view").json()
    user = view["users"][0]
    assert set(user["relations"]) == {"家人", "伴侣", "同学"} and "primary_tag" not in user
    assert user["intake_mode"] == "planning"
    flows = view["flows"]
    assert len(flows) == len({(f["event_id"], f["action_id"]) for f in flows}) == 9
    assert sum(f["action_id"] == "task.plan" for f in flows) == 1
