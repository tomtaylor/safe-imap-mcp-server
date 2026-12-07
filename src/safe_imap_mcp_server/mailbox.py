"""The read-only mailbox boundary.

``ReadOnlyMailbox`` is the only interface the rest of the server uses to talk
to IMAP. It is bound to the single configured folder and exposes only read-only
operations, so no other module can open another folder or modify the mailbox.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol


class SearchText(str):
    """A search value from the agent, such as the text in ``TEXT <value>``.

    Mailboxes must send it as an IMAP literal, never as part of the command
    syntax: a bare ``{5}`` or ``(`` would otherwise be read as IMAP syntax.
    """


type Criterion = str | int | date
"""One token of an IMAP SEARCH program, e.g. ``["OR", "FROM", SearchText("a@b"), "ALL"]``.

Plain strings are search syntax and must come from the server code; values from
the agent must be ``SearchText``.
"""


class MailboxError(Exception):
    """An IMAP operation failed."""


class CommandFailed(MailboxError):
    """The server answered a command with NO or BAD. The connection is still usable.

    Any other ``MailboxError`` from a command means the connection may be out of
    step with the server (e.g. a response that couldn't be parsed) and must not be
    reused.
    """


class FolderNotFound(CommandFailed):
    """The configured folder does not exist on the server."""


class ConnectionLost(MailboxError):
    """The connection failed or dropped. Reconnecting may help."""


class LoginFailed(MailboxError):
    """The server rejected the credentials. Retrying won't help and may lock the account."""


@dataclass(frozen=True)
class FolderStatus:
    uidvalidity: int
    uidnext: int


@dataclass(frozen=True)
class FetchedHeaders:
    raw: bytes
    internaldate: datetime


class ReadOnlyMailbox(Protocol):
    def examine(self) -> FolderStatus:
        """Open the configured folder read-only. Later calls operate on it."""
        ...

    def search(self, criteria: Sequence[Criterion]) -> list[int]:
        """UIDs matching the criteria in the examined folder, ascending."""
        ...

    def fetch_headers(self, uids: Sequence[int]) -> dict[int, FetchedHeaders]:
        """Header blocks for the given UIDs, without setting \\Seen. Missing UIDs are omitted."""
        ...

    def fetch_sizes(self, uids: Sequence[int]) -> dict[int, int]:
        """RFC822.SIZE for the given UIDs. Missing UIDs are omitted."""
        ...

    def fetch_message(self, uid: int) -> bytes | None:
        """The whole message, without setting \\Seen, or None if it doesn't exist."""
        ...

    def noop(self) -> None: ...

    def close(self) -> None:
        """Log out, ignoring errors. The mailbox must not be used afterwards."""
        ...
