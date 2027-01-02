"""Paired Mac aggregate preview and receipt-only, one-shot EventKit handoff."""

import hmac
import ipaddress
import json
import os
import select
import sqlite3
import ssl
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# The systemd unit runs Python with -I. Load only this checkout's stdlib-only helper.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from beeper_personal import apple_actions as actions
from beeper_personal import social_apple

HOME = Path.home()
DATA = HOME / ".local/state/beeper-personal"
CONFIG = HOME / ".config/beeper-personal/eventkit.json"
PORT = 18766


def preview(path, now):
    result = {"mode": "local_simulation", "ready": False, "reply": 0, "task": 0}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        meta = dict(
            db.execute("SELECT key,value FROM meta WHERE key IN ('ws','heartbeat','last_error')")
        )
        if (
            meta.get("ws") != "online"
            or meta.get("last_error")
            or not 0 <= now - int(meta.get("heartbeat") or 0) < 120
        ):
            return result
        if not db.execute("SELECT 1 FROM accounts WHERE network='WeChat' AND error IS NULL").fetchone():
            return result
        result["ready"] = True
        for kind, n in db.execute("""
            SELECT f.kind, count(*) FROM followups f
            JOIN reminder_links r USING(followup_id)
            JOIN accounts a ON a.account_id=f.account_id
            JOIN chats c ON c.account_id=f.account_id AND c.id=f.chat_id
            JOIN effective_subscriptions s ON s.person_id=f.person_id AND s.event_id=f.event_id
            WHERE a.network='WeChat' AND c.kind='single' AND c.active=1 AND c.error IS NULL
            AND f.state='pending' AND f.stage='active' AND r.sync_state='simulated'
            AND r.synced_revision=f.revision AND r.external_id IS NULL GROUP BY f.kind"""):
            if kind in ("reply", "task"):
                result[kind] = n
    return result


def validate(headers):
    access = headers.get("X-EventKit-Access")
    if access not in ("full", "denied", "restricted", "other", "waiting"):
        raise ValueError
    numbers = [
        headers.get(k, "") for k in ("X-EventKit-Lists", "X-EventKit-Writable", "X-EventKit-iCloud")
    ]
    if any(not n.isascii() or not n.isdecimal() or len(n) > 5 for n in numbers):
        raise ValueError
    lists, writable, cloud = map(int, numbers)
    if cloud > lists or writable > lists or (access != "full" and lists):
        raise ValueError
    return {
        "bridge_version": "0.1.0",
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "authorization": access,
        "accessible_lists": lists,
        "writable_lists": writable,
        "icloud_lists": cloud,
        "write_enabled": False,
    }


class PrivatePreview(ThreadingHTTPServer):
    def verify_request(self, request, address):
        request.settimeout(5)
        return address[0] == self.peer


class Handler(BaseHTTPRequestHandler):
    server_version = "Preview"
    sys_version = ""

    def log_message(self, *args):
        pass

    def _reply(self, result):
        payload = json.dumps(result, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _allowed(self):
        return (
            not self.headers.get("Origin")
            and not self.headers.get("Transfer-Encoding")
            and self.headers.get("Content-Length", "0") == "0"
            and hmac.compare_digest(
                self.headers.get("Authorization", "").encode("latin-1"), self.server.auth
            )
        )

    def do_GET(self):
        if self.path != "/v1/preview" or not self._allowed():
            self.send_error(403)
            return
        self._poll(legacy=True)

    def do_POST(self):
        if not self._allowed() or self.headers.get_all("X-EventKit-Version") != [actions.VERSION]:
            self.send_error(403)
            return
        if self.path == "/v2/poll":
            self._poll(legacy=False)
            return
        if self.path != "/v2/receipt":
            self.send_error(403)
            return
        try:
            ok = actions.receipt(
                self.server.data,
                self.headers.get("X-EventKit-Delivery"),
                self.headers.get("X-EventKit-Result"),
            )
            if ok:
                self._reply({"accepted": True})
            else:
                self.send_error(409)
        except (sqlite3.Error, OSError):
            self.send_error(503)

    def _poll(self, *, legacy):
        try:
            status = validate(self.headers)
            if not legacy:
                values = self.headers.get_all("X-EventKit-Social", [])
                if len(values) != 1 or "X-EventKit-Default" in self.headers:
                    raise ValueError
                binding = None if values[0] == "none" else values[0]
                if binding is not None and (
                    actions.ID.fullmatch(binding) is None or not status["writable_lists"]
                ):
                    raise ValueError
                status.update(
                    bridge_version=actions.VERSION,
                    binding=binding,
                    social_writable=binding is not None,
                    write_enabled=binding is not None and status["authorization"] == "full",
                )
        except ValueError:
            self.send_error(400)
            return
        try:
            data = self.server.data
            poll = actions.open_poll(data, status)
            try:
                try:
                    result = preview(data / "archive.sqlite3", time.time())
                except (sqlite3.Error, ValueError, OSError):
                    result = {"mode": "local_simulation", "ready": False, "reply": 0, "task": 0}
                if poll:
                    end = time.monotonic() + actions.POLL_MS / 1000
                    next_check = 0
                    while time.monotonic() < end:
                        # The client never pipelines. EOF or more input invalidates this poll.
                        if select.select([self.connection], [], [], 0.2)[0]:
                            return
                        item = actions.claim(data, poll)
                        if not item and time.monotonic() >= next_check:
                            next_check = time.monotonic() + 1
                            item = social_apple.claim(data, poll)
                        if item:
                            result["action"] = item
                            break
            finally:
                if poll:
                    actions.close_poll(data, poll)
            self._reply(result)
        except (sqlite3.Error, ValueError, OSError):
            self.send_error(503)


if __name__ == "__main__":
    os.umask(0o077)
    if CONFIG.stat().st_mode & 0o077:
        raise SystemExit("Protect the pairing file")
    cfg = json.loads(CONFIG.read_text())
    if (
        any(
            ipaddress.ip_address(cfg[k]) not in ipaddress.ip_network("100.64.0.0/10")
            for k in ("local", "peer")
        )
        or len(cfg["token"]) < 40
    ):
        raise SystemExit("Invalid private pairing")
    (DATA / "eventkit").mkdir(exist_ok=True, mode=0o700)
    with PrivatePreview((cfg["local"], PORT), Handler) as http:
        http.data = DATA
        http.peer = cfg["peer"]
        http.auth = ("Bearer " + cfg["token"]).encode("ascii")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        certs = CONFIG.parent / "eventkit-tls"
        tls.load_cert_chain(certs / "server.pem", certs / "server.key")
        http.socket = tls.wrap_socket(http.socket, server_side=True, do_handshake_on_connect=False)
        http.serve_forever()
