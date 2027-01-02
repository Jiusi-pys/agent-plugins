"""Exercise the installed OpenAI runtime on loopback only. No real key, remote calls or sends."""

import datetime
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from beeper_personal import tunnel as t

os.umask(0o077)
if __name__ != "__main__":
    raise RuntimeError("Run this check as a script")
commands = [
    (
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "offline-test", "version": "1"},
        },
    ),
    ("tools/list", {}),
    ("tools/call", {"name": "beeper_status", "arguments": {}}),
    ("tools/call", {"name": "archive_status", "arguments": {}}),
]
count = len(commands)
replies = []


class LoopbackControlPlane(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        obj = {"id": "tunnel_" + "a" * 32, "object": "tunnel", "name": "loopback"}
        if "/poll" in self.path:
            time.sleep(0.25)
            obj = {"commands": []}
            if commands and len(replies) + len(commands) == count:
                op, params = commands.pop(0)
                obj["commands"].append(
                    {
                        "command_type": "jsonrpc",
                        "request_id": str(uuid.uuid4()),
                        "shard_token": "test",
                        "created_at": datetime.datetime.now(datetime.UTC).isoformat(),
                        "jsonrpc": {
                            "jsonrpc": "2.0",
                            "id": len(replies) + 1,
                            "method": op,
                            "params": params,
                        },
                    }
                )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        # A long poll may be pending when the test terminates the client.
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(json.dumps(obj).encode())

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        replies.append(json.loads(data)["resp_json"])
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")


srv = ThreadingHTTPServer(("127.0.0.1", 0), LoopbackControlPlane)
threading.Thread(target=srv.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory() as d:
    p = Path(d)
    t.KEY = p / "dummy.key"
    t.SOCKET = p / "health.sock"
    t.KEY.write_text("dummy-for-loopback")
    cfg = t.profile("tunnel_" + "a" * 32, "write")
    cfg["control_plane"]["base_url"] = "http://127.0.0.1:" + str(srv.server_port)
    f = p / "config.yaml"
    f.write_text(json.dumps(cfg))
    proc = subprocess.Popen(
        [t.BIN, "run", "--config", str(f)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
    )
    try:
        for _ in range(40):
            time.sleep(0.4)
            if len(replies) >= count or proc.poll() is not None:
                break
        assert len(replies) == count
        report = t.status()
        assert report["poll_ok"] and report["initialized"] and report["can_confirm"]
        listing = replies[1]["result"]["tools"]
        names = {tool["name"] for tool in listing}
        followups = {
            "list_wechat_followups",
            "get_wechat_followup",
            "list_wechat_contacts",
            "get_wechat_contact",
            "list_wechat_rules",
            "list_wechat_sources",
            "manage_wechat_contact",
            "manage_wechat_followup",
        }
        enabled = "WeChat" in (Path.home() / ".config/beeper-personal/networks").read_text().split()
        assert (names & followups) == (followups if enabled else set())
        assert len(listing) == len(names) == report["tools"] == (25 if enabled else 17)
        for reply in replies[2:]:
            assert not reply["result"]["isError"]
            obj = reply["result"]["structuredContent"]
            assert obj.get("queue", obj)["worker_alive"]
        print(f"Local simulation passed: official runtime, {len(names)} tools, worker and sync alive.")
    finally:
        proc.terminate()
        proc.communicate(timeout=7)
        srv.shutdown()
        srv.server_close()
