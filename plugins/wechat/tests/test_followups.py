"""Only synthetic records in disposable archives. No Beeper connection."""

from datetime import datetime

import pytest

from beeper_personal.archive import Archive
from beeper_personal.followups import operate, process_message, refresh_policy, tick

T = int(datetime.fromisoformat("2031-01-02T09:50:00+08:00").timestamp() * 1000)
M = 60_000
H = 60 * M


@pytest.fixture
def db(tmp_path):
    arc = Archive(tmp_path / "synthetic.db")
    conn = arc.db
    conn.executescript("""
        INSERT INTO accounts(account_id,network) VALUES ('wx','WeChat'), ('else','Telegram');
        INSERT INTO chats(account_id,id,kind) VALUES
          ('wx','c','single'), ('wx','group','group'), ('else','c','single');
        INSERT INTO people(person_id,alias) VALUES ('p','demo');
        INSERT INTO identities(account_id,sender_id,person_id,enabled_since_ms)
           VALUES ('wx','friend','p',1),('else','friend','p',1);
        INSERT INTO person_tags VALUES ('p','partner',1),('p','classmate',0),('p','family',0);
        UPDATE tag_subscriptions SET wait_ms=7200000 WHERE tag_id='partner';
        BEGIN IMMEDIATE;
    """)
    try:
        yield conn
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.in_transaction
    finally:
        arc.close()


def send(db, text, ts=T, *, own=False, kind="TEXT", account="wx", chat="c", sender="friend", work=True):
    pk = db.execute("SELECT coalesce(max(msg_pk),0)+1 FROM messages").fetchone()[0]
    db.execute(
        "INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,is_sender,kind,text)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (
            account,
            chat,
            str(pk),
            ts,
            datetime.fromtimestamp(ts / 1000).isoformat(),
            "me" if own else sender,
            own,
            kind,
            text,
        ),
    )
    if work:
        process_message(db, pk, ts)
    return pk


def count(db, table):
    return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def item(db, kind="reply"):
    rows = db.execute("SELECT * FROM followups WHERE kind=?", (kind,)).fetchall()
    assert len(rows) == 1
    return rows[0]


def reminder(db):
    return db.execute("SELECT * FROM reminder_links").fetchone()


def action(db, op, now, kind="reply", due=None):
    row = item(db, kind)
    return operate(db, row["followup_id"], row["revision"], op, now, due_ms=due)


def test_aggregate_dedupe_and_preserve_sources(db):
    first = send(db, "能把实验数据发给我吗？")
    process_message(db, first, T + 1)
    send(db, "下午四点前就好", T + M)
    send(db, "哦", T + 91_000)
    assert count(db, "episodes") == 1
    assert count(db, "business_events") == 2
    assert count(db, "action_runs") == 2
    assert count(db, "action_sources") == 3
    assert count(db, "followup_messages") == 4
    reply = item(db)
    assert reply["due_ms"] == T + 2 * H
    assert item(db, "task")["stage"] == "proposal"
    assert tick(db, T + 2 * H - 1) == 0
    assert tick(db, T + 2 * H) == 1
    assert tick(db, T + 2 * H + 1) == 0
    assert reminder(db)["sync_state"] == "simulated"
    assert count(db, "reminder_links") == 1


def test_commitment_converts_existing_proposal_only(db):
    send(db, "能把实验数据发给我吗？")
    send(db, "下午四点前就好", T + M)
    assert tick(db, T + 2 * H) == 1
    outgoing = send(db, "好，我下午四点前发给你。", T + 130 * M, own=True)
    process_message(db, outgoing, T + 130 * M)
    assert item(db)["state"] == "done"
    assert reminder(db)["sync_state"] == "completed"
    task = item(db, "task")
    assert task["stage"] == "active"
    assert task["due_ms"] == T + 370 * M
    assert count(db, "episodes") == 2
    send(db, "好", T + 150 * M, own=True)
    assert item(db, "task")["state"] == "pending"
    assert tick(db, T + 370 * M) == 1
    assert count(db, "reminder_links") == 2
    action(db, "done", T + 380 * M, kind="task")
    assert item(db, "task")["state"] == "done"


def test_scope_and_ordinary_chat(db):
    for kwargs in (
        {"own": True},
        {"own": None},
        {"chat": "group"},
        {"account": "else"},
        {"sender": "other"},
        {"kind": "REACTION"},
        {"kind": "NOTICE"},
        {"kind": "IMAGE"},
    ):
        send(db, "请发一下资料好吗？", **kwargs)
    for text in ("谢谢", "晚安", "收到", "🙌", None):
        send(db, text)
    db.execute("UPDATE identities SET enabled_since_ms=?", (T + 1,))
    send(db, "你几点到？")
    assert not count(db, "followups")
    assert not count(db, "business_events")


def test_cross_segment_preserves_first_wait_and_requires_review(db):
    send(db, "今晚一起吃饭吗？")
    send(db, "你几点回来？", T + 45 * M)
    assert count(db, "episodes") == 2
    assert item(db)["due_ms"] == T + 2 * H
    send(db, "好", T + 46 * M, own=True)
    assert item(db)["stage"] == "review"
    assert tick(db, T + 2 * H) == 0
    assert count(db, "reminder_links") == 0


@pytest.mark.parametrize(
    ("text", "event"),
    [
        ("到宿舍记得说一声。", "check_in"),
        ("能帮我看看周末的票吗？", "errand_request"),
        ("四点前能发一下实验数据吗？", "material_request"),
    ],
)
def test_task_categories_require_acceptance(db, text, event):
    send(db, text)
    assert item(db, "task")["event_id"] == event
    send(db, "好", T + M, own=True)
    assert item(db)["state"] == "done"
    assert item(db, "task")["stage"] == "proposal"
    assert tick(db, T + 3 * H) == 0
    row = action(db, "accept", T + 3 * H, "task")
    assert row["stage"] == "active" and row["due_ms"] is None
    assert not db.execute("SELECT 1 FROM timer_jobs WHERE state='ready'").fetchone()
    with pytest.raises(ValueError):
        action(db, "accept", T + 3 * H, "task")


def test_short_nonanswers_do_not_complete(db):
    send(db, "你几点回来？")
    send(db, "好", T + 10, own=None)
    send(db, "好", T + 20, own=True, kind="REACTION")
    send(db, "[自动回复]好", T + 30, own=True)
    send(db, "今天下雨了", T + 40, own=True)
    assert item(db)["state"] == "pending"
    assert tick(db, T + 2 * H) == 1


def test_timer_checks_outgoing_before_work_item(db):
    send(db, "晚上一起吃饭吗？")
    pk = send(db, "好的", T + M, own=True, work=False)
    assert tick(db, T + 2 * H) == 0
    assert item(db)["state"] == "done"
    process_message(db, pk, T + 3 * H)
    assert count(db, "followup_history") == 2


def test_mute_preserves_local_items_and_outbound(db):
    db.execute("INSERT INTO person_tags VALUES('p','silent',0)")
    send(db, "周二讨论作业行吗？")
    assert item(db)["event_id"] == "plan_confirm"
    assert tick(db, T + 2 * H) == 0
    db.execute("DELETE FROM person_tags WHERE tag_id='silent'")
    refresh_policy(db, "p", T + 2 * H)
    assert tick(db, T + 2 * H) == 1
    db.execute("UPDATE people SET muted=1")
    refresh_policy(db, "p", T + 2 * H)
    assert reminder(db)["sync_state"] == "cancelled"
    assert tick(db, T + 3 * H) == 0


def test_disabled_event_keeps_other_authorized_sources(db):
    send(db, "一起吃饭吗？")
    db.execute("INSERT INTO person_subscriptions VALUES('p','plan_confirm',0,NULL)")
    db.execute("INSERT INTO person_subscriptions VALUES('p','reply_needed',1,0)")
    refresh_policy(db, "p", T + 1)
    assert item(db)["event_id"] == "reply_needed"
    assert item(db)["due_ms"] == T
    assert tick(db, T + 1) == 0
    assert tick(db, T + 90_000) == 1
    db.execute("UPDATE person_subscriptions SET enabled=0")
    refresh_policy(db, "p", T + 2 * M)
    assert reminder(db)["sync_state"] == "cancelled"
    assert tick(db, T + 3 * M) == 0


def test_revisions_restart_and_stable_reminder(db):
    send(db, "问题？")
    fid = item(db)["followup_id"]
    assert tick(db, T + 2 * H) == 1
    uid = reminder(db)["sync_key"]
    action(db, "snooze", T + 2 * H)
    with pytest.raises(ValueError):
        operate(db, fid, 1, "done", T + 2 * H)
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    assert tick(db, T + 149 * M) == 0
    assert tick(db, T + 150 * M) == 1
    assert reminder(db)["sync_key"] == uid
    action(db, "reschedule", T + 151 * M, due=T + 5 * H)
    action(db, "dismiss", T + 152 * M)
    assert tick(db, T + 6 * H) == 0
    action(db, "reopen", T + 6 * H)
    assert tick(db, T + 6 * H) == 1
    assert reminder(db)["sync_key"] == uid
    action(db, "done", T + 6 * H)
    assert count(db, "followup_history") == item(db)["revision"]


def test_quiet_hours_shift_timer_but_preserve_deadline(db):
    send(db, "今晚还有空吗？", T + 12 * H)
    assert tick(db, T + 14 * H) == 0
    assert item(db)["due_ms"] == T + 14 * H
    assert tick(db, T + 22 * H + 9 * M) == 0
    assert tick(db, T + 22 * H + 10 * M) == 1


def test_edit_and_withdraw_source_without_replaying(db):
    pk = send(db, "你几点到？")
    db.execute("UPDATE messages SET edited_at='later',text='谢谢' WHERE msg_pk=?", (pk,))
    process_message(db, pk, T + 1)
    assert item(db)["stage"] == "review"
    process_message(db, pk, T + 2)
    assert count(db, "followup_history") == 2
    db.execute("UPDATE messages SET deleted=1,text=NULL WHERE msg_pk=?", (pk,))
    process_message(db, pk, T + 3)
    assert item(db)["state"] == "dismissed"
    assert tick(db, T + 2 * H) == 0


def test_deleted_by_history_rechecked_at_wake(db):
    send(db, "你几点到？")
    db.execute("UPDATE messages SET deleted=1,text=NULL")
    assert tick(db, T + 2 * H) == 0
    assert item(db)["state"] == "dismissed"


def test_withdraw_auto_answer_but_manual_completion_wins(db):
    send(db, "你要来吗？")
    pk = send(db, "可以", T + 1, own=True)
    assert item(db)["state"] == "done"
    db.execute("UPDATE messages SET deleted=1,text=NULL WHERE msg_pk=?", (pk,))
    process_message(db, pk, T + 2)
    assert item(db)["stage"] == "review"
    assert item(db)["state"] == "pending"
    action(db, "done", T + 3)
    process_message(db, pk, T + 4)
    assert item(db)["state"] == "done"


def test_manual_task_can_reference_pre_binding_source_but_not_a_previous_reply(db):
    send(db, "晚上见吗？")
    send(db, "好的", T + M, own=True, work=False)
    db.execute("UPDATE identities SET enabled_since_ms=?", (T + H,))
    db.execute("UPDATE followup_history SET reason_code='manual',actor='user',changed_ms=?", (T + H,))
    assert tick(db, T + 2 * H) == 1
    assert item(db)["state"] == "pending"


def test_identical_messages_keep_both_archive_ids_and_one_proposal_per_burst(db):
    send(db, "能发一下实验数据吗？")
    send(db, "能发一下实验数据吗？", T + M)
    assert count(db, "messages") == 2
    assert count(db, "followups") == 2
    assert count(db, "followup_messages") == 4
    send(db, "能发一下实验数据吗？", T + 2 * M)
    assert count(db, "followups") == 3


def test_different_requests_get_separate_tasks_even_in_single_burst(db):
    send(db, "能发一下实验数据吗？")
    send(db, "能发一下作业吗？", T + M)
    assert count(db, "followups") == 3
    send(db, "好，我下午四点给你发", T + M + 1, own=True)
    assert item(db)["stage"] == "review"
    assert db.execute("SELECT count(*) FROM followups WHERE stage='proposal'").fetchone()[0] == 2


def test_clear_reply_deadline_and_ambiguous_response(db):
    send(db, "能发一下实验数据吗？")
    send(db, "好，我下午四点给你发", T + M, own=True)
    assert item(db, "task")["due_ms"] == T + 370 * M
    send(db, "明天一起吃饭吗？", T + 2 * M)
    send(db, "我再看看", T + 3 * M, own=True)
    assert (
        db.execute("SELECT stage FROM followups WHERE kind='reply' AND state='pending'").fetchone()[0]
        == "review"
    )


def test_lease_recovery_and_no_interference_with_external_states(db):
    send(db, "晚上一起吃饭吗？")
    db.execute("UPDATE timer_jobs SET state='claimed', lease_until_ms=?", (T + 2 * H + M,))
    assert tick(db, T + 2 * H) == 0
    assert tick(db, T + 2 * H + M) == 1
    db.execute("UPDATE reminder_links SET sync_state='uncertain'")
    action(db, "snooze", T + 2 * H + M)
    assert tick(db, T + 3 * H) == 0
    assert reminder(db)["sync_state"] == "uncertain"


def test_personal_wait_and_manual_deadline_survive_tag_change(db):
    send(db, "晚上一起吃饭吗？")
    db.execute("UPDATE person_tags SET is_primary=0")
    db.execute("UPDATE person_tags SET is_primary=1 WHERE tag_id='family'")
    refresh_policy(db, "p", T + M)
    assert item(db)["due_ms"] == T + H
    action(db, "reschedule", T + M, due=T + 4 * H)
    db.execute("INSERT INTO person_subscriptions VALUES('p','plan_confirm',1,0)")
    refresh_policy(db, "p", T + 2 * M)
    assert item(db)["due_ms"] == T + 4 * H


def test_only_verified_chats_and_accounts_can_claim_timers(db):
    db.execute("INSERT INTO chats(account_id,id,kind) VALUES('wx','d','single')")
    send(db, "可以吗？")
    send(db, "资料交了吗？", chat="d")
    db.execute("UPDATE timer_jobs SET state='claimed',lease_until_ms=?", (T + H,))
    now = T + 2 * H
    assert tick(db, now, verified_chats=set()) == 0
    assert tick(db, now, verified_chats={("else", "c")}) == 0
    assert tick(db, now, verified_chats={("wx", "d")}) == 1
    assert db.execute("SELECT COUNT(*) FROM timer_jobs WHERE state='claimed'").fetchone()[0] == 1
    assert tick(db, now, verified_chats={("wx", "d")}) == 0
    assert tick(db, now, verified_chats={("wx", "c"), ("wx", "d")}) == 1


@pytest.mark.parametrize(
    "text",
    [
        "我明天出发",
        "我已经发了",
        "我不一定能发",
        "我生气会发脾气",
        "我发现另一个问题",
        "我今天不发",
        "我给你打个电话",
        "我想问你什么时候发",
        "可能我下午发",
        "等你发",
        "我尽量下午四点发",
        "自动回复：好，我下午四点发",
    ],
)
def test_do_not_infer_unrelated_or_tentative_promises(db, text):
    send(db, "能发一下实验数据吗？")
    send(db, text, T + M, own=True)
    assert item(db, "task")["stage"] == "proposal"
    assert item(db)["state"] == "pending"


def test_accept_with_explicit_time_survives_policy_change(db):
    send(db, "能发一下实验数据吗？")
    action(db, "done", T + M)
    action(db, "accept", T + M, "task", T + H)
    db.execute("UPDATE person_tags SET is_primary=0")
    db.execute("UPDATE person_tags SET is_primary=1 WHERE tag_id='family'")
    refresh_policy(db, "p", T + 2 * M)
    assert tick(db, T + H - 1) == 0
    assert tick(db, T + H) == 1
    assert item(db, "task")["due_ms"] == T + H
    assert reminder(db)["followup_id"] == item(db, "task")["followup_id"]


def test_reopen_cannot_create_two_pending_replies(db):
    send(db, "能一起吃饭吗？")
    row = action(db, "done", T + M)
    send(db, "要来吗？", T + 2 * M)
    with pytest.raises(ValueError):
        operate(db, row["followup_id"], row["revision"], "reopen", T + 3 * M)
    assert db.execute("SELECT count(*) FROM followups WHERE state='pending'").fetchone()[0] == 1


def test_manually_reviewed_edit_can_be_rescheduled(db):
    pk = send(db, "晚上一起吃饭吗？")
    db.execute(
        "UPDATE messages SET edited_at='2031-01-02T09:50:30+08:00',text='明天一起吃饭吗？' WHERE msg_pk=?",
        (pk,),
    )
    process_message(db, pk, T + M)
    assert item(db)["stage"] == "review"
    action(db, "reschedule", T + 2 * M, due=T + 2 * H)
    assert tick(db, T + 2 * H) == 1


def test_classmate_denied_even_outside_model_workflow(db):
    db.execute("UPDATE person_tags SET is_primary=0")
    db.execute("UPDATE person_tags SET is_primary=1 WHERE tag_id='classmate'")
    send(db, "帮我取快递，明天下午三点见，行吗？")
    msg = send(db, "帮我拿文件", work=False)
    process_message(db, msg, T, selected={("plan_confirm", "task.plan", "open_plan")})
    assert not count(db, "followups") and not count(db, "action_runs") and not count(db, "timer_jobs")


def test_old_task_proposal_not_promoted_by_inference_after_group_change(db):
    send(db, "能把实验数据发给我吗？")
    db.execute("UPDATE person_tags SET is_primary=0")
    db.execute("UPDATE person_tags SET is_primary=1 WHERE tag_id='classmate'")
    send(db, "好，我下午四点前发给你。", T + M, own=True)
    assert item(db, "task")["stage"] == "proposal"
    action(db, "accept", T + 2 * M, "task", T + H)
    assert item(db, "task")["stage"] == "active"
