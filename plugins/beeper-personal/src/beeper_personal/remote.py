"""OAuth-only ASGI gateway. Run behind an HTTPS reverse proxy on a separate loopback port."""

import re
import time
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

from mcp.server.transport_security import RequestBodyLimitMiddleware, TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse

from .oauth import Provider
from .server import build


def public_host(origin):
    parts = urlsplit(origin)
    host = parts.hostname or ""
    if (
        not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
        or parts.port == 0
        or origin != "https://" + host + (f":{parts.port}" if parts.port else "")
    ):
        raise ValueError("Expected a canonical HTTPS origin without a trailing slash")
    return parts.netloc


def remote_app(api, q, allowed, store, origin, *, writable=False):
    host = public_host(origin)
    provider = Provider(store, origin, writable)
    if store.resource != provider.resource:
        raise ValueError("OAuth store does not match the remote resource")

    security = TransportSecuritySettings(allowed_hosts=[host], allowed_origins=[origin])

    def service(write):
        return build(api, q, allowed, writable=write, transport_security=security).streamable_http_app()

    reader = service(False)
    writer = service(True) if writable else None

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            for srv in (reader, writer):
                if srv is not None:
                    await stack.enter_async_context(srv.router.lifespan_context(srv))
            yield

    oauth = Starlette(routes=provider.routes(), lifespan=lifespan)
    oauth.router.redirect_slashes = False
    bounded = RequestBodyLimitMiddleware(oauth, 16384)
    challenge = (
        f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource/mcp", '
        f'scope="{" ".join(provider.scopes)}"'
    )
    # Single-owner service. Never trust client-supplied forwarding headers for rate limits.
    limits = {path: deque() for path in ("/register", "/authorize", "/approve", "/token", "/revoke")}

    async def gateway(scope, receive, send):
        if scope["type"] == "lifespan":
            return await oauth(scope, receive, send)
        headers = Headers(scope=scope)
        path = scope["path"]

        async def safe_send(event):
            if event["type"] == "http.response.start":
                out = MutableHeaders(scope=event)
                out["Cache-Control"] = "no-store"
                out["Referrer-Policy"] = "same-origin"
                out["X-Content-Type-Options"] = "nosniff"
                out["X-Frame-Options"] = "DENY"
                out["Content-Security-Policy"] = (
                    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                    "frame-ancestors 'none'; form-action 'self' https://chatgpt.com"
                )
            await send(event)

        if (
            headers.getlist("host") != [host]
            or headers.getlist("origin") not in ([], [origin])
            or len(headers.getlist("authorization")) > 1
        ):
            result = PlainTextResponse("Forbidden", 403)
        elif scope["query_string"] and path not in ("/authorize", "/consent"):
            result = PlainTextResponse("Not found", 404)
        elif path == "/mcp":
            scheme, _, token = headers.get("authorization", "").partition(" ")
            access = store.access(token) if scheme.lower() == "bearer" and len(token) == 43 else None
            if (
                access
                and access.resource == provider.resource
                and "read" in access.scopes
                and set(access.scopes) <= set(provider.scopes)
            ):
                app = writer if "write" in access.scopes else reader
                return await app(scope, receive, safe_send)
            result = PlainTextResponse("Unauthorized", 401, headers={"WWW-Authenticate": challenge})
        else:
            if path in limits:
                bucket = limits[path]
                now = time.monotonic()
                while bucket and bucket[0] <= now - 60:
                    bucket.popleft()
                if len(bucket) >= (12 if path == "/register" else 60):
                    return await PlainTextResponse("Too many requests", 429)(scope, receive, safe_send)
                bucket.append(now)
            if scope["method"] == "POST" and path in limits:
                mime = "application/json" if path == "/register" else "application/x-www-form-urlencoded"
                if headers.get("content-type", "").partition(";")[0].strip().lower() != mime:
                    return await PlainTextResponse("Bad content type", 415)(scope, receive, safe_send)
            return await bounded(scope, receive, safe_send)
        await result(scope, receive, safe_send)

    return gateway
