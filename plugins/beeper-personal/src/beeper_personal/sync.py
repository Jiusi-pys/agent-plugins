"""WebSocket updates plus periodic HTTP reconciliation and resumable history backfill."""

import json
import threading
import time
from collections import OrderedDict
from queue import Empty, Queue

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from .archive import NETWORKS, Archive
from .archive_api import PageNotReady
from .beeper import BeeperError

CATALOG_INTERVAL = 60
HEAD_INTERVAL = 300
RECHECK_AFTER = 86400


def events(token, inbox):
    delay = 1
    while True:
        try:
            with connect(
                "ws://127.0.0.1:23373/v1/ws",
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
                        break
                    if event.get("type") == "subscriptions.updated":
                        delay = 1
                    # Only trust complete HTTP records, never partial updates.
                    event.pop("entries", None)
                    inbox.put(event)
        except (OSError, ValueError, WebSocketException, EOFError):
            delay = max(2, delay)
        inbox.put({"type": "offline"})
        time.sleep(delay)
        delay = min(60, delay * 2)


class Sync:
    def __init__(self, store: Archive, api, allowed):
        self.store = store
        self.api = api
        self.allowed = NETWORKS.intersection(allowed)
        self.keys = {}
        self.front = OrderedDict()
        self.past = OrderedDict()
        self.retries = {}
        self.edits = OrderedDict()
        self.deletions = OrderedDict()
        self.lookup_turn = False
        self.refresh_at = 0
        self.heartbeat = 0
        self.history_turn = False
        self.force_heads = True
        self.ws = "offline"
        self.store.meta(ws=self.ws, heartbeat=self.store.now())

    def refresh(self):
        now = self.store.now()
        self.refresh_at = now + CATALOG_INTERVAL
        try:
            accounts = self.api.accounts()
        except BeeperError:
            self.store.meta(last_error="accounts_unavailable")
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
            rows = self.store.db.execute("SELECT * FROM chats WHERE active=1 AND account_id=?", (aid,))
            for row in rows:
                key = (aid, row["id"])
                keys.setdefault(row["id"], []).append(key)
                if not row["backfilled"] or now - row["last_deep"] >= RECHECK_AFTER:
                    self.past[key] = None
                if row["last_sync"] is not None and (
                    self.force_heads
                    or row["id"] in changed
                    or row["catchup"]
                    or row["error"]
                    or now - row["last_sync"] >= HEAD_INTERVAL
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
                self.store.delete(targets[0], self.deletions.pop(cid))
        self.force_heads = False
        self.store.meta(last_error="catalog" if had_error else "")

    def event(self, event):
        kind = event.get("type")
        if kind in ("offline", "subscriptions.updated"):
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
        if len(targets) != 1 or kind.startswith("chat."):
            # Re-list chats for moves, unknown chats, ambiguous IDs or removed accounts.
            self.refresh_at = min(self.refresh_at, self.store.now() + 5)
            if len(targets) != 1 or kind == "chat.deleted":
                return
        key = targets[0]
        if kind == "message.deleted":
            self.store.delete(key, event.get("ids") or [])
        elif kind == "message.upserted":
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
        self.front[key] = None

    def lookup(self):
        (key, mid), _ = self.edits.popitem(last=False)
        if key in self.keys.get(key[1], ()):
            try:
                row = self.api.lookup(key[1], mid)
                if row:
                    self.store.upsert(key, [row])
            except BeeperError:
                self.store.error(key, "lookup_failed")

    def step(self):
        now = self.store.now()
        if now >= self.heartbeat:
            self.store.meta(heartbeat=now)
            self.heartbeat = now + 10
        if now >= self.refresh_at:
            self.refresh()
        for (key, history), (due, _) in list(self.retries.items()):
            if now >= due:
                (self.past if history else self.front)[key] = None
        if self.edits and (self.lookup_turn or not (self.front or self.past)):
            self.lookup_turn = False
            self.lookup()
            return True
        self.lookup_turn = True
        if not self.front and not self.past:
            return False
        history = bool(self.past and (not self.front or self.history_turn))
        self.history_turn = not history
        tasks = self.past if history else self.front
        key, _ = tasks.popitem(last=False)
        if key not in self.keys.get(key[1], ()):
            self.retries.pop((key, history), None)
            return True
        due, attempts = self.retries.get((key, history), (0, 0))
        if due > now:
            return True
        try:
            # Recheck the first page once a multi-page catch-up completes. Notifications
            # may have arrived while processing the older continuation.
            before = self.store.chat(key) if not history else None
            if self.store.page(self.api, key, history=history) or (
                before and before["catchup"] and before["head"] != self.store.chat(key)["head"]
            ):
                tasks[key] = None
            self.retries.pop((key, history), None)
            if (key, not history) in self.retries:
                self.store.error(key, "other_scan_pending")
        except PageNotReady:
            delay = (2, 5, 15, 30, 60)[min(attempts, 4)]
            self.retries[(key, history)] = (self.store.now() + delay, attempts + 1)
            if attempts >= 3:
                self.store.error(key, "waiting_for_page")
        except BeeperError as exc:
            # Expired or cyclic continuations can be rebuilt from the head, preserving all rows.
            if "pagination" in str(exc) or str(exc) in ("Beeper HTTP 400", "Beeper HTTP 422"):
                self.store.reset_scan(key, history)
            self.store.error(key, "page_failed")
            self.retries[(key, history)] = (self.store.now() + 60, attempts + 1)
        return True


def run_sync(api, path, allowed, token):
    store = Archive(path)
    sync = Sync(store, api, allowed)
    inbox = Queue(maxsize=256)
    threading.Thread(target=events, args=(token, inbox), daemon=True).start()
    try:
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
