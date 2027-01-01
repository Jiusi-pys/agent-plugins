import json

import httpx
import pytest

from beeper_personal.beeper import Beeper, BeeperError, BeeperSendFailed

URL = "http://127.0.0.1:23373"
CHAT = "!test:beeper.local"
ACCOUNT = "wechat"
ROOM = {"id": CHAT, "accountID": ACCOUNT, "title": "Test", "isReadOnly": False}
MESSAGE = {"id": "123", "chatID": CHAT, "accountID": ACCOUNT, "isSender": True}


@pytest.fixture
def client():
    requests = []
    responses = []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer test-token"
        value = responses.pop(0)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    api = Beeper(URL + "/v1/", "test-token", transport=httpx.MockTransport(handler))
    try:
        yield api, responses, requests
    finally:
        api.close()


def test_read_scope_and_projections(client):
    api, responses, requests = client
    accounts = [{"accountID": ACCOUNT, "network": "WeChat", "status": "connected"}]
    responses.extend(
        [
            [dict(accounts[0], user={"phoneNumber": "private"})],
            {"items": [dict(ROOM, draft="secret"), dict(ROOM, accountID="other")]},
            {"items": [ROOM]},
            {
                "items": [
                    dict(MESSAGE, chatID="other"),
                    dict(MESSAGE, isDeleted=True),
                    dict(MESSAGE, isHidden=True),
                    dict(MESSAGE, sendStatus={"internalError": "secret"}),
                ]
            },
            {"items": [dict(MESSAGE, accountID="other"), MESSAGE]},
        ]
    )
    assert api.accounts() == accounts
    assert api.chats(ACCOUNT) == [ROOM]
    assert api.chats(ACCOUNT, "Test") == [ROOM]
    assert api.messages(CHAT) == [MESSAGE]
    assert api.search(ACCOUNT, "hello") == [MESSAGE]
    assert [r.url.path for r in requests] == [
        "/v1/accounts",
        "/v1/chats",
        "/v1/chats/search",
        f"/v1/chats/{CHAT}/messages",
        "/v1/messages/search",
    ]
    for i in (1, 2, 4):
        assert requests[i].url.params["accountIDs"] == ACCOUNT
    assert requests[2].url.params["query"] == "Test"
    assert requests[4].url.params["query"] == "hello"


def test_search_pagination(client):
    api, responses, requests = client
    responses.extend(
        [
            {"items": [MESSAGE], "hasMore": True, "oldestCursor": "opaque"},
            {"items": [dict(MESSAGE, id="2")], "hasMore": False},
        ]
    )
    assert [m["id"] for m in api.search(ACCOUNT, "hello", 50)] == ["123", "2"]
    assert requests[0].url.params["limit"] == "20"
    assert requests[1].url.params["cursor"] == "opaque"
    assert requests[1].url.params["direction"] == "before"


@pytest.mark.parametrize(
    "changes", [{"id": "other"}, {"accountID": "other"}, {"isReadOnly": True}, {"isReadOnly": None}]
)
def test_resolve_requires_exact_writable_chat(client, changes):
    api, responses, requests = client
    responses.append(dict(ROOM, **changes))
    with pytest.raises(BeeperError):
        api.resolve(ACCOUNT, CHAT)
    assert len(requests) == 1
    assert requests[0].method == "GET"


def test_resolve_rechecks_connection(client):
    api, responses, requests = client
    responses.extend(
        [
            ROOM,
            [{"accountID": ACCOUNT, "status": "connected"}],
            ROOM,
            [{"accountID": ACCOUNT, "status": "reconnect_required"}],
        ]
    )
    assert api.resolve(ACCOUNT, CHAT) == ROOM
    with pytest.raises(BeeperError):
        api.resolve(ACCOUNT, CHAT)
    assert requests[0].url.raw_path.startswith(b"/v1/chats/%21test%3Abeeper.local")


def test_send_receipt_requires_explicit_confirmation(client):
    api, responses, requests = client
    responses.extend(
        [
            {"chatID": CHAT, "pendingMessageID": "m1"},
            httpx.Response(404),
            MESSAGE,
            dict(MESSAGE, sendStatus={"status": "PENDING"}),
            dict(MESSAGE, sendStatus={"status": "SUCCESS"}),
        ]
    )
    pending = api.send(CHAT, "hello")
    assert pending == "m1"
    assert json.loads(requests[0].content) == {"text": "hello", "disableLinkPreview": True}
    assert [api.confirm(CHAT, pending) for _ in range(4)] == [None, None, None, "123"]
    assert [r.method for r in requests] == ["POST", "GET", "GET", "GET", "GET"]
    assert requests[-1].url.path == f"/v1/chats/{CHAT}/messages/m1"


@pytest.mark.parametrize("failure", ["FAIL_PERMANENT", "FAIL_RETRIABLE"])
def test_send_failure_does_not_expose_details(client, failure):
    api, responses, _ = client
    responses.append(dict(MESSAGE, sendStatus={"status": failure, "internalError": "secret"}))
    with pytest.raises(BeeperSendFailed) as exc:
        api.confirm(CHAT, "m1")
    assert "secret" not in str(exc.value)


@pytest.mark.parametrize("bad", [{"chatID": "wrong"}, {"isSender": False}])
def test_reject_unrelated_confirmation(client, bad):
    api, responses, _ = client
    responses.append(dict(MESSAGE, sendStatus={"status": "SUCCESS"}, **bad))
    with pytest.raises(BeeperError):
        api.confirm(CHAT, "m1")


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("secret"),
        httpx.Response(400, text="secret"),
        httpx.Response(307, headers={"Location": "https://example.org"}),
        httpx.Response(200, text="secret"),
        {"chatID": "wrong", "pendingMessageID": "m1"},
        {"chatID": CHAT},
    ],
)
def test_single_attempt_and_error_hygiene(client, error):
    api, responses, requests = client
    responses.append(error)
    with pytest.raises(BeeperError) as caught:
        api.send(CHAT, "secret")
    assert len(requests) == 1
    assert "secret" not in str(caught.value)
    assert "test-token" not in str(caught.value)


def test_invalid_configuration_and_identifiers(client):
    api, _, requests = client
    with pytest.raises(BeeperError):
        Beeper("https://example.org", "test-token")
    with pytest.raises(BeeperError):
        api.send("../accounts", "hello")
    with pytest.raises(BeeperError):
        api.messages("..")
    assert not requests
