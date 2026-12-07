"""Lists and fetches messages in the configured folder.

The mailbox is bound to that one folder, and IDs, page tokens and cursors carry
no folder name, so nothing here can reach any other folder. Nonexistent, stale
and malformed IDs are indistinguishable to callers.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from email.message import Message

from safe_imap_mcp_server.headers import parse_headers
from safe_imap_mcp_server.ids import Ref
from safe_imap_mcp_server.mailbox import Criterion, ReadOnlyMailbox

MAX_LIMIT = 100


class InvalidPageToken(Exception):
    """A page token was malformed, tampered with, or has expired."""


class InvalidCursor(Exception):
    """A new-message cursor was malformed."""


@dataclass(frozen=True)
class FoundMessage:
    uidvalidity: int
    uid: int
    headers: Message
    internaldate: datetime

    @property
    def id(self) -> str:
        return Ref("m", self.uidvalidity, self.uid).encode()


@dataclass(frozen=True)
class MessageWithBody:
    message: FoundMessage
    raw: bytes | None
    """The whole message, or None if it is larger than the requested maximum."""
    size: int


@dataclass(frozen=True)
class Page:
    messages: list[FoundMessage]
    next_page_token: str | None


@dataclass(frozen=True)
class NewMessages:
    messages: list[FoundMessage]
    cursor: str
    reset: bool
    has_more: bool


def _check_limit(limit: int) -> None:
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")


class MessageIndex:
    def __init__(self, mailbox: ReadOnlyMailbox) -> None:
        self._mailbox = mailbox

    def get(self, message_id: str) -> FoundMessage | None:
        ref = Ref.decode("m", message_id)
        if ref is None:
            return None
        status = self._mailbox.examine()
        if status.uidvalidity != ref.uidvalidity:
            return None
        found = self._fetch(status.uidvalidity, [ref.uid])
        return found[0] if found else None

    def get_with_body(self, message_id: str, max_bytes: int) -> MessageWithBody | None:
        """A message with its raw content, unless it is larger than ``max_bytes``."""
        message = self.get(message_id)
        if message is None:
            return None
        uid = message.uid  # get has just examined the folder
        size = self._mailbox.fetch_sizes([uid]).get(uid)
        if size is None:
            return None
        if size > max_bytes:
            return MessageWithBody(message, None, size)
        raw = self._mailbox.fetch_message(uid)
        if raw is None:
            return None
        if len(raw) > max_bytes:
            # Some servers under-report RFC822.SIZE (GreenMail counts the body only), so
            # the limit is re-checked: oversized content is never parsed.
            return MessageWithBody(message, None, len(raw))
        return MessageWithBody(message, raw, len(raw))

    def page(
        self,
        *,
        criteria: Sequence[Criterion] = (),
        limit: int = 20,
        page_token: str | None = None,
    ) -> Page:
        """Messages matching ``criteria``, newest (highest UID) first."""
        _check_limit(limit)
        status = self._mailbox.examine()
        before = status.uidnext
        if page_token is not None:
            ref = Ref.decode("p", page_token)
            if ref is None:
                raise InvalidPageToken("invalid page token")
            if ref.uidvalidity != status.uidvalidity:
                raise InvalidPageToken("page token expired: the folder changed")
            before = ref.uid
        if before <= 1:
            return Page([], None)

        program = ["UID", f"1:{before - 1}", *criteria]
        uids = sorted((u for u in self._mailbox.search(program) if u < before), reverse=True)
        page = uids[:limit]
        next_token = None
        if len(uids) > limit:
            next_token = Ref("p", status.uidvalidity, page[-1]).encode()
        return Page(self._fetch(status.uidvalidity, page), next_token)

    def check_new(self, cursor: str | None = None, limit: int = 50) -> NewMessages:
        """Messages that arrived after ``cursor``, oldest first.

        Without a cursor, returns no messages and a baseline cursor.

        If the server renumbered the folder (UIDVALIDITY changed), the cursor's
        UID means nothing any more, so mail that arrived since it can't be told
        apart from older mail. Rather than skip it, delivery starts again from
        the oldest message in the folder, in batches as usual, and ``reset`` is
        set on the first batch: it may include mail the caller has already seen.
        """
        _check_limit(limit)
        previous = None
        if cursor is not None:
            previous = Ref.decode("c", cursor)
            if previous is None:
                raise InvalidCursor("invalid cursor")
        status = self._mailbox.examine()
        latest = status.uidnext - 1
        if previous is None:
            return NewMessages([], Ref("c", status.uidvalidity, latest).encode(), False, False)

        reset = previous.uidvalidity != status.uidvalidity
        seen = 0 if reset else previous.uid
        """The highest UID, in the current numbering, already delivered."""
        messages: list[FoundMessage] = []
        has_more = False
        if latest <= seen:
            last_uid = seen
        else:
            # "UID n:*" always includes the highest UID, even if it's below n.
            program = ["UID", f"{seen + 1}:*"]
            uids = sorted(u for u in self._mailbox.search(program) if u > seen)
            batch = uids[:limit]
            messages = self._fetch(status.uidvalidity, batch)
            has_more = len(uids) > limit
            last_uid = batch[-1] if has_more else max(latest, *uids, seen)

        return NewMessages(
            messages=messages,
            cursor=Ref("c", status.uidvalidity, last_uid).encode(),
            reset=reset,
            has_more=has_more,
        )

    def _fetch(self, uidvalidity: int, uids: Sequence[int]) -> list[FoundMessage]:
        """Headers for UIDs in the examined folder, in the given order. Missing UIDs are skipped."""
        fetched = self._mailbox.fetch_headers(uids)
        return [
            FoundMessage(
                uidvalidity, uid, parse_headers(fetched[uid].raw), fetched[uid].internaldate
            )
            for uid in uids
            if uid in fetched
        ]
