import httpx
import pytest

from beeper_personal.archive_api import ArchiveAPI
from beeper_personal.beeper import BeeperError, Unavailable

CHAT = {
    "id": "!test:beeper.local",
    "accountID": "telegram",
    "network": "Telegram",
    "title": "Test",
    "type": "single",
    "lastActivity": "2026-12-01T00:00:05Z",
    "isArchived": True,
}
MSG = {
    "id": "12",
    "chatID": CHAT["id"],
    "accountID": CHAT["accountID"],
    "senderID": "sender",
    "timestamp": CHAT["lastActivity"],
    "sortKey": "12345",
    "attachments": [{"type": "img", "id": "stub"}],
}
CURSOR = "opaque+cursor:%=/?&"


@pytest.fixture
def client():
    history, responses = [], []

    def handler(req):
        assert req.method == "GET"
        assert req.headers["authorization"] == "Bearer fixture"
        history.append(req.url)
        payload = responses.pop(0)
        return payload if isinstance(payload, httpx.Response) else httpx.Response(200, json=payload)

    api = ArchiveAPI("http://127.0.0.1:23373", "fixture", transport=httpx.MockTransport(handler))
    try:
        yield api, history, responses
    finally:
        api.close()


def test_complete_chat_scope_and_opaque_cursor(client):
    api, requests, responses = client
    responses.extend(
        [
            {
                "items": [dict(CHAT, draft="private", preview=MSG)],
                "hasMore": True,
                "oldestCursor": CURSOR,
            },
            {"items": [], "hasMore": False, "oldestCursor": CURSOR},
        ]
    )
    assert api.chat_page("telegram") == ([CHAT], CURSOR)
    assert api.chat_page("telegram", CURSOR) == ([], None)
    assert requests[0].path == "/v1/chats"
    query = {"accountIDs": "telegram", "limit": "200"}
    assert dict(requests[0].params) == query
    assert dict(requests[1].params) == dict(query, cursor=CURSOR, direction="before")


def test_message_coverage(client):
    api, requests, responses = client
    records = [MSG, dict(MSG, id="11", isHidden=True), dict(MSG, id="10", isDeleted=True)]
    responses.extend(
        [
            {"items": [], "hasMore": True, "oldestCursor": CURSOR},
            {"items": records, "hasMore": False, "oldestCursor": "end"},
        ]
    )
    assert api.message_page(CHAT["id"]) == ([], CURSOR)
    assert api.message_page(CHAT["id"], CURSOR) == (records, None)
    assert requests[0].raw_path == b"/v1/chats/%21test%3Abeeper.local/messages"
    assert dict(requests[1].params) == {"direction": "before", "cursor": CURSOR}


@pytest.mark.parametrize(
    "broken_page",
    [
        [],
        {"items": []},
        {"items": [], "hasMore": "false"},
        {"items": [None], "hasMore": False},
        {"items": [], "hasMore": True},
        {"items": [], "hasMore": True, "oldestCursor": CURSOR},
        {"items": [], "hasMore": True, "oldestCursor": " "},
        {"items": [dict(MSG, id="")], "hasMore": False},
        {"items": [dict(MSG, timestamp=None)], "hasMore": False},
        {"items": [dict(MSG, chatID="unrelated")], "hasMore": False},
        {"items": [dict(MSG, accountID=None)], "hasMore": False},
    ],
)
def test_do_not_checkpoint_broken_page(client, broken_page):
    api, _, responses = client
    responses.append(broken_page)
    with pytest.raises(BeeperError) as exc:
        api.message_page(CHAT["id"], CURSOR)
    assert CHAT["id"] not in str(exc.value)
    assert CURSOR not in str(exc.value)


def test_other_account_or_outage_cannot_become_end_of_history(client):
    api, _, responses = client
    responses.extend([{"items": [CHAT], "hasMore": False}, httpx.Response(503)])
    with pytest.raises(BeeperError):
        api.chat_page("wechat")
    with pytest.raises(Unavailable):
        api.chat_page("telegram")


def test_lookup_for_old_edit(client):
    api, requests, responses = client
    responses.extend([MSG, httpx.Response(404), dict(MSG, id="unrelated")])
    assert api.lookup(CHAT["id"], "12") == MSG
    assert api.lookup(CHAT["id"], "12") is None
    with pytest.raises(BeeperError):
        api.lookup(CHAT["id"], "12")
    assert len(requests) == 3


def test_invalid_inputs_and_send_blocked_before_http(client):
    api, requests, _ = client
    with pytest.raises(BeeperError):
        api.chat_page(" ")
    with pytest.raises(BeeperError):
        api.message_page("../accounts")
    with pytest.raises(BeeperError):
        api.message_page(CHAT["id"], "")
    with pytest.raises(BeeperError):
        api.send(CHAT["id"], "must not be sent")
    assert not requests


def test_matrix_hint_needs_matching_canonical_get(client):
    api, requests, responses = client
    responses.extend([MSG, MSG])
    assert api.lookup_event(CHAT["id"], "$test:example.org") == MSG
    assert len(requests) == 2 and requests[-1].path.endswith("/12")
    for wrong in (
        dict(MSG, accountID="another"),
        dict(MSG, senderID="other"),
        dict(MSG, id="13"),
        dict(MSG, chatID="different"),
        httpx.Response(404),
    ):
        responses.extend([MSG, wrong])
        with pytest.raises(BeeperError):
            api.lookup_event(CHAT["id"], "$test:example.org")
    responses.append(dict(MSG, id="not-a-number"))
    with pytest.raises(BeeperError):
        api.lookup_event(CHAT["id"], "$test:example.org")
    responses.append(httpx.Response(404))
    assert api.lookup_event(CHAT["id"], "$not-ready:example.org") is None
