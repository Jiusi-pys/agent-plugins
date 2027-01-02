"""Tailscale-only aggregate availability check. No changes to contacts, reminders or outbox."""

import hmac
import ipaddress
import json
import os
import sqlite3
import ssl
import time
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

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


class PrivatePreview(HTTPServer):
    def verify_request(self, request, address):
        request.settimeout(5)
        return address[0] == self.peer


class Handler(BaseHTTPRequestHandler):
    server_version = "Preview"
    sys_version = ""

    def log_message(self, *args):
        pass

    def do_GET(self):
        if (
            self.path != "/v1/preview"
            or self.headers.get("Origin")
            or not hmac.compare_digest(
                self.headers.get("Authorization", "").encode("latin-1"), self.server.auth
            )
        ):
            self.send_error(403)
            return
        try:
            status = validate(self.headers)
        except ValueError:
            self.send_error(400)
            return
        try:
            result = preview(self.server.data / "archive.sqlite3", time.time())
            target = self.server.data / "eventkit" / "status.json"
            tmp = target.with_suffix(".tmp")
            tmp.write_text(json.dumps(status))
            os.replace(tmp, target)
        except (sqlite3.Error, ValueError, OSError):
            self.send_error(503)
            return
        payload = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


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
