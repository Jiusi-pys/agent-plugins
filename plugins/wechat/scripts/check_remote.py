"""OAuth/MCP deployment smoke test. Credentials never leave loopback, logs contain only counts."""

import argparse
import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx

from beeper_personal.remote_admin import settings

CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"


def discover(c, origin):
    challenge = c.get("/mcp")
    assert challenge.status_code == 401
    path = "/.well-known/oauth-protected-resource/mcp"
    assert f'resource_metadata="{origin}{path}"' in challenge.headers["www-authenticate"]
    resource = c.get(path).json()
    assert resource["resource"] == origin + "/mcp"
    assert resource["authorization_servers"] == [origin]
    meta = c.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == origin and meta["registration_endpoint"] == origin + "/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert c.get("/mcp", headers={"origin": "https://untrusted.invalid"}).status_code == 403
    assert c.get("/mcp?token=bad").status_code == 404
    assert c.get("/v1/accounts").status_code == 404
    print("OAuth discovery, mandatory authentication and origin/path checks OK")


def exercise(c, store, origin, writable):
    # No redirects to ChatGPT, and no real client secret or Beeper token needed.
    reg = c.post("/register", json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"})
    assert reg.status_code == 201
    client = reg.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    common = {"client_id": client, "resource": store.resource}
    params = {
        **common,
        "response_type": "code",
        "state": state,
        "redirect_uri": CALLBACK,
        "scope": "read offline_access" + (" write" if writable else ""),
        "code_challenge_method": "S256",
        "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("="),
    }
    response = c.get("/authorize", params=params)
    assert response.status_code == 302
    consent = urlsplit(response.headers["location"])
    assert consent.path == "/consent" and "https://" + consent.netloc == origin
    rid = parse_qs(consent.query)["request_id"][0]
    page = c.get("/consent", params={"request_id": rid})
    assert page.status_code == 200 and "pairing_code" in page.text
    callback = c.post(
        "/approve",
        headers={"origin": origin},
        data={"request_id": rid, "pairing_code": store.pair(), "role": "write" if writable else "read"},
    )
    assert callback.status_code == 303
    location = callback.headers["location"]
    assert location.partition("?")[0] == CALLBACK
    query = parse_qs(urlsplit(location).query)
    assert query["state"] == [state] and query["iss"] == [origin]
    response = c.post(
        "/token",
        data={
            **common,
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": CALLBACK,
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 200
    session = response.json()

    def rpc(method, params):
        response = c.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer " + session["access_token"],
            },
            json={"jsonrpc": "2.0", "method": method, "id": 1, "params": params},
        )
        assert response.status_code == 200
        return response.json()["result"]

    try:
        init = rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "loopback-test", "version": "1"},
            },
        )
        assert "tools" in init["capabilities"]
        tools = {t["name"] for t in rpc("tools/list", {})["tools"]}
        assert ("confirm_message" in tools) == writable
        for name in ("beeper_status", "archive_status"):
            result = rpc("tools/call", {"name": name, "arguments": {}})
            assert not result["isError"]
            status = result["structuredContent"]
            if name == "beeper_status":
                assert status["writable"] == writable and status["queue"]["worker_alive"]
            else:
                assert status["worker_alive"]
        response = c.post(
            "/token",
            data={**common, "grant_type": "refresh_token", "refresh_token": session["refresh_token"]},
        )
        assert response.status_code == 200
        session = response.json()
        assert rpc("tools/list", {})["tools"]
        response = c.post("/revoke", data={"client_id": client, "token": session["access_token"]})
        assert response.status_code == 200
        assert (
            c.get("/mcp", headers={"Authorization": "Bearer " + session["access_token"]}).status_code
            == 401
        )
        print(len(tools), "tools; PKCE, worker, sync, refresh, revocation OK")
    finally:
        store.revoke(session["access_token"], client)


def main():
    parser = argparse.ArgumentParser()
    op = parser.add_mutually_exclusive_group()
    op.add_argument("--public", action="store_true", help="HTTPS discovery only; no login")
    op.add_argument("--exercise", action="store_true", help="Issue and consume a new local pairing code")
    args = parser.parse_args()
    origin, writable, store = settings()
    base = origin if args.public else "http://127.0.0.1:8001"
    with httpx.Client(
        base_url=base,
        headers={"Host": urlsplit(origin).netloc},
        timeout=20,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        discover(client, origin)
        if args.exercise:
            exercise(client, store, origin, writable)


if __name__ == "__main__":
    main()
