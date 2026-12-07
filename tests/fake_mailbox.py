"""An in-memory, single-folder ReadOnlyMailbox for tests, with a subset of IMAP SEARCH."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from safe_imap_mcp_server.headers import all_values, decode_subject, parse_headers
from safe_imap_mcp_server.mailbox import (
    CommandFailed,
    ConnectionLost,
    Criterion,
    FetchedHeaders,
    FolderNotFound,
    FolderStatus,
)

DEFAULT_DATE = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def make_message(*header_lines: str, body: str = "body") -> bytes:
    return ("\r\n".join(header_lines) + "\r\n\r\n" + body).encode()


@dataclass
class _Message:
    raw: bytes
    internaldate: datetime

    @property
    def header_block(self) -> bytes:
        end = self.raw.find(b"\r\n\r\n")
        return self.raw if end == -1 else self.raw[: end + 4]


class FakeMailbox:
    def __init__(self, *, uidvalidity: int = 1, exists: bool = True) -> None:
        self.uidvalidity = uidvalidity
        self.exists = exists
        self.messages: dict[int, _Message] = {}
        self.uidnext = 1
        self.selected = False
        self.commands: list[tuple[object, ...]] = []
        self.search_programs: list[tuple[Criterion, ...]] = []
        self.fetched_uids: list[int] = []
        self.closed = False

    # --- test setup -------------------------------------------------------------------

    def add_message(self, raw: bytes, internaldate: datetime = DEFAULT_DATE) -> int:
        uid = self.uidnext
        self.messages[uid] = _Message(raw, internaldate)
        self.uidnext += 1
        return uid

    def expunge(self, uid: int) -> None:
        del self.messages[uid]

    def reset_uidvalidity(self, uidvalidity: int) -> None:
        self.messages = {i + 1: m for i, m in enumerate(self.messages.values())}
        self.uidvalidity = uidvalidity
        self.uidnext = len(self.messages) + 1

    # --- ReadOnlyMailbox --------------------------------------------------------------

    def examine(self) -> FolderStatus:
        self.commands.append(("EXAMINE",))
        if not self.exists:
            raise FolderNotFound("the folder")
        self.selected = True
        return FolderStatus(uidvalidity=self.uidvalidity, uidnext=self.uidnext)

    def search(self, criteria: Sequence[Criterion]) -> list[int]:
        self.commands.append(("SEARCH", tuple(criteria)))
        self.search_programs.append(tuple(criteria))
        self._require_selected()
        uids = sorted(self.messages)
        return [
            uid for uid in uids if _matches_all(list(criteria), uid, self.messages[uid], max(uids))
        ]

    def fetch_headers(self, uids: Sequence[int]) -> dict[int, FetchedHeaders]:
        self.commands.append(("FETCH", tuple(uids), "BODY.PEEK[HEADER] INTERNALDATE"))
        self.fetched_uids.extend(uids)
        self._require_selected()
        return {
            uid: FetchedHeaders(self.messages[uid].header_block, self.messages[uid].internaldate)
            for uid in uids
            if uid in self.messages
        }

    def fetch_sizes(self, uids: Sequence[int]) -> dict[int, int]:
        self.commands.append(("FETCH", tuple(uids), "RFC822.SIZE"))
        self._require_selected()
        return {uid: len(self.messages[uid].raw) for uid in uids if uid in self.messages}

    def fetch_message(self, uid: int) -> bytes | None:
        self.commands.append(("FETCH", (uid,), "BODY.PEEK[]"))
        self._require_selected()
        message = self.messages.get(uid)
        return message.raw if message is not None else None

    def noop(self) -> None:
        self.commands.append(("NOOP",))

    def close(self) -> None:
        self.commands.append(("LOGOUT",))
        self.closed = True

    def _require_selected(self) -> None:
        if not self.selected:
            raise CommandFailed("BAD: no folder examined")


# --- SEARCH evaluation ----------------------------------------------------------------


def _matches_all(tokens: list[Criterion], uid: int, message: _Message, max_uid: int) -> bool:
    while tokens:
        if not _match_one(tokens, uid, message, max_uid):
            return False
    return True


def _match_one(tokens: list[Criterion], uid: int, message: _Message, max_uid: int) -> bool:
    """Consume one search key from ``tokens`` and evaluate it."""
    key = str(tokens.pop(0)).upper()
    headers = parse_headers(message.header_block)

    def arg() -> Criterion:
        if not tokens:
            raise CommandFailed(f"BAD: {key} is missing an argument")
        return tokens.pop(0)

    def text_arg() -> str:
        return str(arg()).lower()

    def date_arg() -> date:
        value = arg()
        assert isinstance(value, date)
        return value

    match key:
        case "ALL":
            return True
        case "HEADER":
            name, needle = str(arg()), text_arg()
            return any(needle in value.lower() for value in all_values(headers, name))
        case "SUBJECT":
            needle = text_arg()
            return any(
                needle in decode_subject(value).lower() for value in all_values(headers, "Subject")
            )
        case "TEXT":
            return text_arg() in message.raw.decode("utf-8", errors="replace").lower()
        case "SINCE":
            return message.internaldate.date() >= date_arg()
        case "BEFORE":
            return message.internaldate.date() < date_arg()
        case "UID":
            return _uid_in_set(str(arg()), uid, max_uid)
        case _:
            raise CommandFailed(f"BAD: FakeMailbox does not support search key {key}")


def _uid_in_set(uid_set: str, uid: int, max_uid: int) -> bool:
    for part in uid_set.split(","):
        start, _, end = part.partition(":")
        low = max_uid if start == "*" else int(start)
        high = low if not end else (max_uid if end == "*" else int(end))
        low, high = min(low, high), max(low, high)
        if low <= uid <= high:
            return True
    return False


class FakeConnection:
    """One connection to a shared FakeMailbox 'server', which can be made to drop."""

    def __init__(self, server: FakeMailbox, drops: dict[str, int]) -> None:
        self.server = server
        self.drops = drops
        self.selected = False  # a new IMAP connection has no folder selected
        self.dead = False
        self.closed = False

    def _enter(self, operation: str) -> None:
        if self.drops.get(operation, 0) > 0:
            self.drops[operation] -= 1
            self.dead = True
        if self.dead:
            raise ConnectionLost(f"dropped during {operation}")
        self.server.selected = self.selected

    def examine(self) -> FolderStatus:
        self._enter("examine")
        status = self.server.examine()
        self.selected = True
        return status

    def search(self, criteria: Sequence[Criterion]) -> list[int]:
        self._enter("search")
        return self.server.search(criteria)

    def fetch_headers(self, uids: Sequence[int]) -> dict[int, FetchedHeaders]:
        self._enter("fetch_headers")
        return self.server.fetch_headers(uids)

    def fetch_sizes(self, uids: Sequence[int]) -> dict[int, int]:
        self._enter("fetch_sizes")
        return self.server.fetch_sizes(uids)

    def fetch_message(self, uid: int) -> bytes | None:
        self._enter("fetch_message")
        return self.server.fetch_message(uid)

    def noop(self) -> None:
        self._enter("noop")

    def close(self) -> None:
        self.closed = True
