"""WebSocket updates and periodic reconciliation of recent messages."""

import json
import threading
import time
from collections import OrderedDict
from queue import Empty, Queue

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from . import social_buffer, social_transport
from .archive import NETWORKS, Archive, delivered, recent_cutoff
from .archive_api import PageNotReady
from .beeper import BeeperError
from .social_poll import Poll

CATALOG_INTERVAL = 60
HEAD_INTERVAL = 300
WS_URL = "ws://127.0.0.1:23373/v1/ws"


def websocket_events(token, url=WS_URL):
    with connect(
        url,
        additional_headers={"Authorization": "Bearer " + token},
        proxy=None,
        open_timeout=8,
        close_timeout=2,
        max_size=8 * 1024 * 1024,
    ) as ws:
        ws.send(json.dumps({"type": "subscriptions.set", "chatIDs": ["*"], "requestID": "p3"}))
        for payload in ws:
            event = json.loads(payload)
            if not isinstance(event, dict) or event.get("type") == "error":
                return
            yield event


def events(token, inbox):
    delay = 1
    while True:
        try:
            for event in websocket_events(token):
                if event.get("type") == "subscriptions.updated":
                    delay = 1
                inbox.put(event)
        except (OSError, ValueError, WebSocketException, EOFError):
            delay = max(2, delay)
        inbox.put({"type": "offline"})
        time.sleep(delay)
        delay = min(60, delay * 2)


class Sync:
    def __init__(self, store: Archive, api, allowed, *, inbox=None):
        self.inbox = inbox
        self.store = store
        self.api = api
        self.allowed = NETWORKS.intersection(allowed)
        self.keys = {}
        self.front = OrderedDict()
        self.retries = {}
        self.edits = OrderedDict()
        self.deletions = OrderedDict()
        self.lookup_turn = False
        self.refresh_at = 0
        self.heartbeat = 0
        self.force_heads = True
        self.burst = 0
        self.catalog_failed = False
        self.ws = "offline"
        self.store.meta(ws=self.ws, heartbeat=self.store.now())
        self.poll = Poll(store.db) if inbox and "WeChat" in self.allowed else None

    def refresh(self):
        now = self.store.now()
        self.refresh_at = now + (CATALOG_INTERVAL if self.ws == "online" else 15)
        try:
            accounts = self.api.accounts()
        except BeeperError:
            self.store.meta(last_error="accounts_unavailable")
            if self.poll:
                self.poll.invalidate_all()
                self.catalog_failed = True
            self.refresh_at = now + 15
            return
        keys = {}
        had_error = False
        for acc in accounts:
            network = acc.get("network")
            aid = acc.get("accountID")
            if not aid or network not in self.allowed:
                continue
            try:
                changed = self.store.catalog(self.api, aid, network)
            except BeeperError:
                had_error = True
                with self.store.db as db:
                    db.execute("UPDATE accounts SET error='catalog' WHERE account_id=?", (aid,))
                changed = set()
            periodic = network != "WeChat" or not self.poll or not social_buffer.enabled(self.store.db)
            rows = self.store.db.execute("SELECT * FROM chats WHERE active=1 AND account_id=?", (aid,))
            for row in rows:
                key = (aid, row["id"])
                keys.setdefault(row["id"], []).append(key)
                if self.poll and key in self.poll.managed:
                    # Covered by the durable scheduler, including reconnect and retry.
                    continue
                if (
                    self.force_heads
                    or row["id"] in changed
                    or row["catchup"]
                    or row["error"]
                    or row["last_sync"] is None
                    or (periodic and now - row["last_sync"] >= HEAD_INTERVAL)
                ):
                    self.front[key] = None
        available = {a.get("accountID") for a in accounts if a.get("status", "connected") == "connected"}
        with self.store.db as db:
            for row in db.execute("SELECT account_id,network FROM accounts").fetchall():
                if row["network"] in self.allowed and row["account_id"] not in available:
                    db.execute(
                        "UPDATE accounts SET error='offline' WHERE account_id=?", (row["account_id"],)
                    )
        self.keys = keys
        for cid in list(self.deletions):
            targets = keys.get(cid, ())
            if len(targets) == 1:
                self.delete_messages(targets[0], self.deletions.pop(cid))
        self.force_heads = False
        self.store.meta(last_error="catalog" if had_error else "")
        if self.poll and had_error:
            self.poll.invalidate_all()
            self.refresh_at = now + 15
        elif self.poll and self.catalog_failed and self.ws == "online":
            self.poll.reset()
        self.catalog_failed = had_error

    def event(self, event):
        kind = event.get("type")
        if kind in ("offline", "subscriptions.updated"):
            if kind == "offline":
                if self.poll and self.ws == "online":
                    self.poll.invalidate_all()
                self.refresh_at = min(self.refresh_at, self.store.now() + 15)
            elif self.poll:
                self.poll.reset()
            self.ws = "offline" if kind == "offline" else "online"
            self.store.meta(ws=self.ws)
            if self.ws == "online":
                self.force_heads = True
                self.refresh_at = 0
            return
        if kind not in ("message.upserted", "message.deleted", "chat.upserted", "chat.deleted"):
            return
        cid = event.get("chatID")
        targets = self.keys.get(cid, ()) if isinstance(cid, str) else ()
        if kind == "message.deleted" and cid and not targets:
            targets = [
                (r[0], cid)
                for r in self.store.db.execute(
                    "SELECT account_id,network FROM chats JOIN accounts USING(account_id) WHERE id=?",
                    (cid,),
                )
                if r[1] in self.allowed
            ]
            if not targets:
                self.deletions.setdefault(cid, set()).update(event.get("ids") or [])
                if len(self.deletions) > 256:
                    self.deletions.popitem(last=False)
        if self.poll:
            for key in targets:
                self.poll.invalidate(
                    key,
                    (event.get("ids") or []) if kind == "message.upserted" else (),
                    now_ms=int(self.store.clock() * 1000),
                )
        if len(targets) != 1 or kind.startswith("chat."):
            # Re-list chats for moves, unknown chats, ambiguous IDs or removed accounts.
            self.refresh_at = min(self.refresh_at, self.store.now() + 5)
            if len(targets) != 1 or kind == "chat.deleted":
                return
        key = targets[0]
        if kind == "message.deleted":
            self.delete_messages(key, event.get("ids") or [])
        elif kind == "message.upserted":
            if self.inbox:
                self.inbox.notify(key, event.get("ids") or [])
            for mid in event.get("ids") or []:
                if (
                    isinstance(mid, str)
                    and self.store.db.execute(
                        "SELECT 1 FROM messages WHERE account_id=? AND chat_id=? AND id=? AND deleted!=1",
                        (*key, mid),
                    ).fetchone()
                ):
                    self.edits[(key, mid)] = None
                    if len(self.edits) > 4096:
                        self.edits.popitem(last=False)
        if not self.poll or key not in self.poll.managed:
            self.front[key] = None
            self.front.move_to_end(key, last=False)

    def delete_messages(self, key, ids):
        # Resolve withdrawals by the original verified binding, never by
        # timestamp, order, text or a bare integer from a different chat.
        if not self.poll:
            self.store.delete(key, ids)
            return
        for mid in ids:
            if not isinstance(mid, str) or not mid:
                continue
            canonical = self.poll.canonical(key, mid)
            self.store.delete(key, [canonical])
            if canonical != mid or social_buffer.enabled(self.store.db):
                self.poll.resolved(key, mid)
                self.edits.pop((key, mid), None)

    def lookup(self):
        (key, mid), _ = self.edits.popitem(last=False)
        if key in self.keys.get(key[1], ()):
            try:
                before = social_transport.hints(self.store.db, key)
                event = mid.startswith("$") and hasattr(self.api, "lookup_event")
                row = self.api.lookup_event(key[1], mid) if event else self.api.lookup(key[1], mid)
                if row:
                    if (row.get("accountID"), row.get("chatID")) != key:
                        raise BeeperError("Lookup crossed chat scope")
                    canonical = row.get("id")
                    if canonical != mid:
                        if not (
                            event
                            and isinstance(canonical, str)
                            and canonical.isascii()
                            and canonical.isdecimal()
                        ):
                            raise BeeperError("Unverified message mapping")
                        if self.poll and self.poll.canonical(key, mid) not in (mid, canonical):
                            raise BeeperError("Inconsistent event mapping")
                    after = social_transport.hints(self.store.db, key)
                    if any(before.get(i) != after.get(i) for i in (mid, canonical)):
                        # A new edit or withdrawal arrived during this HTTP lookup.
                        return
                    withdrawn = (
                        canonical != mid
                        and self.store.db.execute(
                            "SELECT 1 FROM messages WHERE account_id=? AND chat_id=? AND id=? AND deleted=1",
                            (*key, mid),
                        ).fetchone()
                    )
                    if withdrawn:
                        self.store.delete(key, [canonical])
                    else:
                        self.store.upsert(key, [row])
                    if self.poll and canonical != mid:
                        self.poll.remember(key, mid, canonical)
                        if self.inbox:
                            self.inbox.notified.discard((*key, mid))
                    # A known edit can lie outside the head. Do not clear the durable hint
                    # until the exact ID has been verified (or definitively failed to send).
                    status = row.get("sendStatus")
                    final = (
                        delivered(row)
                        or row.get("isFailed")
                        or (isinstance(status, dict) and status.get("status") == "FAIL_PERMANENT")
                    )
                    if self.poll and final and self.poll.resolved(key, mid, version=before.get(mid)):
                        if key in self.poll.managed:
                            with self.store.db:
                                self.poll.wake(key, self.store.now() * 1000, "变更已核实")
                        else:
                            self.front[key] = None
            except BeeperError:
                self.store.error(key, "lookup_failed")

    def step(self):
        now = self.store.now()
        if now >= self.heartbeat:
            self.store.meta(heartbeat=now)
            self.heartbeat = now + 10
        if now >= self.refresh_at:
            self.refresh()
            now = self.store.now()
        for key, (due, _) in list(self.retries.items()):
            if now >= due and not (self.poll and key in self.poll.managed):
                self.front[key] = None
        if self.poll:
            social_transport.resume(self, now)
        # Prioritize scheduled polls even if an earlier inbound is waiting on the model.
        urgent = self.poll.next_key(self, now) if self.poll else None
        # Periodically allow one edit/legacy/archive operation to make progress.
        if urgent and self.burst >= 12:
            self.burst = 0
            if self.edits:
                self.lookup()
                return True
            if self.inbox and self.inbox.advance(self):
                return True
            if self.front and next(iter(self.front)) not in self.poll.managed:
                urgent = None
        if urgent:
            self.burst += 1
            self.front[urgent] = None
            self.front.move_to_end(urgent, last=False)
        if not urgent and self.edits and (self.lookup_turn or not self.front):
            self.lookup_turn = False
            self.lookup()
            return True
        self.lookup_turn = True
        if not urgent and self.inbox and self.inbox.advance(self):
            return True
        if not self.front:
            return False
        key, _ = self.front.popitem(last=False)
        if key not in self.keys.get(key[1], ()):
            self.retries.pop(key, None)
            return True
        due, attempts = self.retries.get(key, (0, 0))
        if due > now:
            return True
        result = "retry"
        tracking = False
        retry = None
        try:
            # Recheck the first page once a multi-page catch-up completes. Notifications
            # may have arrived while processing the older continuation.
            tracking = self.poll and self.poll.start(key, now, int(self.store.clock() * 1000))
            if tracking and not self.poll.verify_deadline(self.api, key, now):
                self.refresh_at = min(self.refresh_at, now + 5)
                retry = (now + 5) * 1000
                self.retries.pop(key, None)
                return True
            before = self.store.chat(key)
            if self.store.page(self.api, key, since=recent_cutoff(now)) or (
                before
                and before["catchup"]
                and (tracking or before["head"] != self.store.chat(key)["head"])
            ):
                if tracking:
                    result = "partial"
                    retry = now * 1000
                else:
                    self.front[key] = None
            elif tracking:
                result = self.poll.finish(self, key)
            self.retries.pop(key, None)
        except PageNotReady:
            delay = (2, 5, 15, 30, 60)[min(attempts, 4)]
            self.retries[key] = (self.store.now() + delay, attempts + 1)
            if attempts >= 3:
                self.store.error(key, "waiting_for_page")
        except BeeperError as exc:
            # Expired or cyclic continuations can be rebuilt from the head, preserving all rows.
            if "pagination" in str(exc) or str(exc) in ("Beeper HTTP 400", "Beeper HTTP 422"):
                self.store.reset_scan(key, history=False)
            self.store.error(key, "page_failed")
            self.retries[key] = (self.store.now() + 60, attempts + 1)
        finally:
            if tracking:
                if key in self.retries:
                    retry = self.retries[key][0] * 1000
                self.poll.end(key, self.store.now() * 1000, result, retry)
                if retry == now * 1000:
                    with self.store.db:
                        self.poll.wake(key, retry, "增量续页")
        return True


def _wait_for_subscription(sync, inbox):
    """The first frame may be a greeting. Only a subscription ACK certifies WS."""
    deadline = time.monotonic() + 2
    while sync.ws != "online":
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            frame = inbox.get(timeout=remaining)
        except Empty:
            break
        sync.event(frame)
        if frame.get("type") == "offline":
            break


def run_sync(api, path, allowed, token):
    store = Archive(path)
    from .wechat_listener import WeChatInbox

    inbox_worker = WeChatInbox(store) if "WeChat" in allowed else None
    sync = Sync(store, api, allowed, inbox=inbox_worker)
    inbox = Queue(maxsize=256)
    if inbox_worker and social_buffer.enabled(store.db):
        threading.Thread(
            target=social_transport.listen, args=(token, inbox, path, events), daemon=True
        ).start()
    else:
        threading.Thread(target=events, args=(token, inbox), daemon=True).start()
    try:
        # Let the initial subscription arrive before starting a reconnect scan.
        # If WS is unavailable the archive still runs in degraded mode.
        _wait_for_subscription(sync, inbox)
        while True:
            for _ in range(32):
                try:
                    sync.event(inbox.get_nowait())
                except Empty:
                    break
            if sync.step():
                time.sleep(0.05)
            else:
                try:
                    sync.event(inbox.get(timeout=1))
                except Empty:
                    pass
    finally:
        store.close()
