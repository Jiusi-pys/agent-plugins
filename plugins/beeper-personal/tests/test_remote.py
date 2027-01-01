"""ChatGPT-style OAuth and Streamable HTTP over ASGI with a loopback-only Beeper fixture."""

import base64
import hashlib
import re
import secrets
from contextlib import contextmanager
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import pytest
from fake_beeper import ACCOUNT_ID, CHAT_ID, fake_beeper
from starlette.testclient import TestClient

from beeper_personal.beeper import Beeper
from beeper_personal.oauth_store import Store
from beeper_personal.queue import Queue
from beeper_personal.remote import remote_app

ORIGIN = "https://personal.example.test"
RESOURCE = ORIGIN + "/mcp"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
OTHER = "https://elsewhere.example.test"
READ = "read offline_access"
WRITE = "read write offline_access"


@contextmanager
def server(path, writable=False):
    q = Queue(path / "outbox.sqlite3")
    store = Store(path / "oauth.sqlite3", RESOURCE)
    with fake_beeper() as (url, token, sent):
        api = Beeper(url, token)
        try:
            q.tick(api, {"WeChat"})
            app = remote_app(api, q, {"WeChat"}, store, ORIGIN, writable=writable)
            with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
                yield client, store
            assert not q.jobs() and not sent
        finally:
            api.close()


def rpc(client, token=None, method="tools/list", params=None, **headers):
    headers["accept"] = "application/json, text/event-stream"
    if token:
        headers["authorization"] = "Bearer " + token
    return client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def register(client, redirect=CALLBACK, **options):
    return client.post(
        "/register",
        json={
            "client_name": "ChatGPT",
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            **options,
        },
    )


def authorize_params(client, scope=READ, client_id=None):
    if not client_id:
        registration = register(client)
        assert registration.status_code in (200, 201)
        client_id = registration.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return {
        "client_id": client_id,
        "response_type": "code",
        "scope": scope,
        "state": secrets.token_urlsafe(24),
        "redirect_uri": CALLBACK,
        "resource": RESOURCE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }, verifier


class Form(HTMLParser):
    request_id = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "input" and fields.get("name") == "request_id" and fields.get("type") == "hidden":
            self.request_id = fields["value"]


def approve(client, params, pairing_code, origin=ORIGIN, role="read"):
    page = client.get("/authorize", params=params, follow_redirects=True)
    assert page.status_code == 200 and page.url.path == "/consent"
    form = Form()
    form.feed(page.text)
    assert form.request_id and "pairing_code" in page.text
    return client.post(
        "/approve",
        headers={"origin": origin},
        data={"request_id": form.request_id, "pairing_code": pairing_code, "role": role},
    )


def grant(client, store, scope=READ, client_id=None, role=None):
    params, verifier = authorize_params(client, scope, client_id)
    result = approve(
        client, params, store.pair(), role=role or ("write" if "write" in scope else "read")
    )
    assert result.status_code in (302, 303)
    location = result.headers["location"]
    assert location.partition("?")[0] == CALLBACK
    query = parse_qs(urlsplit(location).query)
    assert query["state"] == [params["state"]] and query["iss"] == [ORIGIN]
    return {
        "grant_type": "authorization_code",
        "client_id": params["client_id"],
        "code": query["code"][0],
        "redirect_uri": CALLBACK,
        "resource": RESOURCE,
        "code_verifier": verifier,
    }


def redeem(client, params, **kwargs):
    result = client.post("/token", data=params, **kwargs)
    assert result.status_code == 200
    assert "no-store" in result.headers["cache-control"]
    body = result.json()
    assert body["token_type"].lower() == "bearer" and body["expires_in"] > 0
    return body


def tools(client, token):
    response = rpc(client, token)
    assert response.status_code == 200
    return {t["name"] for t in response.json()["result"]["tools"]}


def test_remote_discovery(tmp_path):
    with server(tmp_path) as (client, _):
        response = rpc(client)
        assert response.status_code == 401
        challenge = response.headers["www-authenticate"]
        metadata_url = re.search(r'resource_metadata="([^"]+)"', challenge)[1]
        assert metadata_url.startswith(ORIGIN + "/.well-known/oauth-protected-resource")
        resource = client.get(metadata_url).json()
        assert resource["resource"] == RESOURCE and resource["authorization_servers"] == [ORIGIN]
        meta = client.get("/.well-known/oauth-authorization-server").json()
        assert meta["issuer"] == ORIGIN and meta["authorization_response_iss_parameter_supported"]
        assert meta["authorization_endpoint"] == ORIGIN + "/authorize"
        assert meta["token_endpoint"] == ORIGIN + "/token"
        assert meta["registration_endpoint"] == ORIGIN + "/register"
        assert "S256" in meta["code_challenge_methods_supported"]
        assert "none" in meta["token_endpoint_auth_methods_supported"]
        assert set(meta["scopes_supported"]) == {"read", "offline_access"}
        assert rpc(client, "invalid").status_code == 401


def test_minimal_registration_and_callback_allowlist(tmp_path):
    with server(tmp_path) as (client, _):
        alias = "https://chatgpt.com/connector/oauth/abc-123_xyz"
        result = client.post("/register", json={"redirect_uris": [CALLBACK, alias]})
        assert result.status_code == 201
        info = result.json()
        assert info["token_endpoint_auth_method"] == "client_secret_post" and info["client_secret"]
        assert set(info["grant_types"]) == {"authorization_code", "refresh_token"}
        assert info["response_types"] == ["code"] and set(info["scope"].split()) == set(READ.split())
        assert register(client, scope=WRITE).status_code == 400
        for bad in (
            CALLBACK.replace("chatgpt.com", "chatgpt.com.example.test"),
            CALLBACK.replace("chatgpt.com", "chatgpt.com@other.example.test"),
            CALLBACK.replace("https:", "http:"),
            CALLBACK + "?next=" + OTHER,
            alias + "/more",
            OTHER,
        ):
            assert register(client, redirect_uris=[CALLBACK, bad]).status_code == 400


@pytest.mark.parametrize(
    "change,error",
    [
        ({"scope": WRITE}, "invalid_scope"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"resource": OTHER}, "invalid_request"),
    ],
)
def test_reject_invalid_authorization_request(tmp_path, change, error):
    with server(tmp_path) as (client, _):
        params, _ = authorize_params(client)
        response = client.get("/authorize", params={**params, **change})
        if response.status_code in (302, 303):
            location = response.headers["location"]
            assert location.partition("?")[0] == CALLBACK
            query = parse_qs(urlsplit(location).query)
            assert query["error"] == [error] and query["iss"] == [ORIGIN] and "code" not in query
        else:
            assert response.status_code == 400


def test_client_secret_basic_without_form_client_id(tmp_path):
    with server(tmp_path) as (client, store):
        registration = register(client, token_endpoint_auth_method="client_secret_basic").json()
        params = grant(client, store, client_id=registration["client_id"])
        auth = (params.pop("client_id"), registration["client_secret"])
        assert client.post("/token", data=params, auth=(auth[0], "invalid")).status_code == 401
        token = redeem(client, params, auth=auth)["access_token"]
        assert "list_accounts" in tools(client, token)


def test_client_secret_post_without_offline_access(tmp_path):
    with server(tmp_path) as (client, store):
        registration = register(client, token_endpoint_auth_method="client_secret_post").json()
        params = grant(client, store, scope="read", client_id=registration["client_id"])
        assert client.post("/token", data=params).status_code == 401
        assert client.post("/token", data={**params, "client_secret": "invalid"}).status_code == 401
        body = redeem(client, {**params, "client_secret": registration["client_secret"]})
        assert not body.get("refresh_token") and body["scope"] == "read"


def test_public_client_revoke(tmp_path):
    with server(tmp_path) as (client, store):
        params = grant(client, store)
        token = redeem(client, params)["access_token"]
        assert rpc(client, token).status_code == 200
        assert client.post("/mcp", params={"access_token": token}).status_code == 404
        data = {"token": token, "client_id": params["client_id"], "token_type_hint": "access_token"}
        assert client.post("/revoke", data=data).status_code == 200
        assert rpc(client, token).status_code == 401


def test_remote_read_and_refresh(tmp_path):
    with server(tmp_path) as (client, store):
        params = grant(client, store)
        body = redeem(client, params)
        access = body["access_token"]
        init = rpc(
            client,
            access,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "ChatGPT", "version": "1"},
            },
        )
        assert "tools" in init.json()["result"]["capabilities"]
        names = tools(client, access)
        assert {"list_accounts", "archive_status", "get_messages"} <= names
        assert "confirm_message" not in names
        result = rpc(client, access, "tools/call", {"name": "list_accounts", "arguments": {}}).json()[
            "result"
        ]
        assert result["structuredContent"]["accounts"][0]["accountID"] == ACCOUNT_ID
        assert rpc(client, access, origin=OTHER).status_code == 403
        assert rpc(client, access, host="other.invalid").status_code == 403
        refresh = {
            "grant_type": "refresh_token",
            "client_id": params["client_id"],
            "refresh_token": body["refresh_token"],
            "resource": RESOURCE,
        }
        new = redeem(client, refresh)
        assert new["refresh_token"] != body["refresh_token"]
        assert rpc(client, access).status_code == 401
        assert tools(client, new["access_token"]) == names
        assert client.post("/token", data=refresh).status_code == 400
        assert rpc(client, new["access_token"]).status_code == 401


def test_owner_can_downgrade_but_never_escalate_scope(tmp_path):
    with server(tmp_path, writable=True) as (client, store):
        for requested, selected in [(WRITE, "read"), (READ, "write")]:
            token = redeem(client, grant(client, store, requested, role=selected))
            assert "write" not in token["scope"]
            assert "confirm_message" not in tools(client, token["access_token"])


def test_remote_scopes_do_not_cross(tmp_path):
    with server(tmp_path, writable=True) as (client, store):
        read = redeem(client, grant(client, store))["access_token"]
        write = redeem(client, grant(client, store, WRITE))["access_token"]
        assert "confirm_message" in tools(client, write)
        assert "send_message" not in tools(client, read)
        payload = {
            "name": "send_message",
            "arguments": {"account_id": ACCOUNT_ID, "chat_id": CHAT_ID, "text": "preview"},
        }
        rejected = rpc(client, read, "tools/call", payload)
        assert rejected.status_code == 403 or rejected.json()["result"]["isError"]
        preview = rpc(client, write, "tools/call", payload).json()["result"]["structuredContent"]
        assert preview["requires_confirmation"] and preview["chat_id"] == CHAT_ID


def test_disabling_write_rejects_existing_write_grant(tmp_path):
    with server(tmp_path, writable=True) as (client, store):
        read = redeem(client, grant(client, store))["access_token"]
        params = grant(client, store, WRITE)
        write = redeem(client, params)
        assert "confirm_message" in tools(client, write["access_token"])
    with server(tmp_path, writable=False) as (client, _):
        assert "confirm_message" not in tools(client, read)
        assert rpc(client, write["access_token"]).status_code == 401
        refresh = {
            "grant_type": "refresh_token",
            "client_id": params["client_id"],
            "refresh_token": write["refresh_token"],
        }
        assert client.post("/token", data=refresh).status_code == 400


def test_redirect_and_approval_require_valid_pairing(tmp_path):
    with server(tmp_path) as (client, store):
        params, _ = authorize_params(client)
        assert client.get("/authorize", params={**params, "redirect_uri": OTHER}).status_code == 400
        assert approve(client, params, store.pair(), OTHER).status_code == 403
        assert approve(client, params, "incorrect").status_code in (400, 401, 403)
        code = store.pair()
        assert approve(client, params, code).status_code in (302, 303)
        assert approve(client, params, code).status_code in (400, 401, 403)


@pytest.mark.parametrize("change", ["code_verifier", "redirect_uri", "resource"])
def test_code_binding(tmp_path, change):
    with server(tmp_path) as (client, store):
        params = grant(client, store)
        params[change] = secrets.token_urlsafe(48) if change == "code_verifier" else OTHER
        assert client.post("/token", data=params).status_code == 400


def test_code_single_use(tmp_path):
    with server(tmp_path) as (client, store):
        params = grant(client, store)
        redeem(client, params)
        assert client.post("/token", data=params).status_code == 400
