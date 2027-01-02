"""Persistent Apple permission tests using local fixtures and a synthetic list pin."""

import json

import pytest
import test_social_grants as fixtures

from beeper_personal import social_grants as grants

ctx = fixtures.ctx
demo = fixtures.demo
BINDING = "ac" * 16
OTHER = "bc" * 16


def preview(d, **changes):
    return grants.preview(d.db, {**d.payload, "execution": "apple", **changes}, d.now, binding=BINDING)


def issue(d, **changes):
    with d.db:
        token = preview(d, **changes)["token"]
        return grants.approve(d.db, token, d.now, binding=BINDING)


def test_explicit_opt_in_bound_to_mac_without_leaking_pin(demo):
    d = demo
    draft = preview(d)
    assert not grants.automatic_writes(d.db, d.now)
    assert not fixtures.resolved(d)
    result = grants.approve(d.db, draft["token"], d.now, binding=BINDING)
    assert grants.apple_binding(d.db, result["id"]) == BINDING
    assert grants.automatic_writes(d.db, d.now)
    assert grants.automatic_writes(d.db, d.now, "p")
    assert not grants.automatic_writes(d.db, d.now, "other")
    assert not fixtures.resolved(d, trigger=-1)
    assert not fixtures.resolved(d, "send")
    assert not fixtures.resolved(d, "auto_reply")
    assert not fixtures.resolved(d, "delete")
    summary = grants.overview(d.db, d.now)
    assert summary["automatic_writes"]
    for response in (draft, result, fixtures.resolved(d), summary["grants"][0]):
        assert response["execution"] == "apple" and response["list"] == "社交"
        assert response["automatic_writes"]
        assert BINDING not in str(response) and "binding" not in str(response)
    with pytest.raises(ValueError):
        grants.approve(d.db, draft["token"], d.now, binding=BINDING)
    assert not d.q.jobs() and not d.posts


@pytest.mark.parametrize("binding", [None, False, "", "F" * 32, "x" * 32, BINDING + "0"])
def test_invalid_or_missing_binding(demo, binding):
    d = demo
    with pytest.raises(ValueError):
        grants.preview(d.db, {**d.payload, "execution": "apple"}, d.now, binding=binding)
    token = preview(d)["token"]
    with pytest.raises(ValueError):
        grants.approve(d.db, token, d.now, binding=binding)
    assert not grants.automatic_writes(d.db, d.now)
    assert not fixtures.resolved(d)


@pytest.mark.parametrize(
    "override",
    [
        {"execution": "live"},
        {"execution": True},
        {"execution": ["apple"]},
        {"binding": BINDING},
        {"binding_digest": "custom"},
        {"list": "Daily"},
        {"capabilities": ["reply.create", "send"]},
        {"automatic_writes": True},
    ],
)
def test_no_unapproved_overrides(demo, override):
    with pytest.raises(ValueError):
        preview(demo, **override)


def test_old_simulations_are_never_promoted(demo):
    d = demo
    # Model the previous database with no Apple extension.
    d.db.execute("DROP TABLE social_apple_grants")
    first = fixtures.issue(d)
    assert not grants.automatic_writes(d.db, d.now)
    assert not grants.apple_binding(d.db, first["id"])
    with d.db:
        grants.ensure(d.db)
        grants.ensure(d.db)
    assert not grants.automatic_writes(d.db, d.now)
    assert fixtures.resolved(d)["execution"] == "simulation"
    # A connected Mac alone cannot turn on writes.
    draft = grants.preview(d.db, d.payload, d.now, binding=BINDING)
    result = grants.approve(d.db, draft["token"], d.now, binding=OTHER)
    assert result["execution"] == "simulation"
    assert not result["automatic_writes"] and not grants.apple_binding(d.db, result["id"])
    assert not d.db.execute("SELECT 1 FROM social_apple_grants").fetchone()


def test_replacement_requires_matching_social_list_and_current_version(demo):
    d = demo
    original = fixtures.issue(d)
    draft = preview(d)
    with pytest.raises(ValueError):
        grants.approve(d.db, draft["token"], d.now, binding=OTHER)
    assert fixtures.resolved(d)["id"] == original["id"]
    assert not grants.automatic_writes(d.db, d.now)
    actual = issue(d, capabilities=["game.create"])
    with pytest.raises(ValueError):
        grants.approve(d.db, draft["token"], d.now, binding=BINDING)
    assert not fixtures.resolved(d)
    assert fixtures.resolved(d, "game.create")["id"] == actual["id"]
    assert grants.automatic_writes(d.db, d.now)
    replacement = fixtures.issue(d)
    assert replacement["replaces_id"] == actual["id"]
    assert not grants.automatic_writes(d.db, d.now)
    assert fixtures.resolved(d)["execution"] == "simulation"
    assert all(not r["automatic_writes"] for r in grants.overview(d.db, d.now)["grants"])


def test_malformed_preview_cannot_approve_without_list_proof(demo):
    d = demo
    token = preview(d)["token"]
    raw = json.loads(d.db.execute("SELECT proposal FROM social_grant_previews").fetchone()[0])
    raw.pop("binding_digest")
    d.db.execute("UPDATE social_grant_previews SET proposal=?", (json.dumps(raw),))
    with pytest.raises(ValueError):
        grants.approve(d.db, token, d.now, binding=BINDING)
    assert not grants.automatic_writes(d.db, d.now)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE identities SET enabled_since_ms=1",
        "UPDATE people SET muted=1",
        "UPDATE person_tags SET tag_id='stranger'",
        "INSERT INTO person_tags VALUES('p','merchant',0)",
        "INSERT INTO person_tags VALUES('p','silent',0)",
        "UPDATE chats SET active=0",
        "DELETE FROM social_apple_grants",
        "DROP TABLE social_apple_grants",
    ],
)
def test_eligibility_and_pin_rechecked(demo, sql):
    d = demo
    issue(d)
    d.db.execute(sql)
    assert not fixtures.resolved(d)
    assert not grants.automatic_writes(d.db, d.now)
    summary = grants.overview(d.db, d.now)
    assert not summary["automatic_writes"]
    assert summary["grants"][0]["state"] == "blocked"


def test_automatic_permission_separate_from_quiet_hours_and_expiry(demo):
    d = demo
    rule = issue(d)
    night = (9 * 60 + 40) * 60_000
    assert grants.automatic_writes(d.db, d.now + night)
    assert not fixtures.resolved(d, delay=night)
    assert fixtures.resolved(d, "reply.complete", delay=night)["id"] == rule["id"]
    assert not grants.automatic_writes(d.db, d.now + fixtures.DAY)
    assert not fixtures.resolved(d, delay=fixtures.DAY)
    grants.revoke(d.db, rule["id"], d.now + 1)
    assert not grants.automatic_writes(d.db, d.now + 1)
    assert not fixtures.resolved(d, delay=1)
    assert grants.overview(d.db, d.now + 1)["grants"][0]["state"] == "revoked"


@pytest.mark.parametrize("tag", ["family", "partner"])
def test_family_or_partner_must_still_be_present_at_dispatch(demo, tag):
    d = demo
    # A tag does not itself grant anyone access.
    d.db.execute("INSERT INTO person_tags VALUES('p',?,0)", (tag,))
    assert not grants.automatic_writes(d.db, d.now)
    with d.db:
        token = preview(d)["token"]
        rule = grants.approve(d.db, token, d.now, binding=BINDING)
        grants.restrict_to_close_relations(d.db, rule["id"])
    grants.ensure(d.db)
    assert fixtures.resolved(d)["requires_close_relation"] is True
    assert grants.overview(d.db, d.now)["grants"][0]["requires_close_relation"] is True
    assert grants.automatic_writes(d.db, d.now, "p")
    # Overlapping labels are a logical union, irrespective of order.
    other = "family" if tag == "partner" else "partner"
    d.db.execute("INSERT INTO person_tags VALUES ('p',?,0)", (other,))
    d.db.execute("DELETE FROM person_tags WHERE tag_id=?", (tag,))
    assert fixtures.resolved(d, delay=1)["id"] == rule["id"]
    d.db.execute("DELETE FROM person_tags WHERE tag_id=?", (other,))
    for cap in grants.CAPABILITIES:
        assert not fixtures.resolved(d, cap, delay=2)
    assert not grants.automatic_writes(d.db, d.now + 2)
    assert not grants.automatic_writes(d.db, d.now + 2, "p")
    summary = grants.overview(d.db, d.now + 2)
    assert not summary["automatic_writes"]
    assert summary["grants"][0]["requires_close_relation"] is True
    assert summary["grants"][0]["state"] == "blocked"


def test_personal_approval_stays_independent_of_close_tags(demo):
    d = demo
    d.db.execute("INSERT INTO person_tags VALUES ('p','family',0)")
    rule = issue(d)
    d.db.execute("DELETE FROM person_tags WHERE tag_id='family'")
    assert fixtures.resolved(d)["requires_close_relation"] is False
    assert fixtures.resolved(d)["id"] == rule["id"]
    assert grants.automatic_writes(d.db, d.now, "p")
    assert grants.overview(d.db, d.now)["grants"][0]["requires_close_relation"] is False
    with pytest.raises(ValueError):
        preview(d, requires_close_relation=False)


def test_restrict_only_approved_apple_grants_and_rollback_if_not_close(demo):
    d = demo
    with pytest.raises(ValueError), d.db:
        token = preview(d)["token"]
        rule = grants.approve(d.db, token, d.now, binding=BINDING)
        grants.restrict_to_close_relations(d.db, rule["id"])
    assert not grants.automatic_writes(d.db, d.now)
    d.db.execute("INSERT INTO person_tags VALUES ('p','partner',0)")
    simulation = fixtures.issue(d)
    with pytest.raises(ValueError):
        grants.restrict_to_close_relations(d.db, simulation["id"])
    old = issue(d)
    grants.revoke(d.db, old["id"], d.now)
    with pytest.raises(ValueError):
        grants.restrict_to_close_relations(d.db, old["id"])
    assert not grants.automatic_writes(d.db, d.now)


def test_repeated_upgrade_preserves_standing_permissions_and_does_not_enqueue_history(demo):
    """The installer must neither convert old simulations nor reissue Apple approvals."""
    from beeper_personal import social_lifecycle, social_triage

    d = demo
    with d.db:
        d.db.execute("INSERT INTO person_tags VALUES ('p','family',0)")
        previous = fixtures.issue(d)
        current = issue(d)
        grants.restrict_to_close_relations(d.db, current["id"])

    def snapshot():
        return tuple(
            [tuple(row) for row in d.db.execute(f"SELECT * FROM {table} ORDER BY 1,2")]
            for table in ("social_grants", "social_apple_grants", "person_tags", "identities")
        )

    saved = snapshot()
    for offset in (1, 2):
        social_triage.enable(d.db, d.now + offset)
        social_lifecycle.reconcile(d.db, d.now + offset)
        assert saved == snapshot()
        assert grants.apple_binding(d.db, previous["id"]) is None
        assert grants.apple_binding(d.db, current["id"]) == BINDING
        for cap in grants.CAPABILITIES:
            rule = fixtures.resolved(d, cap, delay=offset)
            assert rule["id"] == current["id"] and rule["requires_close_relation"]
            assert rule["automatic_writes"] and rule["execution"] == "apple"
        for table in ("social_apple_jobs", "social_effects", "social_inputs"):
            assert not d.db.execute(f"SELECT 1 FROM {table}").fetchone()
    assert not d.q.jobs() and not d.posts
