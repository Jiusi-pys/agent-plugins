"""Single-user ChatGPT OAuth authorization server for the remote MCP only."""

import base64
import re
from html import escape
from urllib.parse import unquote, urlencode

from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import AuthenticationError
from mcp.server.auth.provider import (
    AuthorizeError,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from .oauth_store import Store

CALLBACK = re.compile(
    r"https://chatgpt\.com/(?:connector_platform_oauth_redirect|connector/oauth/[A-Za-z0-9_-]{1,256})"
)
METHODS = ["none", "client_secret_post", "client_secret_basic"]


def invalid(error="invalid_request", status=400):
    return JSONResponse({"error": error}, status)


class Provider:
    def __init__(self, store: Store, origin: str, writable: bool):
        self.store = store
        self.origin = origin
        self.resource = origin + "/mcp"
        self.scopes = ["read", "offline_access"]
        if writable:
            self.scopes.append("write")

    async def get_client(self, client_id):
        return self.store.client(client_id)

    async def register_client(self, client_info):
        if not client_info.redirect_uris or not all(
            CALLBACK.fullmatch(str(uri)) for uri in client_info.redirect_uris
        ):
            raise RegistrationError("invalid_redirect_uri", "Only ChatGPT callbacks are accepted")
        if client_info.token_endpoint_auth_method not in METHODS:
            raise RegistrationError("invalid_client_metadata", "Unsupported client authentication")
        try:
            self.store.register(client_info)
        except ValueError:
            raise RegistrationError("invalid_client_metadata", "Cannot register client") from None

    async def authorize(self, client, params):
        if params.resource not in (None, self.resource):
            raise AuthorizeError("invalid_request", "Invalid resource")
        if not params.state or not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "Expected state and S256 PKCE")
        params.resource = self.resource
        params.scopes = params.scopes or (client.scope or "read").split()
        if "read" not in params.scopes or not set(params.scopes) <= set(self.scopes):
            raise AuthorizeError("invalid_scope", "Invalid permissions")
        try:
            rid = self.store.pending(client.client_id, params)
        except ValueError:
            raise AuthorizeError("temporarily_unavailable") from None
        return self.origin + "/consent?" + urlencode({"request_id": rid})

    async def load_authorization_code(self, client, authorization_code):
        return self.store.code(client.client_id, authorization_code)

    async def exchange_authorization_code(self, client, authorization_code):
        try:
            if not set(authorization_code.scopes) <= set(self.scopes):
                raise ValueError
            return self.store.exchange(client.client_id, authorization_code.code)
        except ValueError:
            raise TokenError("invalid_grant") from None

    async def load_refresh_token(self, client, refresh_token):
        return self.store.refresh(client.client_id, refresh_token)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        try:
            if "read" not in scopes or not set(scopes) <= set(self.scopes):
                raise ValueError
            return self.store.rotate(client.client_id, refresh_token.token, scopes)
        except ValueError:
            raise TokenError("invalid_grant") from None

    async def authenticate_request(self, request):
        # Keep DCR client secrets hashed at rest, including for HTTP Basic clients.
        form = await request.form()
        method, client_id, secret = "none", form.get("client_id"), None
        if "authorization" in request.headers:
            scheme, _, data = request.headers["authorization"].partition(" ")
            if scheme.lower() != "basic" or "client_secret" in form:
                raise AuthenticationError("Bad authentication method")
            try:
                raw = base64.b64decode(data, validate=True).decode()
                cid, password = raw.split(":", 1)
            except ValueError:
                raise AuthenticationError("Invalid credentials") from None
            if client_id is not None and unquote(cid) != client_id:
                raise AuthenticationError("Conflicting client ID")
            method, client_id, secret = "client_secret_basic", unquote(cid), unquote(password)
        elif "client_secret" in form:
            method, secret = "client_secret_post", form["client_secret"]
        client = self.store.client(client_id, secret) if client_id else None
        if client is None or client.token_endpoint_auth_method != method:
            raise AuthenticationError("Invalid credentials")
        return client

    async def token(self, request):
        form = await request.form()
        if form.get("resource", self.resource) != self.resource:
            return invalid("invalid_target")
        if "code_verifier" in form and not re.fullmatch(
            r"[A-Za-z0-9._~-]{43,128}", form["code_verifier"]
        ):
            return invalid("invalid_grant")
        # SDK requires a form client_id even for Basic. Supply the authenticated ID.
        if "client_id" not in form and "authorization" in request.headers:
            try:
                client = await self.authenticate_request(request)
            except AuthenticationError:
                return invalid("invalid_client", 401)
            body = urlencode({**form, "client_id": client.client_id}).encode()

            async def receive():
                return {"type": "http.request", "body": body}

            request = Request(request.scope, receive)
        return await TokenHandler(self, self).handle(request)

    async def revoke(self, request):
        try:
            client = await self.authenticate_request(request)
        except AuthenticationError:
            return invalid("invalid_client", 401)
        form = await request.form()
        if not form.get("token"):
            return invalid()
        self.store.revoke(form["token"], client.client_id)
        return Response(status_code=200)

    async def consent(self, request):
        rid = request.query_params.get("request_id", "")
        pending = self.store.request(rid)
        if not pending:
            return PlainTextResponse("授权请求已失效，请从 ChatGPT 重新连接。", 400)
        _, params = pending
        if not set(params.scopes) <= set(self.scopes):
            return invalid("invalid_scope")
        write = "write" in params.scopes
        access = "读写" if write else "只读"
        warning = (
            "<li>授权读写后还可以发送消息、预约、修改和取消任务。请逐次核对发送预览。</li>"
            if write
            else ""
        )
        write_button = (
            '<button type="submit" name="role" value="write">授权读写并返回 ChatGPT</button>'
            if write
            else ""
        )
        refresh = (
            "<li>可在后台续期，直到撤销授权或刷新令牌过期。</li>"
            if "offline_access" in params.scopes
            else ""
        )
        return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权 ChatGPT · Beeper Personal</title>
<style>body{{font:16px/1.65 system-ui;color:#142b36;background:#f3f6f7;margin:6vh auto;
max-width:31rem;padding:1.4rem}}main{{background:white;border:1px solid #d7e1e4;
border-radius:16px;padding:1.6rem}}h1{{font-size:1.45rem}}strong{{color:#00675d}}
ul{{padding-left:1.3rem}}input,button{{width:100%;box-sizing:border-box;font:inherit;
border:1px solid #a2b6bd;padding:.65rem;border-radius:8px;margin:.5rem 0}}
button{{background:#00675d;color:white;border:none;cursor:pointer}}small{{color:#48616c}}</style>
<main><strong>Beeper Personal · {access}</strong><h1>允许 ChatGPT 访问个人消息？</h1>
<ul><li>可读取已开放平台的会话、聊天归档和发送记录。</li>{warning}{refresh}</ul>
<p>仅当你刚在自己的 ChatGPT 中发起连接时继续。不要使用他人提供的授权链接。</p>
<form method="post" action="/approve">
<input type="hidden" name="request_id" value="{escape(rid, quote=True)}">
<label>一次性配对码<input type="password" name="pairing_code" required autocomplete="off"
 maxlength="128" spellcheck="false"></label>
<small>在 Ubuntu 上运行 scripts/remote.sh pair 获取。请勿将配对码发到聊天中。</small>
<button type="submit" name="role" value="read">仅授权读取并返回 ChatGPT</button>{write_button}</form>
<small>关闭此页即可放弃，本次请求 5 分钟内有效。</small></main></html>""")

    async def approve(self, request):
        if request.headers.get("origin") != self.origin:
            return invalid("access_denied", 403)
        form = await request.form()
        rid = form.get("request_id", "")
        req = self.store.request(rid)
        if not req or not set(req[1].scopes) <= set(self.scopes):
            return invalid("access_denied", 403)
        _, params = req
        scopes = list(params.scopes)
        if form.get("role") != "write" and "write" in scopes:
            scopes.remove("write")
        try:
            code = self.store.approve(rid, form.get("pairing_code", "").strip(), scopes)
        except ValueError:
            return PlainTextResponse("配对码错误或请求已过期。请返回重试或从 ChatGPT 重新连接。", 403)
        callback = construct_redirect_uri(
            str(params.redirect_uri), code=code.code, state=params.state, iss=self.origin
        )
        return RedirectResponse(callback, 303)

    def routes(self):
        origin = self.origin
        options = ClientRegistrationOptions(
            enabled=True, default_scopes=self.scopes, valid_scopes=self.scopes
        )

        async def metadata(request):
            return JSONResponse(
                {
                    "issuer": origin,
                    "authorization_endpoint": origin + "/authorize",
                    "token_endpoint": origin + "/token",
                    "registration_endpoint": origin + "/register",
                    "revocation_endpoint": origin + "/revoke",
                    "scopes_supported": self.scopes,
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": METHODS,
                    "revocation_endpoint_auth_methods_supported": METHODS,
                    "authorization_response_iss_parameter_supported": True,
                }
            )

        async def protected(request):
            return JSONResponse(
                {
                    "resource": self.resource,
                    "authorization_servers": [origin],
                    "scopes_supported": self.scopes,
                    "bearer_methods_supported": ["header"],
                    "resource_name": "Beeper Personal",
                }
            )

        async def authorize(request):
            result = await AuthorizationHandler(self).handle(request)
            location = result.headers.get("location", "")
            if location.startswith("https://chatgpt.com/"):
                # RFC 9207 includes the issuer on authorization errors too.
                result.headers["location"] = construct_redirect_uri(location, iss=origin)
            return result

        async def register(request):
            try:
                return await RegistrationHandler(self, options).handle(request)
            except (ValueError, RecursionError):
                return invalid("invalid_client_metadata")

        return [
            Route("/.well-known/oauth-authorization-server", metadata),
            Route("/.well-known/oauth-protected-resource", protected),
            Route("/.well-known/oauth-protected-resource/mcp", protected),
            Route("/register", register, methods=["POST"]),
            Route("/authorize", authorize),
            Route("/consent", self.consent),
            Route("/approve", self.approve, methods=["POST"]),
            Route("/token", self.token, methods=["POST"]),
            Route("/revoke", self.revoke, methods=["POST"]),
        ]
