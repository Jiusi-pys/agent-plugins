"""Owner-only console bound to the local Tailscale IPv4 address. Never trust proxy headers."""

import ipaddress
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import time
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

from . import apple_actions, social_buffer
from . import social_approval as approvals
from . import social_grants as grants
from .dashboard import query_board
from .followup_store import connect, milliseconds
from .social_actions import social_tick
from .social_view import digest, project
from .wechat_listener import transaction

PORT = 8766
PAGES = (
    "/",
    "/users",
    "/events",
    "/actions",
    "/hooks",
    "/decisions",
    "/audit",
    "/lifecycle",
    "/scheduler",
    "/digest",
    "/capabilities",
    "/control",
)
GRANT_POST = ("grant-preview", "grant-approve", "grant-revoke")
EVENING_POST = ("evening-preview", "evening-approve", "evening-dismiss")
POST_ROUTES = ("preview", "decide", "board-change", *GRANT_POST, *EVENING_POST)
GET_ROUTES = (
    "view",
    "control",
    "board-state",
    "board-item",
    "board-messages",
    "lifecycle",
    "audit",
    "scheduler",
    "digest",
    "evening",
)
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Resource-Policy": "same-origin",
}
NET = ipaddress.ip_network("100.64.0.0/10")


def _tailscale(*args):
    return json.loads(
        subprocess.check_output(["/usr/bin/tailscale", *args], timeout=4, stderr=subprocess.DEVNULL)
    )


def _identity(addr):
    info = _tailscale("whois", "--json", addr)
    user = info["Node"]["User"]
    if not user or info["UserProfile"]["ID"] != user or info["Node"].get("Tags"):
        raise ValueError("Not a personal Tailscale node")
    return user


def _local_owner(host, port, clientport):
    addr = socket.inet_aton(host)[::-1].hex().upper()
    with open("/proc/net/tcp", encoding="ascii") as f:
        for line in f:
            row = line.split()
            if row[1:4] == [f"{addr}:{clientport:04X}", f"{addr}:{port:04X}", "01"]:
                return int(row[7]) == os.getuid()
    return False


def allowed(host, port, client):
    try:
        addr = client.host
        if ipaddress.ip_address(addr) not in NET:
            return False
        if addr == host:
            return _local_owner(host, port, client.port)
        return _identity(addr) == _identity(host)
    except (ValueError, AttributeError, OSError, TypeError, KeyError, subprocess.SubprocessError):
        return False


def _apple_binding(data):
    """Only the paired Mac can identify its current Social list."""
    status = apple_actions.apple_status(data)
    return status.get("binding") if status.get("ready") is True else None


def create_app(data, host, port=PORT):
    if ipaddress.ip_address(host) not in NET:
        raise ValueError("Tailscale IPv4 required")
    authority = f"{host}:{port}"
    origin = "http://" + authority
    csrf = secrets.token_urlsafe(32)
    template = Path(__file__).with_name("social_console.html").read_text()

    pages = {page: template for page in PAGES}
    for page, file in (
        ("/control/relationships", "relationships.html"),
        ("/control/followups", "dashboard.html"),
    ):
        html = Path(__file__).with_name(file).read_text()
        pages[page] = (
            html.replace("<script>", '<script nonce="__NONCE__">')
            .replace("<style>", '<style nonce="__NONCE__">')
            .replace("仅本机", "本人私网")
            .replace('href="/"', 'href="/control/followups"')
            .replace("'/relationships", "'/control/relationships")
            .replace("'/api/", "'/api/board-")
            .replace("'X-Wechat-Dashboard':'1'", "'X-Social-CSRF':'" + csrf + "'")
            .replace(
                '<header class="row spread">',
                '<header class="row spread"><a href="/control">← 控制页</a>',
            )
        )

    def api(route, payload, params):
        if route.startswith("board-"):
            try:
                return query_board(data / "archive.sqlite3", route[6:], params, payload)
            except ValueError as exc:
                if route == "board-change":
                    raise
                raise ValueError("记录或查询条件无效") from exc
        if route == "audit":
            from . import social_audit

            mode = params.get("mode")
            pk = params.get("msg_pk")
            if (
                set(params) - {"mode", "msg_pk"}
                or len(params.multi_items()) != len(params)
                or mode not in (None, "live", "replay")
                or pk is not None
                and (
                    mode is None
                    or not pk.isascii()
                    or not pk.isdecimal()
                    or len(pk) > 19
                    or not 0 < int(pk) < 2**63
                )
            ):
                raise ValueError("请核对审计来源和消息编号")
            with connect(data / "archive.sqlite3") as db:
                return social_audit.inspect(db, mode=mode, msg_pk=int(pk) if pk else None)
        if route in ("digest", "evening"):
            if set(params) - {"day"} or len(params.multi_items()) != len(params):
                raise ValueError("日报只接受一个日期")
            with connect(data / "archive.sqlite3") as db:
                if route == "digest":
                    return digest(db, day=params.get("day"), private=True)
                from . import social_evening

                return social_evening.overview(db, day=params.get("day"), private=True)
        if route in EVENING_POST:
            from . import social_evening

            if params or not isinstance(payload, dict):
                raise ValueError("请按原计划核对本人选择")
            if (
                route == "evening-preview"
                and set(payload) == {"id", "due_ms"}
                and all(type(n) is int and 0 < n < 2**63 for n in payload.values())
            ):
                return social_evening.preview(data, payload)
            if (
                route == "evening-approve"
                and set(payload) == {"token", "approve"}
                and payload["approve"] is True
                and isinstance(payload["token"], str)
                and payload["token"]
            ):
                return social_evening.approve(data, payload)
            if (
                route == "evening-dismiss"
                and set(payload) == {"id", "dismiss"}
                and type(payload["id"]) is int
                and 0 < payload["id"] < 2**63
                and payload["dismiss"] is True
            ):
                return social_evening.dismiss(data, payload)
            raise ValueError("请逐项预览并明确批准，或确认忽略")
        if route == "scheduler":
            from .social_poll import scheduler

            if params:
                raise ValueError("调度总览不接收查询参数")
            with connect(data / "archive.sqlite3") as db:
                return scheduler(db, private=True)
        if route == "lifecycle":
            from . import social_lifecycle

            with connect(data / "archive.sqlite3") as db:
                return {
                    **social_lifecycle.overview(db),
                    "buffer_enabled": social_buffer.enabled(db),
                    "role_enabled": social_buffer.role_enabled(db),
                    **grants.overview(db, milliseconds()),
                    "apple_ready": bool(_apple_binding(data)),
                    "csrf": csrf,
                }
        if route in GRANT_POST and isinstance(payload, dict):
            if params or "binding" in payload:
                raise ValueError("清单绑定只能由配对的 Mac 提供")
            # Read before opening the archive write transaction. Revoking an
            # existing grant must work even when the bridge is offline.
            binding = None
            if route == "grant-approve" or (
                route == "grant-preview" and payload.get("execution") == "apple"
            ):
                binding = _apple_binding(data)
            with connect(data / "archive.sqlite3", write=True) as db, transaction(db):
                grants.ensure(db)
                now = milliseconds()
                if route == "grant-preview":
                    return grants.preview(db, payload, now, binding=binding)
                if (
                    route == "grant-approve"
                    and set(payload) == {"token", "approve"}
                    and payload["approve"] is True
                ):
                    return grants.approve(db, payload["token"], now, binding=binding)
                if (
                    route == "grant-revoke"
                    and set(payload) == {"id", "revoke"}
                    and payload["revoke"] is True
                ):
                    return grants.revoke(db, payload["id"], now)
                raise ValueError("需明确批准预览或撤销指定授权")
        if route == "view":
            return {
                **project(data),
                **approvals.capabilities(data),
                "model": "gpt-6-luna",
                "effort": "high",
            }
        if route == "control":
            return {**approvals.control(data), "csrf": csrf}
        if route == "preview":
            return approvals.stage(data, payload, "控制页")
        if route == "decide" and isinstance(payload, dict) and set(payload) == {"approve", "request_id"}:
            return approvals.decide(data, payload["request_id"], payload["approve"])
        raise ValueError("控制请求无效")

    async def endpoint(req):
        h = req.headers
        route = req.path_params.get("route")
        if (
            h.getlist("host") != [authority]
            or h.getlist("origin") not in ([], [origin])
            or (route and h.get("sec-fetch-site", "same-origin") != "same-origin")
            or not await run_in_threadpool(allowed, host, port, req.client)
        ):
            return PlainTextResponse("Forbidden", 403, headers=HEADERS)
        if not route:
            nonce = secrets.token_urlsafe(24)
            csp = f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            return HTMLResponse(
                pages[req.url.path].replace("__NONCE__", nonce),
                headers={**HEADERS, "Content-Security-Policy": csp},
            )
        if route not in (POST_ROUTES if req.method == "POST" else GET_ROUTES):
            return PlainTextResponse("Not found", 404, headers=HEADERS)
        body = None
        if req.method == "POST":
            if (
                h.getlist("origin") != [origin]
                or h.get("content-type", "").split(";")[0] != "application/json"
                or not secrets.compare_digest(h.get("x-social-csrf", "").encode(), csrf.encode())
            ):
                return JSONResponse({"error": "请刷新控制页重新核对"}, 403, headers=HEADERS)
            size = h.get("content-length", "")
            if not size.isdecimal() or len(size) > 5 or int(size) > 32768:
                return JSONResponse({"error": "请求过大"}, 413, headers=HEADERS)
            try:
                body = await req.json()
            except (ValueError, RecursionError):
                return JSONResponse({"error": "无效请求"}, 400, headers=HEADERS)
        try:
            result = await run_in_threadpool(api, route, body, req.query_params)
            return JSONResponse(result, headers=HEADERS)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, 400, headers=HEADERS)
        except (sqlite3.Error, OSError):
            return JSONResponse({"error": "服务暂不可用，请先核对审批记录"}, 503, headers=HEADERS)

    return Starlette(
        routes=[
            *(Route(p, endpoint) for p in pages),
            Route("/api/{route}", endpoint, methods=["GET", "POST"]),
        ]
    )


def serve(data, config):
    status = _tailscale("status", "--json")
    host = status["Self"]["TailscaleIPs"][0]
    if status["BackendState"] != "Running" or _identity(host) != status["Self"]["UserID"]:
        raise RuntimeError("Individual Tailscale node required")
    link = config / "social-url"
    link.write_text(f"http://{host}:{PORT}")
    uvicorn.run(
        create_app(data, host),
        host=host,
        port=PORT,
        ws="none",
        proxy_headers=False,
        access_log=False,
        log_level="warning",
    )


def tick(data, config):
    while True:
        if "WeChat" in (config / "networks").read_text().splitlines():
            social_tick(data)
        time.sleep(3)
