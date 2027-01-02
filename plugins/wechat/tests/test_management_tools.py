"""MCP management end to end with synthetic archives and an inert, separate outbox."""

import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing

import pytest
from starlette.testclient import TestClient
from test_mcp import READER, WRITER, call, request

from beeper_personal import followup_store as board
from beeper_personal.archive import Archive
from beeper_personal.followups import process_message
from beeper_personal.queue import Queue
from beeper_personal.server import http_app

CONTACT = "manage_wechat_contact"
FOLLOWUP = "manage_wechat_followup"
READ = {"list_wechat_contacts", "get_wechat_contact", "list_wechat_rules", "list_wechat_sources"}
WRITE = {CONTACT, FOLLOWUP}
BIND = {"msg_pk": 9, "alias": "新朋友", "tags": ["classmate"]}
MANUAL = {"op": "manual", "kind": "task", "msg_pk": 1, "person_id": "p"}


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "archive.sqlite3"
    with closing(Archive(path)) as store:
        store.db.executescript("""
          INSERT INTO accounts(account_id,network) VALUES ('a','WeChat'),('b','WeChat'),('t','Telegram');
          INSERT INTO chats(account_id,id,kind,active) VALUES
              ('a','d','single',1), ('a','g','group',1), ('a','off','single',0),
              ('b','d','single',1), ('t','d','single',1);
          INSERT INTO people(person_id,alias) VALUES ('p','同名');
          INSERT INTO identities VALUES ('a','same','p',0);
          INSERT INTO person_tags VALUES ('p','family',0),('p','course_team',0);
          INSERT INTO person_subscriptions(person_id,event_id,enabled) VALUES ('p','plan_confirm',0);
          INSERT INTO messages(msg_pk,account_id,chat_id,id,ts,timestamp,is_sender,kind,text,
                               sender_id,sender_name,deleted) VALUES
              (1,'a','d','1',100,'now',0,'TEXT','历史正文','same','同名',0),
              (2,'a','d','2',200,'now',0,'TEXT','今天几点？','same','同名',0),
              (3,'a','d','3',300,'now',1,'TEXT','本人','me','本人',0),
              (4,'a','d','4',400,'now',NULL,'TEXT','方向未知','unknown','未知',0),
              (5,'a','d','5',500,'now',0,'TEXT','已删除','same','同名',1),
              (6,'a','d','6',600,'now',0,'TEXT','已隐藏','same','同名',2),
              (7,'a','g','7',700,'now',0,'TEXT','群会话','same','同名',0),
              (8,'t','d','8',800,'now',0,'TEXT','其他平台','same','同名',0),
              (9,'b','d','1',900,'now',0,'TEXT','另一个账号','same','同名',0),
              (10,'a','off','10',1000,'now',0,'TEXT','停用账号','inactive','停用',0),
              (11,'a','d','11',1100,'now',0,'REACTION','回应','same','同名',0),
              (12,'a','d','12',1200,'now',0,'NOTICE','系统通知','same','同名',0);
        """)
    yield path
    with board.connect(path) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    # None of the management flows, including confirmation, may create a send preview or job.
    q = Queue(path.with_name("outbox.sqlite3"))
    assert not q.jobs() and not q.history()
    with q.db() as db:
        assert not db.execute("SELECT 1 FROM drafts").fetchone()


def gateway(path, allowed=("WeChat",)):
    q = Queue(path.with_name("outbox.sqlite3"))
    return TestClient(http_app(None, q, set(allowed), READER, WRITER), base_url="http://127.0.0.1:8000")


@pytest.fixture
def client(archive):
    with gateway(archive) as c:
        yield c


def preview(c, tool, args):
    draft = call(c, tool, **args)
    assert draft["preview"] is True and draft["confirmation_token"]
    assert draft["changes"] and draft["expires_ms"] > board.milliseconds()
    return draft


def confirmation(draft, args):
    return {**args, "preview": False, "confirmation_token": draft["confirmation_token"]}


def apply(c, tool, args):
    draft = preview(c, tool, args)
    result = call(c, tool, **confirmation(draft, args))
    assert result["ok"] is True and result["preview"] is False
    return result


def info(c):
    return call(c, "get_wechat_contact", READER, person_id="p")


def test_tools_only_registered_for_authorized_platform_and_role(archive):
    for allowed in ({"WeChat"}, {"Telegram"}):
        with gateway(archive, allowed) as c:
            for token in (READER, WRITER):
                tools = {t["name"]: t for t in request(c, token).json()["result"]["tools"]}
                expected = READ | WRITE if token == WRITER else READ
                assert tools.keys() & (READ | WRITE) == (expected if "WeChat" in allowed else set())
                for name in tools.keys() & (READ | WRITE):
                    assert tools[name]["annotations"]["readOnlyHint"] is (name in READ)
                if not (tools.keys() & WRITE):
                    call(c, CONTACT, token, fail=True, **BIND)
                    call(c, FOLLOWUP, token, fail=True, **MANUAL)


def test_contact_views_deduplicate_by_account_and_sender_without_chat_bodies(client):
    contacts = call(client, "list_wechat_contacts", READER, q="同名")
    assert contacts["total"] == 2
    assert {row["status"] for row in contacts["contacts"]} == {"bound", "unbound"}
    assert "历史正文" not in json.dumps(contacts, ensure_ascii=False)
    unbound = call(client, "list_wechat_contacts", READER, status="unbound")
    assert [row["msg_pk"] for row in unbound["contacts"]] == [9]
    assert (
        unbound["contacts"][0]["intake_mode"] == "excluded"
        and not unbound["contacts"][0]["report_allowed"]
    )
    tagged = call(client, "list_wechat_contacts", READER, tag="course_team")
    assert [row["person_id"] for row in tagged["contacts"]] == ["p"]
    assert call(client, "list_wechat_contacts", READER, tag="partner")["total"] == 0
    assert call(client, "list_wechat_contacts", READER, limit=1)["next_offset"] == 1
    assert call(client, "list_wechat_contacts", READER, offset=1)["next_offset"] is None
    call(client, "get_wechat_contact", READER, person_id="missing", fail=True)
    rules = call(client, "list_wechat_rules", READER)
    assert set(rules["relation_tags"]) == {
        "classmate",
        "friend",
        "close_friend",
        "leader",
        "family",
        "partner",
        "merchant",
        "stranger",
    }
    policy = rules["inbox_policy"]
    assert policy["relation_modes"] == {
        "family": "planning",
        "partner": "planning",
        "classmate": "notify_only",
        "friend": "notify_only",
        "close_friend": "notify_only",
        "leader": "notify_only",
        "merchant": "excluded",
        "stranger": "excluded",
    }
    assert policy["default_mode"] == "notify_only"
    assert policy["exclusion_scope"] == "any_tag" and policy["exclusion_tags"] == [
        "merchant",
        "stranger",
    ]
    assert policy["relationship_model"] == "unordered_set"
    assert policy["exclusive_tags"]["stranger"]["compatible_with"] == ["silent"]
    assert policy["merge"]["tag_wait_ms"] == "min_non_null"
    assert not policy["personal_includes_grant_planning"]
    assert policy["manual_followups_allowed"]
    assert not policy["muted"]["report_allowed"] and policy["muted"]["preserves_local_analysis"]
    assert not policy["modes"]["notify_only"]["auto_create"]
    assert not policy["modes"]["excluded"]["analyze"] and not policy["modes"]["excluded"]["may_report"]
    plan = next(e for e in rules["events"] if e["event_id"] == "plan_confirm")
    assert {"action_id": "task.plan", "handler": "open_plan"} in plan["actions"]
    assert {t["tag_id"] for t in rules["tags"]} >= {"silent", "course_team"}
    assert {e["event_id"] for e in rules["events"]} >= {"reply_needed", "material_request"}
    full = info(client)
    assert full["intake_mode"] == full["contact"]["intake_mode"] == "planning"
    assert full["report_allowed"] and full["configured_event_ids"] == full["effective_event_ids"]
    assert full["contact"]["relations"] == ["family"]
    assert set(full["contact"]["tags"]) == {"family", "course_team"}
    assert (
        full["subscriptions"]
        == call(client, "list_wechat_rules", READER, person_id="p")["subscriptions"]
    )
    effective = {e["event_id"]: e for e in full["subscriptions"]}
    assert effective["reply_needed"]["wait_ms"] == 3_600_000
    assert effective["material_request"]["tag_ids"] == ["course_team"]
    assert effective["material_request"]["wait_ms"] == 7_200_000
    assert not effective["plan_confirm"]["enabled"]


@pytest.mark.parametrize(("tag", "name"), [("merchant", "商家"), ("stranger", "陌生人")])
def test_group_exclusions_override_individual_subscriptions(client, archive, tag, name):
    catalog = call(client, "list_wechat_rules", READER)
    excluded = {t["tag_id"]: t["name"] for t in catalog["tags"] if t["excludes_triage"]}
    assert excluded == {"merchant": "商家", "stranger": "陌生人"}
    assert not any(excluded.keys() & set(event["tag_ids"]) for event in catalog["events"])

    created = apply(client, CONTACT, {**BIND, "tags": [tag]})["after"]
    assert created["triage_excluded"] and created["contact"]["tags"] == [tag]
    assert created["intake_mode"] == "excluded" and not created["report_allowed"]
    assert not any(s["configured"] for s in created["subscriptions"])
    bound = call(client, "list_wechat_contacts", READER, tag=name)["contacts"]
    assert len(bound) == 1 and bound[0]["triage_excluded"] and bound[0]["relations"] == [tag]

    old = info(client)["contact"]
    updated = apply(
        client,
        CONTACT,
        {
            "person_id": "p",
            "rule_version": old["rule_version"],
            "tags": [*old["tags"], tag] if tag == "merchant" else [tag, "silent"],
            "include": ["reply_needed"],
        },
    )["after"]
    assert updated["triage_excluded"] and updated["effective_event_ids"] == []
    assert tag in updated["contact"]["relations"]
    assert any(s["configured"] and s["override"] == "include" for s in updated["subscriptions"])
    assert not any(s["enabled"] for s in updated["subscriptions"])
    with board.connect(archive, write=True) as db:
        db.execute("BEGIN IMMEDIATE")
        process_message(db, 2, 200)
        for table in ("episodes", "followups", "business_events", "timer_jobs"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
    restored = apply(
        client,
        CONTACT,
        {
            "person_id": "p",
            "rule_version": updated["contact"]["rule_version"],
            "tags": old["tags"],
        },
    )["after"]
    assert not restored["triage_excluded"] and "reply_needed" in restored["effective_event_ids"]
    assert restored["contact"]["include"] == ["reply_needed"]
    manual = apply(
        client, FOLLOWUP, {**MANUAL, "person_id": created["contact"]["person_id"], "msg_pk": 9}
    )
    assert manual["after"]["state"] == "pending"
    still_excluded = call(
        client, "get_wechat_contact", READER, person_id=created["contact"]["person_id"]
    )
    assert not still_excluded["configured_event_ids"] and still_excluded["triage_excluded"]


@pytest.mark.parametrize("extra", [[], ["course_team", "shared_plans"]])
def test_groups_and_personal_exceptions_do_not_grant_planning(client, extra):
    prior = info(client)["contact"]
    apply(
        client,
        CONTACT,
        {
            "person_id": "p",
            "rule_version": prior["rule_version"],
            "tags": ["classmate", *extra],
            "include": ["plan_confirm"],
            "exclude": [],
        },
    )
    contact = info(client)
    assert contact["contact"]["relations"] == ["classmate"]
    assert contact["intake_mode"] == contact["contact"]["intake_mode"] == "notify_only"
    assert contact["report_allowed"] and not contact["triage_excluded"]
    assert "plan_confirm" in contact["configured_event_ids"] and not contact["effective_event_ids"]
    assert any(s["configured"] for s in contact["subscriptions"])
    assert not any(s["enabled"] for s in contact["subscriptions"])
    assert (
        call(client, "list_wechat_contacts", READER, status="bound")["contacts"][0]["intake_mode"]
        == "notify_only"
    )
    assert call(client, "list_wechat_rules", READER, person_id="p")["intake_mode"] == "notify_only"
    assert apply(client, FOLLOWUP, MANUAL)["after"]["state"] == "pending"


def test_history_and_mutations_reject_ineligible_and_unrelated_records(client):
    def sources(**args):
        return call(client, "list_wechat_sources", READER, person_id="p", **args)

    assert [m["msg_pk"] for m in sources()["messages"]] == [2, 1]
    assert sources(limit=1)["next_offset"] == 1
    assert sources(offset=1)["messages"][0]["preview"] == "历史正文"
    assert [m["msg_pk"] for m in sources(q="几点")["messages"]] == [2]
    for pk in range(3, 13):
        call(client, FOLLOWUP, fail=True, **{**MANUAL, "msg_pk": pk})
        if pk != 9:
            call(client, CONTACT, fail=True, **{**BIND, "msg_pk": pk})
    for extra in (
        {"tags": ["course_team"]},
        {"tags": ["bad"]},
        {"include": ["bad"]},
        {"include": ["check_in"], "exclude": ["check_in"]},
        {"wait_minutes": 0},
    ):
        call(client, CONTACT, fail=True, **{**BIND, **extra})
    call(client, FOLLOWUP, fail=True, op="send_message")
    call(client, CONTACT, fail=True, **{**BIND, "msg_pk": 1})


@pytest.mark.parametrize("tool,args", [(CONTACT, BIND), (FOLLOWUP, MANUAL)])
def test_missing_expired_cross_tool_or_changed_confirmation_is_rejected(
    client, archive, monkeypatch, tool, args
):
    now = board.milliseconds()
    monkeypatch.setattr(board, "milliseconds", lambda: now)
    draft = preview(client, tool, args)
    apply_args = confirmation(draft, args)
    call(client, tool, READER, fail=True, **apply_args)
    call(client, tool, fail=True, **args, preview=False)
    call(client, tool, fail=True, **args, preview=False, confirmation_token="incorrect")
    other, other_args = (CONTACT, BIND) if tool == FOLLOWUP else (FOLLOWUP, MANUAL)
    call(client, other, fail=True, **confirmation(draft, other_args))
    changed = {"muted": True} if tool == CONTACT else {"kind": "reply"}
    call(client, tool, fail=True, **{**apply_args, **changed})
    draft = preview(client, tool, args)
    now = draft["expires_ms"] + 1
    call(client, tool, fail=True, **confirmation(draft, args))
    with board.connect(archive) as db:
        assert db.execute("SELECT count(*) FROM people").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM followups").fetchone()


def _confirm_from_new_process(path, tool, args):
    with gateway(path) as c:
        return call(c, tool, **args)


def test_durable_confirmation_is_single_use_and_binding_does_not_replay_history(client, archive):
    draft = preview(client, CONTACT, BIND)
    args = confirmation(draft, BIND)
    with board.connect(archive) as db:
        assert not db.execute("SELECT 1 FROM identities WHERE account_id='b'").fetchone()
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as worker:
        result = worker.submit(_confirm_from_new_process, archive, CONTACT, args).result(timeout=30)
    assert result["ok"] and result["person_id"] != "p"
    call(client, CONTACT, fail=True, **args)
    assert call(client, "list_wechat_contacts", READER, status="unbound")["total"] == 0
    with board.connect(archive) as db:
        assert dict(
            db.execute("SELECT account_id,person_id FROM identities WHERE sender_id='same'")
        ) == {
            "a": "p",
            "b": result["person_id"],
        }
        assert not db.execute("SELECT 1 FROM followups").fetchone()
        assert not db.execute("SELECT 1 FROM message_work").fetchone()


def test_rule_change_updates_wait_once_and_rejects_stale_previews(client, archive):
    with board.connect(archive, write=True) as db, db:
        process_message(db, 2, 200)
    contact = info(client)["contact"]
    target = {"person_id": "p", "rule_version": contact["rule_version"]}
    changes = {**target, "wait_minutes": 15, "muted": True}
    draft = preview(client, CONTACT, changes)
    stale = preview(client, CONTACT, {**target, "alias": "旧版本覆盖"})
    assert draft["affected_followups"] == 1
    before = board_snapshot(archive)
    assert before == [(1, "pending", 3_600_200)]
    call(client, CONTACT, **confirmation(draft, changes))
    call(client, CONTACT, fail=True, **confirmation(draft, changes))
    call(client, CONTACT, fail=True, **confirmation(stale, {**target, "alias": "旧版本覆盖"}))
    assert board_snapshot(archive) == [(2, "pending", 900_200)]
    updated = info(client)
    assert updated["contact"]["muted"] and updated["contact"]["wait_minutes"] == 15
    assert updated["intake_mode"] == "planning" and not updated["report_allowed"]
    assert "reply_needed" in updated["effective_event_ids"]
    assert updated["contact"]["tags"] == contact["tags"]
    assert updated["contact"]["exclude"] == ["plan_confirm"]
    assert updated["contact"]["rule_version"] != target["rule_version"]
    apply(
        client,
        CONTACT,
        {
            "person_id": "p",
            "rule_version": updated["contact"]["rule_version"],
            "tags": ["family"],
            "exclude": [],
            "include": ["material_request"],
            "muted": False,
            "wait_minutes": "default",
        },
    )
    reset = info(client)["contact"]
    assert (
        reset["tags"] == ["family"] and reset["include"] == ["material_request"] and not reset["exclude"]
    )
    assert reset["wait_minutes"] is None and not reset["muted"]
    assert board_snapshot(archive) == [(3, "pending", 3_600_200)]


def board_snapshot(path):
    with board.connect(path) as db:
        return [
            tuple(row)
            for row in db.execute("SELECT revision,state,due_ms FROM followups ORDER BY followup_id")
        ]


def test_followup_lifecycle_and_stale_revision(client, archive):
    draft = preview(client, FOLLOWUP, MANUAL)
    assert not board_snapshot(archive)
    fid = call(client, FOLLOWUP, **confirmation(draft, MANUAL))["followup_id"]
    call(client, FOLLOWUP, fail=True, **confirmation(draft, MANUAL))
    assert board_snapshot(archive) == [(1, "pending", None)]
    target = {"followup_id": fid, "revision": 1}
    stale = preview(client, FOLLOWUP, {"op": "dismiss", **target})
    due = board.milliseconds() + 3_600_000
    apply(client, FOLLOWUP, {"op": "reschedule", **target, "due_ms": due})
    call(client, FOLLOWUP, fail=True, **confirmation(stale, {"op": "dismiss", **target}))
    assert board_snapshot(archive) == [(2, "pending", due)]
    for rev, op in enumerate(("snooze", "done", "reopen", "dismiss"), start=2):
        apply(client, FOLLOWUP, {"op": op, "followup_id": fid, "revision": rev})
    assert board_snapshot(archive) == [(6, "dismissed", due)]
    with board.connect(archive) as db:
        assert [
            r[0] for r in db.execute("SELECT reason_code FROM followup_history ORDER BY revision")
        ] == ["manual", "reschedule", "snooze", "done", "reopen", "dismiss"]


def test_merge_and_split_require_separate_confirmations_and_preserve_primary_deadline(client, archive):
    due = board.milliseconds() + 3_600_000
    keep = apply(client, FOLLOWUP, {**MANUAL, "due_ms": due})["followup_id"]
    other = apply(client, FOLLOWUP, {**MANUAL, "msg_pk": 2})["followup_id"]
    merge = {"op": "merge", "followup_id": keep, "revision": 1, "other_id": other, "other_revision": 1}
    draft = preview(client, FOLLOWUP, merge)
    assert board_snapshot(archive) == [(1, "pending", due), (1, "pending", None)]
    call(client, FOLLOWUP, **confirmation(draft, merge))
    assert board_snapshot(archive) == [(2, "pending", due), (2, "dismissed", None)]
    call(client, FOLLOWUP, fail=True, op="reopen", followup_id=other, revision=2)
    split = {"op": "split", "followup_id": keep, "revision": 2, "msg_pk": 2}
    draft = preview(client, FOLLOWUP, split)
    assert len(board_snapshot(archive)) == 2
    new = call(client, FOLLOWUP, **confirmation(draft, split))["followup_id"]
    with board.connect(archive) as db:
        assert [m["msg_pk"] for m in board.detail(db, keep)["messages"]] == [1]
        child = board.detail(db, new)
        assert [m["msg_pk"] for m in child["messages"]] == [2]
        assert child["item"]["stage"] == "review" and child["item"]["due_ms"] is None
    apply(client, FOLLOWUP, {"op": "accept", "followup_id": new, "revision": 1, "due_ms": due + 1000})
    assert board_snapshot(archive) == [
        (3, "pending", due),
        (2, "dismissed", None),
        (2, "pending", due + 1000),
    ]


def test_withdrawal_after_preview_blocks_confirmation(client, archive):
    draft = preview(client, FOLLOWUP, MANUAL)
    with board.connect(archive, write=True) as db, db:
        db.execute("UPDATE messages SET deleted=1,text=NULL WHERE msg_pk=1")
    call(client, FOLLOWUP, fail=True, **confirmation(draft, MANUAL))
    assert not board_snapshot(archive)


def test_consumed_token_is_rejected_even_when_rule_version_does_not_change(client):
    contact = info(client)["contact"]
    unchanged = {"person_id": "p", "rule_version": contact["rule_version"], "muted": contact["muted"]}
    args = confirmation(preview(client, CONTACT, unchanged), unchanged)
    assert call(client, CONTACT, **args)["ok"]
    assert info(client)["contact"] == contact
    call(client, CONTACT, fail=True, **args)


def test_changed_sender_and_changed_source_tail_invalidate_approval(client, archive):
    # Both replacements would be individually eligible. A fresh preview is still required.
    with board.connect(archive, write=True) as db, db:
        db.execute("UPDATE messages SET text=? WHERE msg_pk=1", ("合成消息" * 300 + "旧",))
    bind = preview(client, CONTACT, BIND)
    manual = preview(client, FOLLOWUP, MANUAL)
    with board.connect(archive, write=True) as db, db:
        db.execute("UPDATE messages SET sender_id='changed' WHERE msg_pk=9")
        db.execute("UPDATE messages SET text=? WHERE msg_pk=1", ("合成消息" * 300 + "新",))
    call(client, CONTACT, fail=True, **confirmation(bind, BIND))
    call(client, FOLLOWUP, fail=True, **confirmation(manual, MANUAL))
    assert not board_snapshot(archive)
    assert call(client, "list_wechat_contacts", READER, status="bound")["total"] == 1


def test_other_network_identity_stays_outside_wechat_management(client, archive):
    with board.connect(archive, write=True) as db, db:
        db.execute("INSERT INTO people(person_id,alias) VALUES ('foreign','其他平台联系人')")
        db.execute("INSERT INTO identities VALUES ('t','same','foreign',0)")
        db.execute("INSERT INTO person_tags VALUES ('foreign','family',0)")
        version = next(
            person["rule_version"]
            for person in board.relationships(db)["people"]
            if person["person_id"] == "foreign"
        )
    rows = call(client, "list_wechat_contacts", READER, tag="家人")["contacts"]
    assert [row["person_id"] for row in rows] == ["p"]
    for tool in ("get_wechat_contact", "list_wechat_rules"):
        call(client, tool, READER, fail=True, person_id="foreign")
    assert not call(client, "list_wechat_sources", READER, person_id="foreign")["messages"]
    call(client, CONTACT, fail=True, person_id="foreign", rule_version=version, muted=True)
    call(client, FOLLOWUP, fail=True, op="manual", person_id="foreign", msg_pk=8, kind="task")


def test_changed_impact_requires_a_new_preview_even_when_rules_are_unchanged(client, archive):
    version = info(client)["contact"]["rule_version"]
    change = {"person_id": "p", "rule_version": version, "wait_minutes": 20}
    draft = preview(client, CONTACT, change)
    assert draft["affected_followups"] == 0
    with board.connect(archive, write=True) as db, db:
        process_message(db, 2, 200)
    call(client, CONTACT, fail=True, **confirmation(draft, change))
    assert info(client)["contact"]["rule_version"] == version
    assert preview(client, CONTACT, change)["affected_followups"] == 1
    assert board_snapshot(archive) == [(1, "pending", 3_600_200)]


def test_contact_edit_preserves_per_event_timer_and_detects_concurrent_changes(client, archive):
    original = call(client, "get_wechat_contact", person_id="p")["contact"]
    with board.connect(archive, write=True) as db:
        db.execute("UPDATE person_subscriptions SET wait_ms=900000 WHERE person_id='p'")
        db.commit()
    now = call(client, "get_wechat_contact", person_id="p")["contact"]
    assert now["rule_version"] != original["rule_version"]
    result = apply(
        client, CONTACT, {"person_id": "p", "rule_version": now["rule_version"], "alias": "同学"}
    )
    assert result["after"]["contact"]["event_wait_ms"] == {"plan_confirm": 900000}


@pytest.mark.parametrize(
    "other", ["family", "partner", "classmate", "merchant", "shared_plans", "course_team"]
)
def test_stranger_conflicts_are_atomic_in_both_orders(client, other):
    saved = info(client)
    for tags in (["stranger", other], [other, "stranger"]):
        call(client, CONTACT, **{**BIND, "tags": tags}, fail=True)
        call(
            client,
            CONTACT,
            person_id="p",
            rule_version=saved["contact"]["rule_version"],
            tags=tags,
            fail=True,
        )
        assert info(client) == saved


@pytest.mark.parametrize("relation", ["family", "partner"])
def test_equal_relations_commutative_idempotent_rule_and_shortest_grace(client, relation):
    before = info(client)["contact"]
    for tags in ([relation, "classmate", "classmate"], ["classmate", relation], [relation, "classmate"]):
        after = apply(
            client,
            CONTACT,
            {"person_id": "p", "rule_version": before["rule_version"], "tags": tags, "exclude": []},
        )["after"]
        assert after["contact"]["tags"] == ["classmate", relation]
        assert after["intake_mode"] == "planning" and after["report_allowed"]
        assert len(after["effective_event_ids"]) == len(set(after["effective_event_ids"]))
        reply = next(e for e in after["subscriptions"] if e["event_id"] == "reply_needed")
        assert reply["tag_ids"] == ["classmate", relation]
        assert reply["wait_ms"] == 3600000 and reply["wait_source"] == "tag_minimum"
        if before["tags"] == after["contact"]["tags"]:
            assert before == after["contact"]
        before = after["contact"]
    assert (
        apply(
            client,
            CONTACT,
            {"person_id": "p", "rule_version": before["rule_version"], "tags": ["stranger", "silent"]},
        )["after"]["intake_mode"]
        == "excluded"
    )


def test_all_eleven_tag_subsets_merge_without_order_or_duplicate_effects(archive):
    """Exercise the actual writer and SQL projection for all 2048 choices."""
    from itertools import combinations

    with board.connect(archive, write=True) as db:
        tags = sorted(t[0] for t in db.execute("SELECT tag_id FROM tags"))
        assert len(tags) == 11
        relation_ids = {
            "classmate",
            "friend",
            "close_friend",
            "leader",
            "family",
            "partner",
            "merchant",
            "stranger",
        }
        accepted = 0
        for size in range(len(tags) + 1):
            for subset in combinations(tags, size):
                selected = set(subset)
                previous = board.relationships(db)["people"][0]
                request = {
                    "op": "person",
                    "person_id": "p",
                    "alias": "同名",
                    "tags": list(subset),
                    "rule_version": previous["rule_version"],
                }
                if not selected & relation_ids or (
                    "stranger" in selected and selected - {"stranger", "silent"}
                ):
                    with pytest.raises(ValueError):
                        board.change(db, request)
                    assert board.relationships(db)["people"][0] == previous
                    continue
                accepted += 1
                board.change(db, request)
                first = board.relationships(db)["people"][0]
                assert first["tags"] == sorted(selected)
                assert set(first["relations"]) == selected & relation_ids
                if selected & {"stranger", "merchant"}:
                    assert first["intake_mode"] == "excluded"
                elif selected & {"family", "partner"}:
                    assert first["intake_mode"] == "planning"
                else:
                    assert first["intake_mode"] == "notify_only"
                board.change(
                    db,
                    {
                        **request,
                        "tags": list(reversed(subset)) * 2,
                        "rule_version": first["rule_version"],
                    },
                )
                assert board.relationships(db)["people"][0] == first
                rows = db.execute("SELECT * FROM resolved_subscriptions WHERE person_id='p'").fetchall()
                assert len(rows) == len({r["event_id"] for r in rows})
                assert all(bool(r["muted"]) == ("silent" in selected) for r in rows)
        assert accepted == 1018
