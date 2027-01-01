"""A loopback-only Beeper HTTP fixture. All messages live in memory."""

import json
import secrets
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from urllib.parse import parse_qs, unquote, urlsplit

ACCOUNT_ID = "wechat-test"
CHAT_ID = "!abc:beeper.local"
ACCOUNT = {
    "accountID": ACCOUNT_ID,
    "network": "WeChat",
    "status": "connected",
    "bridge": {"id": "wechat", "provider": "cloud"},
}
CHAT = {
    "id": CHAT_ID,
    "accountID": ACCOUNT_ID,
    "network": "WeChat",
    "title": "File Transfer",
    "type": "single",
    "isReadOnly": False,
}
MESSAGE = {
    "id": "seed",
    "accountID": ACCOUNT_ID,
    "chatID": CHAT_ID,
    "text": "hello",
    "timestamp": "2026-01-01T00:00:00Z",
    "isSender": False,
}


@contextmanager
def fake_beeper():
    token = secrets.token_urlsafe(32)
    sent = []
    pending = {}
    lock = Lock()
    path = f"/v1/chats/{CHAT_ID}/messages"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data, code=200):
            encoded = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def authorized(self):
            if self.headers.get("Authorization") == f"Bearer {token}":
                return True
            self.reply({"error": "unauthorized"}, 401)
            return False

        def do_GET(self):
            if not self.authorized():
                return
            url = urlsplit(self.path)
            route = unquote(url.path)
            params = parse_qs(url.query)
            query = params.get("query", [""])[0].casefold()
            account_match = ACCOUNT_ID in params.get("accountIDs", [ACCOUNT_ID])
            if route == "/v1/accounts":
                return self.reply([ACCOUNT])
            if route in ("/v1/chats", "/v1/chats/search"):
                match = account_match and query in CHAT["title"].casefold()
                return self.reply({"items": [CHAT] if match else []})
            if route == f"/v1/chats/{CHAT_ID}":
                return self.reply(CHAT)
            if route in (path, "/v1/messages/search"):
                with lock:
                    history = [*reversed(pending.values()), MESSAGE]
                items = [m for m in history if account_match and query in m["text"].casefold()]
                return self.reply({"items": items[: int(params.get("limit", ["20"])[0])]})
            if route.startswith(path + "/"):
                with lock:
                    final = pending.get(route.removeprefix(path + "/"))
                if final:
                    return self.reply(final)
            self.reply({"error": "not found"}, 404)

        def do_POST(self):
            if not self.authorized():
                return
            if unquote(urlsplit(self.path).path) != path:
                return self.reply({"error": "not found"}, 404)
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                sent.append({"chatID": CHAT_ID, "text": body["text"]})
                key = f"m{len(sent)}"
                pending[key] = {
                    **MESSAGE,
                    "id": f"final-{len(sent)}",
                    "isSender": True,
                    "text": body["text"],
                    "sendStatus": {"status": "SUCCESS"},
                }
            self.reply({"chatID": CHAT_ID, "pendingMessageID": key})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", token, sent
        finally:
            server.shutdown()
            thread.join()
