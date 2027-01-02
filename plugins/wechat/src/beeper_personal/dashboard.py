"""Same-user Linux loopback board, independent of the MCP HTTP and tunnel transports."""

import os
import sqlite3
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

from . import followup_store as board

PORT = 8765
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def owner(client, port):
    # Check the connecting socket, not the server end. Fail closed on unsupported hosts.
    if not client or client.host != "127.0.0.1":
        return False
    endpoints = [f"0100007F:{p:04X}" for p in (client.port, port)]
    try:
        with open("/proc/net/tcp", encoding="ascii") as stream:
            for line in stream:
                fields = line.split()
                if fields[1:3] == endpoints and fields[3] == "01":
                    return int(fields[7]) == os.getuid()
    except (OSError, ValueError, IndexError):
        pass
    return False


def eventkit_status(folder):
    from .apple_actions import apple_status

    state = apple_status(folder)
    state.pop("binding", None)
    return state if state["checked_ms"] is not None else None


def query_board(path, route, params, body):
    with board.connect(path, write=route == "change") as db:
        if route == "state" and params.get("scope") == "relationships":
            return board.relationships(db)
        if route == "state":
            data = board.state(db, params.get("filter", "pending"), int(params.get("offset", 0)))
            data["eventkit"] = eventkit_status(path.parent)
            return data
        if route == "item":
            return board.detail(db, int(params.get("id", 0)))
        if route == "messages":
            return board.recent(db, params.get("person_id"), params.get("q", ""))
        if route == "change" and isinstance(body, dict):
            return board.change(db, body)
    raise ValueError("无效的本地管理操作")


def create_app(path, port=PORT):
    pages = {
        route: Path(__file__).with_name(filename).read_text(encoding="utf8")
        for route, filename in (("/", "dashboard.html"), ("/relationships", "relationships.html"))
    }

    async def endpoint(request):
        name = request.path_params.get("name")
        origin = f"http://127.0.0.1:{port}"
        if (
            request.headers.getlist("host") != [f"127.0.0.1:{port}"]
            or request.headers.getlist("origin") not in ([], [origin])
            or (name and request.headers.get("sec-fetch-site", "same-origin") != "same-origin")
            or not await run_in_threadpool(owner, request.client, port)
        ):
            return PlainTextResponse("Forbidden", 403)
        if not name and request.method == "GET":
            return HTMLResponse(pages[request.url.path], headers=_HEADERS)
        if name not in ("state", "item", "messages", "change") or (request.method == "POST") != (
            name == "change"
        ):
            return PlainTextResponse("Not found", 404)
        body = None
        if name == "change":
            if (
                request.headers.getlist("origin") != [origin]
                or request.headers.get("x-wechat-dashboard") != "1"
                or request.headers.get("content-type", "").split(";")[0] != "application/json"
            ):
                return PlainTextResponse("Forbidden", 403)
            size = request.headers.get("content-length", "")
            if not size.isdecimal() or len(size) > 5 or int(size) > 16384:
                return PlainTextResponse("Too large", 413)
            try:
                body = await request.json()
            except (ValueError, RecursionError):
                return JSONResponse({"error": "JSON 格式错误"}, 400, headers=_HEADERS)
        try:
            result = await run_in_threadpool(query_board, path, name, request.query_params, body)
            return JSONResponse(result, headers=_HEADERS)
        except ValueError as exc:
            return JSONResponse(
                {"error": str(exc) if name == "change" else "记录或查询条件无效"}, 400, headers=_HEADERS
            )
        except sqlite3.IntegrityError:
            return JSONResponse(
                {"error": "记录冲突，请核对同一会话中已有的待回复"}, 409, headers=_HEADERS
            )
        except sqlite3.Error:
            return JSONResponse({"error": "归档暂不可用，请稍后重试"}, 503, headers=_HEADERS)

    return Starlette(
        routes=[
            *(Route(route, endpoint) for route in pages),
            Route("/api/{name}", endpoint, methods=["GET", "POST"]),
        ]
    )
