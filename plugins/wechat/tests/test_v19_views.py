"""Owner-only local projections and public, scoped diagnostics on a synthetic DB."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import test_management_tools as tools
import test_scheduler_views as views
from test_mcp import READER, WRITER, call

from beeper_personal import followup_store as store
from beeper_personal import (
    social_buffer,
    social_digest,
    social_lifecycle,
    social_scheduler,
    social_triage,
    social_view,
    social_web,
)

archive = tools.archive
owner = views.owner


@pytest.fixture
def updated(archive):
    now = store.milliseconds()
    with store.connect(archive, write=True) as db, db:
        social_triage.enable(db, now - 60_000)
        social_buffer.install(db, now - 60_000)
        social_digest.configure(db, now - 60_000, mode="telegram")
        db.execute("UPDATE messages SET ts=? WHERE msg_pk=2", (now,))
        message = db.execute("SELECT * FROM messages WHERE msg_pk=2").fetchone()
        social_lifecycle.capture(db, message, now)
    return now


def test_owner_only_digest_and_query_boundaries(archive, owner, updated, monkeypatch):
    page = owner.get("/digest")
    assert page.status_code == 200 and "社交日报" in page.text
    assert "unsafe-inline" not in page.headers["content-security-policy"]
    response = owner.get("/api/digest")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["mode"] == "telegram" and body["hour"] == 22 and body["state"] == "preview"
    assert body["counts"]["inbound"] == body["counts"]["pending"] == 1
    assert "同名" in body["items"][0]["title"]
    assert "今天几点" not in response.text and "csrf" not in body
    day = body["day"]
    assert owner.get(f"/api/digest?day={day}").json()["items"] == body["items"]
    for query in ("private=true", "day=not-a-date", "day=9999-01-01", f"day={day}&day={day}"):
        assert owner.get("/api/digest?" + query).status_code == 400
    assert owner.post("/api/digest", json={}).status_code == 404
    assert owner.get("/api/digest", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    monkeypatch.setattr(social_web, "allowed", lambda *_: False)
    assert owner.get("/digest").status_code == owner.get("/api/digest").status_code == 403
    with store.connect(archive) as db:
        for table in (
            "social_digest_reports",
            "social_digest_feedback",
            "social_grants",
            "social_effects",
        ):
            assert not db.execute("SELECT 1 FROM " + table).fetchall()


@pytest.mark.parametrize("token", [READER, WRITER])
def test_digest_tools_return_same_minimal_readonly_report(
    archive, updated, token, tmp_path, monkeypatch
):
    with tools.gateway(archive) as api:
        plain = call(api, views.RULES, token)
        assert plain["buffer_enabled"] and "digest" not in plain
        report = call(api, views.RULES, token, digest=True)
        for args in (
            {"day": "2025-01-01"},
            {"digest": True, "scheduler": True},
            {"digest": True, "person_id": "p"},
            {"digest": True, "day": "9999-01-01"},
        ):
            call(api, views.RULES, token, fail=True, **args)
    assert set(report) == {"digest"}
    assert set(report["digest"]["items"][0]) == {"kind", "status", "number", "last_ms", "due_ms"}
    assert "同名" not in json.dumps(report, ensure_ascii=False)
    path = Path(__file__).resolve().parents[1] / "hermes/profile/social_ops.py"
    spec = importlib.util.spec_from_file_location("synthetic_social_ops", path)
    hermes = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(hermes)
    hermes.LOCAL = archive.parent
    stable = hermes.social_decisions(digest=True, day=report["digest"]["day"])
    for item in (stable, report):
        item["digest"].pop("through_ms")
    assert stable == report
    with pytest.raises(ValueError):
        hermes.social_decisions(msg_pk=2, digest=True)
    with pytest.raises(ValueError):
        hermes.social_decisions(day=report["digest"]["day"])


@pytest.mark.parametrize(
    ("tag", "mode", "profile_mode"),
    [
        ("friend", "review", "notify_only"),
        ("close_friend", "close", "notify_only"),
        ("family", "close", "planning"),
        ("classmate", "review", "notify_only"),
        ("merchant", "filter", "excluded"),
        ("stranger", "archive", "excluded"),
    ],
)
def test_contact_progress_respects_policy_and_redaction(
    archive, owner, updated, tag, mode, profile_mode
):
    with store.connect(archive, write=True) as db, db:
        db.execute("DELETE FROM person_tags WHERE person_id='p'")
        db.execute("INSERT INTO person_tags VALUES('p',?,0)", (tag,))
    board = owner.get("/api/board-state?scope=relationships").json()
    assert board["buffer_enabled"]
    view = owner.get("/api/view").json()
    assert view["buffer_enabled"]
    contact = view["users"][0]
    assert contact["analysis_progress"]["mode"] == mode
    assert contact["intake_mode"] == profile_mode
    assert contact["report_allowed"] == (mode == "close")
    assert owner.get("/api/lifecycle").json()["buffer_enabled"]
    for path in ("/control/relationships", "/control/followups"):
        assert "close_friend" in owner.get(path).text and "friend" in owner.get(path).text
    stats = social_view.snapshot(archive.parent)
    assert stats["tags"]["一般朋友"] == int(tag == "friend")
    assert stats["tags"]["特别好友"] == int(tag == "close_friend")
    assert "同名" not in str(stats) and "latest_message_ms" not in str(stats)
    with tools.gateway(archive) as api:
        user = call(api, "get_wechat_contact", READER, person_id="p")
        direct = call(api, "list_wechat_rules", READER, person_id="p")
        entry = call(api, "list_wechat_contacts", READER, tag=tag)["contacts"][0]
        assert entry["analysis_mode"] == user["analysis_mode"] == mode
        assert entry["report_allowed"] == user["report_allowed"] == contact["report_allowed"]
        progress = user["analysis_progress"]
        assert progress == direct["analysis_progress"] and progress["mode"] == mode
        assert progress["latest_message_ms"] == (None if mode == "filter" else updated)
        assert progress["last_analyzed_ms"] is None
        assert not {"latest_pk", "analyzed_pk"} & progress.keys()


def test_local_audit_uses_local_processing_label_and_no_authorization(archive, owner):
    now = store.milliseconds()
    with store.connect(archive, write=True) as db:
        social_triage.enable(db, now - 60_000)
        with db:
            db.execute("DELETE FROM person_tags WHERE person_id='p'")
            db.execute("INSERT INTO person_tags VALUES('p','friend',0)")
            social_buffer.install(db, now - 60_000)
            db.execute("UPDATE messages SET ts=? WHERE msg_pk=2", (now,))
            social_lifecycle.capture(
                db, db.execute("SELECT * FROM messages WHERE msg_pk=2").fetchone(), now
            )
        social_scheduler.tick(db, now)
        social_lifecycle.reconcile(db, now)
    audit = owner.get("/api/audit?mode=live&msg_pk=2").json()
    assert audit["detail"]["engine"] == "local" and not audit["automatic_writes"]
    assert not audit["detail"]["policy"]["grants"]
    assert "本地处理 · 未调用 AI" in owner.get("/audit").text
    row = owner.get("/api/scheduler").json()["rows"][0]
    assert row["analysis_state"] == "local" and row["mode"] == "review"
    assert row["last_analyzed_ms"] is None
    assert not owner.get("/api/lifecycle").json()["effects"]
