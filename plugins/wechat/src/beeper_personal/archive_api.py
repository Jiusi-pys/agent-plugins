"""Single-page, read-only Beeper API calls for durable history synchronization."""

from .beeper import Beeper, BeeperError, _pick, _rows, _segment


def _present(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


class PageNotReady(BeeperError):
    """Beeper is still loading older messages, retain the existing checkpoint."""


class ArchiveAPI(Beeper):
    """Consume newest-first pages without guessing page sizes or decoding cursors."""

    def send(self, chat_id: str, text: str) -> str:
        raise BeeperError("Archive client is read-only")

    def _page(self, path: str, cursor: str | None, **params) -> tuple[list[dict], str | None]:
        if cursor is not None:
            if not _present(cursor):
                raise BeeperError("Invalid archive cursor")
            params.update(cursor=cursor, direction="before")

        page = self._request(path, params=params)
        if not isinstance(page, dict) or not isinstance(page.get("hasMore"), bool):
            raise BeeperError("Missing Beeper pagination metadata")
        rows = _rows(page)
        if any(not _present(r.get("id")) or not _present(r.get("accountID")) for r in rows):
            raise BeeperError("Missing archive row identifiers")

        # A short or empty page can still have a continuation (including for muted chats).
        if not page["hasMore"]:
            return rows, None
        older = page.get("oldestCursor")
        if not rows and (not _present(older) or older == cursor):
            raise PageNotReady("History page not ready")
        if not _present(older) or older == cursor:
            raise BeeperError("Beeper pagination did not advance")
        return rows, older

    def chat_page(self, account_id: str, cursor: str | None = None) -> tuple[list[dict], str | None]:
        """Include archived and low-priority conversations, without drafts or previews."""
        if not _present(account_id):
            raise BeeperError("Missing archive account")
        rows, older = self._page("chats", cursor, accountIDs=account_id, limit=200)
        if any(r["accountID"] != account_id or not _present(r.get("network")) for r in rows):
            raise BeeperError("Unexpected account or network in archive chat page")
        fields = (
            "id",
            "accountID",
            "network",
            "title",
            "type",
            "lastActivity",
            "isArchived",
            "isLowPriority",
        )
        return [_pick(r, *fields) for r in rows], older

    def lookup(self, chat_id: str, message_id: str):
        row = self._request(f"chats/{_segment(chat_id)}/messages/{_segment(message_id)}", pending=True)
        if row is None:
            return None
        if not isinstance(row, dict) or row.get("chatID") != chat_id or row.get("id") != message_id:
            raise BeeperError("Message lookup mismatch")
        return row

    def lookup_event(self, chat_id: str, event_id: str):
        """A Matrix event hint may dereference to Beeper's numeric message ID.

        Only a second, exact read of the canonical ID can confirm the mapping.
        Normal message lookups retain strict ID equality.
        """
        if not event_id.startswith("$"):
            return self.lookup(chat_id, event_id)
        row = self._request(f"chats/{_segment(chat_id)}/messages/{_segment(event_id)}", pending=True)
        if row is None:
            return None
        if (
            not isinstance(row, dict)
            or row.get("chatID") != chat_id
            or not _present(row.get("accountID"))
        ):
            raise BeeperError("Event scope mismatch")
        mid = row.get("id")
        if mid == event_id:
            return row
        if not isinstance(mid, str) or not mid.isascii() or not mid.isdecimal():
            raise BeeperError("Invalid event reference")
        exact = self.lookup(chat_id, mid)
        if not exact or any(
            row.get(k) != exact.get(k) for k in ("accountID", "senderID", "timestamp", "isSender")
        ):
            raise BeeperError("Event confirmation mismatch")
        return exact

    def message_page(self, chat_id: str, cursor: str | None = None) -> tuple[list[dict], str | None]:
        """Return raw internal rows including tombstones. The caller must check accountID."""
        rows, older = self._page(f"chats/{_segment(chat_id)}/messages", cursor)
        if any(r.get("chatID") != chat_id or not _present(r.get("timestamp")) for r in rows):
            raise BeeperError("Unexpected chat or missing timestamp in archive message page")
        return rows, older
