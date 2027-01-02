"""End-to-end synthetic arrivals without credentials, network model or real reports."""

import json

import pytest
from test_wechat_listener import KEY, drain, message

from beeper_personal import social_triage as tr
from beeper_personal.migration import business_counts

pytest_plugins = ("test_wechat_listener",)
SKIP = {"routes": [], "report": "none"}
TASK = {"event": "material_request", "action": "task.suggest_material", "hook": "suggest_task"}
REPLY = {"event": "material_request", "action": "reply.open", "hook": "open_reply"}


@pytest.fixture
def engine(ctx):
    a, api, s, now, person = ctx
    clock = lambda: now[0] * 1000
    tr.enable(a.db, clock())
    decisions = []
    sent = []

    def receive(*rows):
        api.items[:0] = rows
        s.inbox.notify(KEY, [r["id"] for r in rows])
        a.upsert(KEY, rows)
        drain(s)

    def decide(choice=SKIP):
        def analyze(data):
            assert not a.db.in_transaction
            decisions.append(data)
            return choice(data) if callable(choice) else choice

        return tr.decide_one(a.db, clock=clock, analyze=analyze)

    def deliver():
        def send(payload):
            assert not a.db.in_transaction
            sent.append(payload)
            return {"ok": True, "status": "sent", "mirrored": True}

        return tr.deliver_one(a.db, clock=clock, send=send)

    from types import SimpleNamespace

    return SimpleNamespace(
        db=a.db,
        now=now,
        clock=clock,
        person=person,
        receive=receive,
        decide=decide,
        deliver=deliver,
        decisions=decisions,
        sent=sent,
        records=lambda: tr.overview(a.db)["records"],
        sync=s,
    )


def test_social_controls_each_route_and_default_silence(engine):
    t = engine
    t.receive(message("a", "可以发我课件吗？"))
    assert t.decide() and not t.deliver() and t.records()[0]["routes"] == []
    assert not t.db.execute("select * from followups").fetchall()
    t.receive(message("b", "麻烦资料", 1))
    assert t.decide({"routes": [TASK], "report": "none"}) and not t.deliver()
    assert t.records()[0]["routes"] == [TASK]
    assert [tuple(r) for r in t.db.execute("select kind,stage from followups")] == [("task", "proposal")]
    t.receive(message("b", "麻烦资料", 1))
    assert not t.decide()
    assert len(t.decisions) == 2 and t.sent == []
    assert all(
        set(c) == {"intake_mode", "received_at", "text", "kind", "options", "tags", "pending_reply"}
        for c in t.decisions
    )
    assert "小林" not in str(t.decisions) and "麻烦资料" not in str(t.records())
    assert business_counts(t.db)["social_triage"] == 2


@pytest.mark.parametrize(
    "tags", [("merchant", "family"), ("partner", "merchant"), ("stranger",), ("stranger", "silent")]
)
def test_exclusion_and_inflight_change(engine, tags):
    t = engine
    t.receive(message("a", "你能把资料发给我吗？"))

    def analyze(_):
        classify(t, *tags)
        return {"routes": [TASK, REPLY], "report": "urgent"}

    assert t.decide(analyze)
    assert t.records()[0]["state"] == "skipped"
    t.receive(message("b", "明天见吗？", 1))
    assert not t.decide() and not t.deliver()
    assert not t.db.execute("select * from followups").fetchall()
    assert not t.db.execute("select * from message_work where state!='done'").fetchall()


@pytest.mark.parametrize("reason", ["urgent", "decision", "deadline", "risk"])
def test_important_only_owner_notice_dedup(engine, reason):
    t = engine
    decision = {"routes": [REPLY, TASK], "report": reason}
    t.receive(message("a", "不要转发的原文，请发我材料"))
    assert t.decide(decision) and t.deliver() and not t.deliver()
    assert len(t.sent) == 1 and tr.REASONS[reason] in t.sent[0]["text"]
    assert "不要转发" not in str(t.sent)
    assert "小林" in t.sent[0]["text"] and "跟进 #" in t.sent[0]["text"]
    assert t.records()[0]["mirrored"] == 1
    t.now[0] += 10
    t.receive(message("b", "快点", 10))
    assert t.decide(decision) and t.deliver() and len(t.sent) == 1
    assert t.records()[0]["notice"] == "suppressed"


@pytest.mark.parametrize("cause", ["reply", "muted", "removed", "retag", "stale", "dismiss"])
def test_recheck_before_delivery(engine, cause):
    t = engine
    t.receive(message("a", "你能发我课件吗？"))
    assert t.decide({"routes": [REPLY], "report": "deadline"})
    if cause == "reply":
        t.receive(message("b", "好", 1, isSender=True, senderID="me"))
    elif cause == "muted":
        with t.db:
            t.db.execute("update people set muted=1")
    elif cause == "removed":
        t.sync.store.delete(KEY, ["a"])
    elif cause == "retag":
        classify(t, "stranger")
    elif cause == "stale":
        t.now[0] += 7 * 3600
    else:
        with t.db:
            t.db.execute("UPDATE followups SET state='dismissed',revision=revision+1")
    assert t.deliver() and not t.sent
    assert t.records()[0]["notice"] == "suppressed"


def test_self_answer_and_replay_wait_for_analysis(engine):
    t = engine
    t.now[0] += 2
    t.receive(
        message("a", "你可以发资料给我吗？"),
        message("b", "好，我下午四点前发给你。", 1, isSender=True, senderID="me"),
    )
    assert t.decide({"routes": [REPLY, TASK], "report": "decision"})
    assert t.deliver() and not t.sent
    drain(t.sync)
    assert not t.decide()
    assert (
        t.db.execute("select count(*) from followups where kind='reply' and state='pending'").fetchone()[
            0
        ]
        == 0
    )
    assert (
        t.db.execute("select count(*) from followups where kind='task' and stage='active'").fetchone()[0]
        == 1
    )


def test_disabled_subscriptions_still_analyzed(engine):
    t = engine
    with t.db:
        t.db.execute("delete from tag_subscriptions")
    t.receive(message("a", "普通消息"))
    assert t.decide() and not t.decisions[0]["options"]


def test_explicit_restart_boundary_and_filters(engine):
    t = engine
    start = t.clock()
    t.now[0] += 2
    tr.enable(t.db, t.clock())
    assert tr.since(t.db) == start
    t.receive(
        message("x", "自己的消息", isSender=True, senderID="me"),
        message("y", "未绑定", senderID="other"),
        message("z", "系统", type="NOTICE"),
        message("q", "表情", type="REACTION"),
        message("u", "方向不明", isSender=None),
        message("m", "", 1, type="IMAGE"),
        message("d", "已撤回", isDeleted=True),
    )
    assert t.decide() and not t.decide()
    assert len(t.decisions) == 1 and t.decisions[0]["kind"] == "IMAGE"
    assert not t.sent


def test_stale_lease_recovers_and_lost_delivery_does_not_retry(engine):
    t = engine
    t.receive(message("a", "发资料"))
    with t.db:
        t.db.execute("UPDATE social_triage SET state='running',next_ms=?", (t.clock() + 10000,))
    assert not t.decide()
    t.now[0] += 12
    assert t.decide({"routes": [], "report": "risk"})

    def fail(_):
        raise TimeoutError

    assert tr.deliver_one(t.db, clock=t.clock, send=fail)
    assert not t.deliver() and t.records()[0]["notice"] == "unknown"


def test_retracted_inflight_and_old_history(engine):
    t = engine
    t.receive(message("a", "撤回我"))
    t.sync.store.delete(KEY, ["a"])
    assert t.decide() and t.records()[0]["state"] == "skipped" and not t.decisions
    t.receive(message("old", "你好吗？", -10))
    assert not t.decide()


def test_bad_output_never_delivers_or_injects(engine):
    t = engine
    t.receive(message("a", "普通闲聊"))
    for selection in (
        {"routes": [dict(TASK, hook="shell")], "report": "urgent"},
        {"routes": [], "report": "urgent", "command": "send"},
        {
            "routes": [{"event": "check_in", "action": "reply.open", "hook": "open_reply"}],
            "report": "urgent",
        },
    ):
        assert t.decide(selection)
        t.now[0] += 31
    assert t.records()[0]["state"] == "fallback" and not t.deliver()
    assert not t.db.execute("select * from action_runs").fetchall()
    assert "普通闲聊" not in json.dumps(t.records(), ensure_ascii=False)


def test_confirmed_not_posted_can_retry_and_rechecks_mute(engine):
    t = engine
    t.receive(message("a", "消息"))
    assert t.decide({"routes": [], "report": "urgent"})
    assert tr.deliver_one(t.db, clock=t.clock, send=lambda _: {"ok": False, "status": "unavailable"})
    assert not t.deliver()
    t.now[0] += 35
    with t.db:
        t.db.execute("update people set muted=1")
    assert t.deliver() and not t.sent and t.records()[0]["notice"] == "suppressed"


def test_triage_readonly_and_user_filter_catalogue(engine, tmp_path):
    from beeper_personal.social_view import project, snapshot

    t = engine
    t.receive(message("a", "不重复正文"))
    t.decide({"routes": [REPLY], "report": "none"})
    view = project(tmp_path)
    assert len(view["analysis"]["records"]) == 1
    assert "不重复正文" not in str(view) and "小林" not in str(snapshot(tmp_path))
    assert {"商家", "陌生人"} <= set(view["groups"])
    with t.db:
        t.db.execute("insert into person_tags values (?,'merchant',0)", (t.person,))
    view = project(tmp_path)
    assert not view["flows"] and view["users"][0]["excluded"]


PLAN = {"event": "plan_confirm", "action": "task.plan", "hook": "open_plan"}


def classify(t, *tags):
    with t.db:
        t.db.execute("DELETE FROM person_tags WHERE person_id=?", (t.person,))
        t.db.executemany("INSERT INTO person_tags VALUES(?,?,0)", [(t.person, tag) for tag in tags])


def assert_no_automation(t):
    for table in ("followups", "action_runs", "business_events", "timer_jobs", "reminder_links"):
        assert t.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize("tags", [("classmate",), ("course_team", "classmate", "shared_plans")])
def test_classmate_can_receive_notice_but_no_automatic_actions(engine, tags):
    t = engine
    classify(t, *tags)
    with t.db:
        t.db.execute("INSERT INTO person_subscriptions VALUES(?,'plan_confirm',1,0)", (t.person,))
    t.receive(message("a", "明天答辩改到三楼，请带证件。"))
    assert t.decide({"routes": [], "report": "notice"})
    payload = t.decisions[0]
    assert payload["intake_mode"] == "notify_only" and payload["options"] == []
    assert "同学" in payload["tags"]
    assert t.deliver() and not t.deliver() and len(t.sent) == 1
    assert "答辩" not in str(t.sent) and "跟进 #" not in str(t.sent)
    assert t.records()[0]["routes"] == []
    t.receive(message("b", "帮我买票好吗？", 1))
    for malicious in ([PLAN], [TASK], [REPLY]):
        assert t.decide({"routes": malicious, "report": "urgent"})
        t.now[0] += 30
    assert t.records()[0]["state"] == "fallback" and not t.deliver()
    assert_no_automation(t)


@pytest.mark.parametrize(
    "tags",
    [
        ("family",),
        ("partner",),
        ("family", "classmate"),
        ("classmate", "family"),
        ("partner", "classmate"),
        ("classmate", "partner"),
        ("family", "shared_plans", "partner", "classmate"),
    ],
)
def test_trusted_confirmed_plan_is_one_local_action(engine, tags):
    t = engine
    classify(t, *tags)
    event = "明天下午三点一起去车站，已经定了。"
    t.receive(message("a", event))
    assert t.decide({"routes": [PLAN], "report": "none"})
    assert t.decisions[0]["options"].count(PLAN) == 1 and t.decisions[0]["intake_mode"] == "planning"
    assert (
        t.db.execute("SELECT count(*) FROM action_runs WHERE action_id='task.plan'").fetchone()[0] == 1
    )
    assert t.records()[0]["routes"] == [PLAN] and not t.deliver()
    assert t.db.execute("select count(*) from timer_jobs").fetchone()[0] == 1
    assert t.db.execute("select reason_code from followup_history").fetchone()[0] == "planned"
    t.receive(message("a", event), message("b", event, 10))
    assert t.decide({"routes": [PLAN], "report": "none"}) and not t.decide()
    assert [tuple(r) for r in t.db.execute("select kind,state,stage,due_ms from followups")] == [
        ("task", "pending", "active", t.clock() + 29 * 3600000)
    ]
    assert len(t.records()) == 2 and t.records()[0]["items"] == t.records()[1]["items"]


@pytest.mark.parametrize("relation", ["family", "partner"])
def test_overlapping_tags_and_event_routes_run_shared_hook_once(engine, relation):
    t = engine
    tags = ("classmate", relation, "course_team", "shared_plans")
    classify(t, *tags)
    prompt = {"event": "reply_needed", "action": "reply.open", "hook": "open_reply"}
    t.receive(message("a", "能发一份课程讲义吗？"))

    def reverse_order(payload):
        # Reordering labels while the model runs cannot invalidate an identical policy.
        classify(t, *reversed(tags))
        assert payload["intake_mode"] == "planning"
        assert all(payload["options"].count(route) == 1 for route in (prompt, PLAN, REPLY, TASK))
        return {"routes": [prompt, REPLY, TASK], "report": "notice"}

    assert t.decide(reverse_order) and not t.decide()
    assert t.records()[0]["state"] == "decided"
    assert t.deliver() and not t.deliver() and len(t.sent) == 1
    assert dict(t.db.execute("SELECT action_id, count(*) FROM action_runs GROUP BY action_id")) == {
        "reply.open": 1,
        "task.suggest_material": 1,
    }
    assert dict(t.db.execute("SELECT action_id, count(*) FROM action_sources GROUP BY action_id")) == {
        "reply.open": 2,
        "task.suggest_material": 1,
    }
    assert dict(t.db.execute("SELECT kind, count(*) FROM followups GROUP BY kind")) == {
        "reply": 1,
        "task": 1,
    }


def test_no_planning_after_downgrade_or_promotion_of_queued_message(engine):
    t = engine
    t.receive(message("a", "明天下午三点一起去车站"))

    def downgrade(_):
        classify(t, "classmate")
        return {"routes": [PLAN], "report": "urgent"}

    assert t.decide(downgrade) and not t.deliver()
    t.now[0] += 11
    assert t.decide() and not t.decisions[-1]["options"]
    t.receive(message("b", "明天开会", 11))
    classify(t, "classmate", "family")
    assert t.decide({"routes": [], "report": "notice"})
    assert t.decisions[-1]["intake_mode"] == "notify_only"
    assert t.decisions[-1]["options"] == []
    assert set(t.decisions[-1]["tags"]) == {"同学", "家人"}
    assert t.deliver() and len(t.sent) == 1
    assert_no_automation(t)


def test_direct_plan_respects_subscription_and_no_time_guess(engine):
    t = engine
    classify(t, "classmate", "family", "partner", "shared_plans")
    with t.db:
        t.db.execute("INSERT INTO person_subscriptions VALUES(?,'plan_confirm',0,NULL)", (t.person,))
    t.receive(message("a", "请把包裹取回来。"))
    assert t.decide() and PLAN not in t.decisions[-1]["options"]
    with t.db:
        t.db.execute("DELETE FROM person_subscriptions WHERE person_id=?", (t.person,))
    t.receive(message("b", "请把包裹取回来。", 1))
    assert t.decide({"routes": [PLAN], "report": "none"})
    assert t.db.execute("SELECT due_ms FROM followups").fetchone()[0] is None
    assert t.db.execute("select count(*) from timer_jobs").fetchone()[0] == 0


def test_legacy_queue_upgrade_is_conservative_and_repeatable(engine):
    t = engine
    t.receive(message("a", "你能帮我发一下讲义吗？"))
    before = tr.since(t.db)
    with t.db:
        t.db.execute("ALTER TABLE social_triage DROP COLUMN received_mode")
    from beeper_personal.migration import initialize

    initialize(t.db)
    assert tr.overview(t.db)["records"][0]["received_mode"] == "notify_only"
    tr.enable(t.db, t.clock() + 1)
    tr.enable(t.db, t.clock() + 2)
    assert tr.since(t.db) == before
    assert t.decide() and t.decisions[-1]["intake_mode"] == "notify_only"
    assert_no_automation(t)


@pytest.mark.parametrize("received_tag", ["classmate", "merchant", "stranger"])
def test_ready_message_keeps_receipt_permissions_after_promotion(engine, received_tag):
    from beeper_personal import followup_store as board

    t = engine

    def change_to(tag):
        person = board.relationships(t.db)["people"][0]
        board.change(
            t.db,
            {
                "op": "person",
                "person_id": t.person,
                "rule_version": person["rule_version"],
                "alias": person["alias"],
                "tags": [tag],
                "include": ["plan_confirm", "material_request"],
            },
        )

    # An earlier model decision blocks this chat before the next message reaches triage.
    change_to("classmate")
    t.receive(message("a", "普通消息"))
    change_to(received_tag)
    t.receive(message("b", "明天下午三点开会，能把资料发我吗？", 1))
    assert dict(
        t.db.execute("SELECT m.id,w.state FROM message_work w JOIN messages m USING(msg_pk)")
    ) == {"a": "claimed", "b": "ready"}

    t.now[0] += 20
    change_to("family")
    assert t.decide()
    drain(t.sync)
    if received_tag == "classmate":
        assert t.decide({"routes": [], "report": "notice"})
        assert t.decisions[-1]["intake_mode"] == "notify_only"
        assert t.decisions[-1]["tags"] == ["家人"]
        assert t.decisions[-1]["options"] == []
        assert t.deliver() and len(t.sent) == 1
    else:
        assert not t.decide() and len(t.decisions) == 1
        assert not t.deliver() and not t.sent
    assert not t.db.execute("SELECT 1 FROM message_work WHERE state!='done'").fetchone()
    assert_no_automation(t)


def test_ready_self_commitment_as_classmate_cannot_activate_old_proposal(engine, ctx):
    from beeper_personal import followup_store as board

    t = engine
    api = ctx[1]

    def change_to(tag):
        person = board.relationships(t.db)["people"][0]
        board.change(
            t.db,
            {
                "op": "person",
                "person_id": t.person,
                "rule_version": person["rule_version"],
                "alias": person["alias"],
                "tags": [tag],
            },
        )

    t.receive(message("a", "你可以发资料给我吗？"))
    assert t.decide({"routes": [TASK, REPLY], "report": "none"})
    tasks = "SELECT followup_id,stage FROM followups WHERE kind='task' AND state='pending'"
    proposal = t.db.execute(tasks).fetchall()
    assert len(proposal) == 1 and proposal[0]["stage"] == "proposal"

    change_to("classmate")
    t.now[0] += 1
    api.missing = True  # Delay verification until after the relationship changes again.
    t.receive(message("b", "好，我下午四点前发给你。", 1, isSender=True, senderID="me"))
    assert t.db.execute(
        "SELECT 1 FROM message_work JOIN messages USING(msg_pk) WHERE id='b' AND state='ready'"
    ).fetchone()

    change_to("partner")
    api.missing = False
    t.now[0] += 40
    drain(t.sync)
    assert not t.db.execute("SELECT 1 FROM message_work WHERE state!='done'").fetchone()
    assert t.db.execute(tasks).fetchall() == proposal
    assert not t.db.execute("SELECT 1 FROM followup_history WHERE reason_code='committed'").fetchone()
