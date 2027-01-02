"""Owner-approved, versioned simulation rules. Never issue a message or call EventKit.

All mutations share the caller's archive transaction. Separate preview tokens bind a
single immutable proposal to the current identity and the version it would replace.
"""

import hashlib
import json
import secrets
from datetime import datetime

from .followup_rules import ZONE, resolve_intake, validate_tags

CAPABILITIES = ("reply.create", "reply.complete", "game.create")
SCOPE = ("person_id", "account_id", "chat_id")
PREVIEW_MS = 600_000
POLICY_VERSION = 1
MAX_DAYS = 366
RULE = (*SCOPE, "capabilities", "wait_minutes", "daily_cap", "expires_ms", "allow_night")
WHERE_SCOPE = "person_id=? AND account_id=? AND chat_id=?"


def ensure(db):
    # No executescript: it commits a surrounding migration transaction.
    db.execute("""CREATE TABLE IF NOT EXISTS social_grants(
        id INTEGER PRIMARY KEY, person_id TEXT NOT NULL REFERENCES people,
        account_id TEXT NOT NULL, chat_id TEXT NOT NULL, sender_id TEXT NOT NULL,
        bound_ms INTEGER NOT NULL, version INTEGER NOT NULL, policy_version INTEGER NOT NULL,
        capabilities TEXT NOT NULL CHECK(json_valid(capabilities)),
        wait_minutes INTEGER NOT NULL CHECK(wait_minutes BETWEEN 1 AND 10080),
        daily_cap INTEGER NOT NULL CHECK(daily_cap BETWEEN 1 AND 100),
        allow_night INTEGER NOT NULL CHECK(allow_night IN (0,1)),
        approved_ms INTEGER NOT NULL, expires_ms INTEGER NOT NULL CHECK(expires_ms>approved_ms),
        revoked_ms INTEGER, reason TEXT CHECK(reason IN ('revoked','replaced')),
        execution TEXT NOT NULL DEFAULT 'simulation' CHECK(execution='simulation'),
        approved_by TEXT NOT NULL DEFAULT 'owner' CHECK(approved_by='owner'),
        FOREIGN KEY(account_id,chat_id) REFERENCES chats,
        UNIQUE(person_id,account_id,chat_id,version)
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS social_grant_active
        ON social_grants(person_id,account_id,chat_id) WHERE revoked_ms IS NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS social_chat_senders
        ON messages(account_id,chat_id,sender_id)
        WHERE deleted=0 AND is_sender=0 AND kind NOT IN ('NOTICE','REACTION')""")
    db.execute("""CREATE TABLE IF NOT EXISTS social_grant_previews(
        digest TEXT PRIMARY KEY, created_ms INTEGER NOT NULL, expires_ms INTEGER NOT NULL,
        proposal TEXT NOT NULL CHECK(json_valid(proposal))
    )""")


def _targets(db, scope=None):
    # Only a verified direct conversation with exactly one incoming sender is eligible.
    # The first and last sender in index order must match. A NULL sender or
    # a second participant also fails closed. Do not scan the whole chat.
    sender = """SELECT m.sender_id FROM messages m
        WHERE m.account_id=c.account_id AND m.chat_id=c.id AND m.deleted=0
        AND m.is_sender=0 AND m.kind NOT IN ('NOTICE','REACTION')
        ORDER BY m.sender_id"""
    query = f"""SELECT p.person_id,p.alias,i.account_id,c.id AS chat_id,c.title,
        i.sender_id,i.enabled_since_ms AS bound_ms,p.muted
        FROM chats c JOIN accounts a USING(account_id)
        JOIN identities i ON i.account_id=c.account_id AND i.sender_id=({sender} ASC LIMIT 1)
        JOIN people p USING(person_id)
        WHERE a.network='WeChat' AND c.kind='single' AND c.active=1
          AND length(trim(i.sender_id))>0 AND i.sender_id=({sender} DESC LIMIT 1)"""
    if scope is not None:
        query += " AND p.person_id=? AND i.account_id=? AND c.id=? LIMIT 1"
    for raw in db.execute(query, scope or ()):
        row = dict(raw)
        tags = dict(
            db.execute(
                """SELECT tag_id,muted FROM person_tags JOIN tags USING(tag_id)
                                  WHERE person_id=?""",
                (row["person_id"],),
            )
        )
        muted = row.pop("muted") or any(tags.values())
        try:
            validate_tags(set(tags))
        except ValueError:
            continue
        if muted or resolve_intake(set(tags)) == "excluded":
            continue
        yield row


def _scope(row):
    return tuple(row[k] for k in SCOPE)


def _proposal(db, payload, now_ms):
    if not isinstance(payload, dict) or set(payload) - set(RULE):
        raise ValueError("仅支持已登记的个人模拟规则")
    if not all(isinstance(payload.get(k), str) and payload[k].strip() for k in SCOPE):
        raise ValueError("请选择已绑定的微信私聊")
    scope = _scope(payload)
    target = next(_targets(db, scope), None)
    if not target or target["bound_ms"] > now_ms:
        raise ValueError("请核对私聊绑定、关系、排除与静默设置")
    caps = payload.get("capabilities")
    if not isinstance(caps, list) or not caps or not all(c in CAPABILITIES for c in caps):
        raise ValueError("请至少选择一项可用的模拟动作")
    expires = payload.get("expires_ms")
    if type(expires) is not int or not now_ms < expires <= now_ms + MAX_DAYS * 86_400_000:
        raise ValueError("到期时间必须在未来 366 天内")
    wait = payload.get("wait_minutes", 5)
    cap = payload.get("daily_cap", 8)
    night = payload.get("allow_night", False)
    if type(wait) is not int or not 1 <= wait <= 10080:
        raise ValueError("等待时间为 1 至 10080 分钟")
    if type(cap) is not int or not 1 <= cap <= 100 or type(night) is not bool:
        raise ValueError("每日配额为 1 至 100 次，请核对夜间设置")
    previous = db.execute(
        f"SELECT id,version,revoked_ms FROM social_grants WHERE {WHERE_SCOPE} ORDER BY version DESC LIMIT 1",
        scope,
    ).fetchone()
    return {
        **target,
        "capabilities": [c for c in CAPABILITIES if c in caps],
        "wait_minutes": wait,
        "daily_cap": cap,
        "allow_night": night,
        "expires_ms": expires,
        "version": previous["version"] + 1 if previous else 1,
        "replaces_id": previous["id"] if previous and previous["revoked_ms"] is None else None,
        "timezone": ZONE.key,
        "automatic_writes": False,
        "execution": "simulation",
        "policy_version": POLICY_VERSION,
    }


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def preview(db, payload, now_ms):
    proposal = _proposal(db, payload, now_ms)
    token = secrets.token_urlsafe(32)
    expiry = min(now_ms + PREVIEW_MS, proposal["expires_ms"])
    db.execute("DELETE FROM social_grant_previews WHERE expires_ms<=?", (now_ms,))
    db.execute(
        "INSERT INTO social_grant_previews VALUES(?,?,?,?)",
        (_digest(token), now_ms, expiry, json.dumps(proposal)),
    )
    return {**proposal, "token": token, "preview_expires_ms": expiry}


def approve(db, token, now_ms):
    if not isinstance(token, str) or not token.isascii() or len(token) != 43:
        raise ValueError("请重新预览")
    saved = db.execute(
        """SELECT proposal FROM social_grant_previews
                          WHERE digest=? AND created_ms<=? AND expires_ms>?""",
        (_digest(token), now_ms, now_ms),
    ).fetchone()
    if not saved:
        raise ValueError("预览已过期或已处理，请重新核对")
    proposal = json.loads(saved[0])
    if _proposal(db, {k: proposal[k] for k in RULE}, now_ms) != proposal:
        raise ValueError("私聊绑定或规则版本已更改，请重新预览")
    db.execute("DELETE FROM social_grant_previews WHERE digest=?", (_digest(token),))
    if proposal["replaces_id"] is not None:
        db.execute(
            "UPDATE social_grants SET revoked_ms=?, reason='replaced' WHERE id=? AND revoked_ms IS NULL",
            (now_ms, proposal["replaces_id"]),
        )
    grant_id = db.execute(
        """INSERT INTO social_grants(
        person_id, account_id, chat_id, sender_id, bound_ms, version, policy_version,
        capabilities, wait_minutes, daily_cap, allow_night, approved_ms, expires_ms)
        VALUES(:person_id,:account_id,:chat_id,:sender_id,:bound_ms,:version,:policy_version,
               :capabilities,:wait_minutes,:daily_cap,:allow_night,:approved_ms,:expires_ms)""",
        {**proposal, "capabilities": json.dumps(proposal["capabilities"]), "approved_ms": now_ms},
    ).lastrowid
    return {**proposal, "id": grant_id, "approved_ms": now_ms}


def revoke(db, grant_id, now_ms):
    if (
        type(grant_id) is not int
        or not 0 < grant_id < 2**63
        or not db.execute(
            "UPDATE social_grants SET revoked_ms=?,reason='revoked' WHERE id=? AND revoked_ms IS NULL",
            (now_ms, grant_id),
        ).rowcount
    ):
        raise ValueError("授权已撤销、已替换或不存在，请刷新")
    return {"id": grant_id, "revoked_ms": now_ms, "automatic_writes": False}


def quiet(grant, at_ms, capability):
    """Night blocks new reminders. Finishing an existing reply reminder is silent."""
    return (
        capability != "reply.complete"
        and not grant["allow_night"]
        and not 8 <= datetime.fromtimestamp(at_ms / 1000, ZONE).hour < 23
    )


def _summary(row, target, now_ms):
    item = dict(row)
    item.update(
        capabilities=json.loads(item["capabilities"]),
        allow_night=bool(item["allow_night"]),
        timezone=ZONE.key,
        automatic_writes=False,
    )
    if item["revoked_ms"] is not None:
        state = item["reason"]
    elif now_ms >= item["expires_ms"]:
        state = "expired"
    elif (
        not target
        or item["execution"] != "simulation"
        or item["approved_by"] != "owner"
        or item["policy_version"] != POLICY_VERSION
        or not item["bound_ms"] <= item["approved_ms"] <= now_ms
        or any(item[key] != target[key] for key in ("bound_ms", "sender_id"))
    ):
        state = "blocked"
    else:
        state = "active"
    return {**item, "state": state}


def resolve(db, person_id, account_id, chat_id, trigger_ms, now_ms, capability):
    """Recheck eligibility at source and dispatch. The caller compares original id and debits quota."""
    if capability not in CAPABILITIES or type(trigger_ms) is not int or not 0 <= trigger_ms <= now_ms:
        return None
    scope = (person_id, account_id, chat_id)
    row = db.execute(
        f"SELECT * FROM social_grants WHERE {WHERE_SCOPE} AND revoked_ms IS NULL", scope
    ).fetchone()
    if not row or trigger_ms < row["approved_ms"] or now_ms >= row["expires_ms"]:
        return None
    grant = _summary(row, next(_targets(db, scope), None), now_ms)
    if grant["state"] != "active" or capability not in grant["capabilities"]:
        return None
    if quiet(grant, trigger_ms, capability) or quiet(grant, now_ms, capability):
        return None
    return grant


def overview(db, now_ms):
    targets = {_scope(t): t for t in _targets(db) if t["bound_ms"] <= now_ms}
    items = []
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='social_grants'").fetchone():
        for row in db.execute("""SELECT g.*,p.alias FROM social_grants g JOIN people p USING(person_id)
                                ORDER BY revoked_ms IS NULL DESC,id DESC"""):
            items.append(_summary(row, targets.get(_scope(row)), now_ms))
    return {
        "grants": items,
        "targets": sorted(targets.values(), key=lambda t: t["alias"]),
        "timezone": ZONE.key,
        "automatic_writes": False,
        "now_ms": now_ms,
    }
