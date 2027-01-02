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

from . import social_approval as approvals
from .dashboard import query_board
from .social_actions import social_tick
from .social_view import project

PORT = 8766
PAGES = ("/", "/users", "/events", "/actions", "/hooks", "/decisions", "/capabilities", "/control")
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
        if route not in (
            "view",
            "control",
            "preview",
            "decide",
            "board-state",
            "board-item",
            "board-messages",
            "board-change",
        ) or ((route in ("preview", "decide", "board-change")) != (req.method == "POST")):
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
