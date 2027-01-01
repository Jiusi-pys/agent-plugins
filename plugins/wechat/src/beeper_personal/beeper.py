"""Synchronous, loopback-only client for Beeper Server's Desktop API."""

from urllib.parse import quote, urlsplit

import httpx


class BeeperError(Exception):
    """Only safe, fixed descriptions may cross the API boundary."""


class Unavailable(BeeperError):
    """Transient upstream outage. Only preflight GETs may be retried."""


class BeeperSendFailed(BeeperError):
    """The bridge explicitly reported a failure for this send attempt."""


def _segment(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value in {".", ".."}
        or any(c in value for c in "/\\\x00\r\n")
    ):
        raise BeeperError("Invalid Beeper identifier")
    return quote(value, safe="")


def _rows(data: object) -> list[dict]:
    if isinstance(data, dict):
        data = data.get("items")
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise BeeperError("Invalid Beeper list response")
    return data


def _pick(row: dict, *keys: str) -> dict:
    return {key: row[key] for key in keys if key in row}


def _chat(row: dict) -> dict:
    return _pick(
        row, "id", "accountID", "network", "title", "type", "isReadOnly", "unreadCount", "lastActivity"
    )


def _message(row: dict) -> dict:
    return _pick(row, "id", "accountID", "chatID", "senderName", "isSender", "timestamp", "type", "text")


class Beeper:
    def __init__(self, base_url: str, token: str, *, transport: httpx.BaseTransport | None = None):
        url = urlsplit(base_url)
        if (
            url.scheme != "http"
            or url.hostname not in {"127.0.0.1", "::1", "localhost"}
            or url.username is not None
            or url.path.rstrip("/") not in {"", "/v1"}
            or url.query
            or url.fragment
        ):
            raise BeeperError("Expected the local Beeper Server URL")
        if not token or not token.isascii() or not token.isprintable() or " " in token:
            raise BeeperError("Invalid Beeper token")
        self._client = httpx.Client(
            base_url=f"http://{url.netloc}/v1/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(10, connect=2),
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def _request(self, path: str, *, params=None, body=None, pending=False):
        # Do not include URLs, request text, upstream diagnostics or exception chains in errors.
        try:
            response = self._client.request(
                "GET" if body is None else "POST", path, params=params, json=body
            )
            if pending and response.status_code == 404:
                return None
            if response.status_code in (408, 429, 500, 502, 503, 504):
                raise Unavailable("Beeper temporarily unavailable")
            if not response.is_success:
                raise BeeperError(f"Beeper HTTP {response.status_code}")
            result = response.json()
        except httpx.TransportError:
            raise Unavailable("Beeper transport unavailable") from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, UnicodeError):
            raise BeeperError("Beeper request or response error") from None
        if not isinstance(result, (dict, list)):
            raise BeeperError("Invalid Beeper response")
        return result

    def accounts(self) -> list[dict]:
        result = []
        for row in _rows(self._request("accounts")):
            account = _pick(row, "accountID", "network", "status")
            if isinstance(row.get("bridge"), dict):
                account["bridge"] = _pick(row["bridge"], "id", "provider")
            result.append(account)
        return result

    def chats(self, account_id: str, query: str = "", limit: int = 20) -> list[dict]:
        params = {"accountIDs": account_id, "limit": min(200, limit)}
        path = "chats"
        if query:
            params["query"] = query
            path += "/search"
        rows = _rows(self._request(path, params=params))
        return [_chat(row) for row in rows if row.get("accountID") == account_id][:limit]

    def get_chat(self, chat_id: str) -> dict:
        row = self._request(f"chats/{_segment(chat_id)}", params={"maxParticipantCount": 0})
        if not isinstance(row, dict) or row.get("id") != chat_id or not row.get("accountID"):
            raise BeeperError("Chat identifier mismatch")
        return _chat(row)

    def resolve(self, account_id: str, chat_id: str) -> dict:
        chat = self.get_chat(chat_id)
        if chat["accountID"] != account_id or chat.get("isReadOnly") is not False:
            raise BeeperError("Chat is not writable for the requested account")
        if not any(
            a.get("accountID") == account_id and a.get("status") == "connected" for a in self.accounts()
        ):
            raise Unavailable("Beeper account is disconnected or missing")
        if not isinstance(chat.get("title"), str) or not chat["title"].strip():
            raise BeeperError("Missing chat title")
        return chat

    def _messages(
        self, path: str, params: dict, limit: int, scope_key: str, scope_id: str
    ) -> list[dict]:
        # Message search allows at most 20 items per page. Chat history has a fixed page size.
        messages = []
        cursors = set()
        while len(messages) < limit:
            page = self._request(path, params=params)
            for row in _rows(page):
                if row.get(scope_key) != scope_id or row.get("isDeleted") or row.get("isHidden"):
                    continue
                messages.append(_message(row))
                if len(messages) == limit:
                    break
            if not isinstance(page, dict) or not page.get("hasMore"):
                break
            cursor = page.get("oldestCursor")
            if not isinstance(cursor, str) or not cursor or cursor in cursors or len(cursors) >= 9:
                break
            cursors.add(cursor)
            params.update(cursor=cursor, direction="before")
        return messages

    def messages(self, chat_id: str, limit: int = 20) -> list[dict]:
        return self._messages(f"chats/{_segment(chat_id)}/messages", {}, limit, "chatID", chat_id)

    def search(self, account_id: str, query: str, limit: int = 20) -> list[dict]:
        params = {"accountIDs": account_id, "query": query, "limit": min(20, limit)}
        return self._messages("messages/search", params, limit, "accountID", account_id)

    def send(self, chat_id: str, text: str) -> str:
        """Make exactly one POST. A timeout or invalid receipt is an ambiguous outcome."""
        if not isinstance(text, str) or not text.strip():
            raise BeeperError("Empty message")
        receipt = self._request(
            f"chats/{_segment(chat_id)}/messages", body={"text": text, "disableLinkPreview": True}
        )
        if not isinstance(receipt, dict) or receipt.get("chatID") != chat_id:
            raise BeeperError("Invalid Beeper send receipt")
        pending_id = receipt.get("pendingMessageID")
        _segment(pending_id)
        return pending_id

    def confirm(self, chat_id: str, pending_id: str) -> str | None:
        """Poll once. Missing status is not proof of success, even with a final message ID."""
        row = self._request(f"chats/{_segment(chat_id)}/messages/{_segment(pending_id)}", pending=True)
        if row is None:
            return None
        if not isinstance(row, dict) or row.get("chatID") != chat_id or row.get("isSender") is not True:
            raise BeeperError("Beeper send confirmation mismatch")
        status = row.get("sendStatus")
        state = status.get("status") if isinstance(status, dict) else None
        if state in ("FAIL_PERMANENT", "FAIL_RETRIABLE"):
            raise BeeperSendFailed("Beeper reported a failed send")
        if state != "SUCCESS":
            return None
        message_id = row.get("id")
        if not isinstance(message_id, str) or not message_id or message_id == pending_id:
            return None
        return message_id
