"""A ReadOnlyMailbox that survives dropped connections.

IMAP servers drop idle connections, and networks fail. On ``ConnectionLost``
the wrapper reconnects (first retry immediately, then with capped exponential
backoff), re-examines the folder if it was open, and retries the operation.

The connection is in exactly one ``_State``::

    Disconnected ──login──▶ Connected(folder_open=False) ──EXAMINE──▶ Connected(folder_open=True)
         ▲                          │                                      │
         └──── connection lost, or a command left it in an unknown state ──┘
    any ──login rejected──▶ LoginRejected (final)        any ──close()──▶ Closed (final)

Only two outcomes keep a connection: success, and ``CommandFailed`` (the
server answered NO or BAD, so it is still in step). Anything else, including
an unparseable response or an exception that interrupted a command, discards
it, so a connection in an unknown state is never reused.

Command errors are never retried. A login failure is final: no further login
is attempted until the process restarts, because every attempt with a bad
password counts towards the account's lockout limit.

Separately from the connection, ``_uidvalidity`` records which UIDVALIDITY the
caller's UIDs belong to. Commands that take UIDs are refused until the folder
has been examined. After a reconnect the folder is examined again, and if its
UIDVALIDITY changed the operation is aborted: UIDs from before the drop may now
name different messages.
"""

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from safe_imap_mcp_server.mailbox import (
    CommandFailed,
    ConnectionLost,
    Criterion,
    FetchedHeaders,
    FolderNotFound,
    FolderStatus,
    LoginFailed,
    MailboxError,
    ReadOnlyMailbox,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Disconnected:
    pass


@dataclass(frozen=True)
class _Connected:
    connection: ReadOnlyMailbox
    folder_open: bool
    """Whether the folder is examined on this connection."""


@dataclass(frozen=True)
class _LoginRejected:
    error: LoginFailed


@dataclass(frozen=True)
class _Closed:
    pass


type _State = _Disconnected | _Connected | _LoginRejected | _Closed


class ReconnectingMailbox:
    def __init__(
        self,
        connect: Callable[[], ReadOnlyMailbox],
        *,
        attempts: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._connect = connect
        self._attempts = attempts
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._sleep = sleep
        self._uidvalidity: int | None = None
        """UIDVALIDITY the caller's UIDs belong to, or None until the folder is examined."""
        self._state: _State = _Disconnected()
        self._open_connection()

    # --- ReadOnlyMailbox --------------------------------------------------------------

    def examine(self) -> FolderStatus:
        # Whatever happens, the folder the caller's UIDs refer to is re-established
        # only by a successful EXAMINE (a failed one leaves no folder selected).
        self._uidvalidity = None
        self._set_folder_open(False)
        status = self._run(lambda c: c.examine(), needs_folder=False)
        self._uidvalidity = status.uidvalidity
        self._set_folder_open(True)
        return status

    def search(self, criteria: Sequence[Criterion]) -> list[int]:
        return self._run(lambda c: c.search(criteria))

    def fetch_headers(self, uids: Sequence[int]) -> dict[int, FetchedHeaders]:
        return self._run(lambda c: c.fetch_headers(uids))

    def fetch_sizes(self, uids: Sequence[int]) -> dict[int, int]:
        return self._run(lambda c: c.fetch_sizes(uids))

    def fetch_message(self, uid: int) -> bytes | None:
        return self._run(lambda c: c.fetch_message(uid))

    def noop(self) -> None:
        self._run(lambda c: c.noop(), needs_folder=False)

    def close(self) -> None:
        self._discard_connection()
        self._state = _Closed()

    # --- internals --------------------------------------------------------------------

    def _run[T](self, operation: Callable[[ReadOnlyMailbox], T], needs_folder: bool = True) -> T:
        attempt = 1
        while True:
            try:
                return self._command(self._ready_connection(needs_folder), operation)
            except ConnectionLost as exc:
                log.warning("IMAP connection lost (attempt %d): %s", attempt, exc)
                self._discard_connection()
                if attempt >= self._attempts:
                    raise
            if attempt >= 2:  # the first retry is immediate
                self._sleep(min(self._base_delay * 2 ** (attempt - 2), self._max_delay))
            attempt += 1

    def _ready_connection(self, needs_folder: bool) -> ReadOnlyMailbox:
        """A connection in the state the operation needs, connecting if necessary."""
        state = self._state
        match state:
            case _Closed():
                raise MailboxError("the mailbox is closed")
            case _LoginRejected(error):
                raise LoginFailed(str(error))
            case _Disconnected():
                state = self._open_connection()
                log.info("reconnected to the IMAP server")
            case _Connected():
                pass
        if not needs_folder or state.folder_open:
            return state.connection
        if self._uidvalidity is None:
            raise MailboxError("the folder must be examined before UIDs can be used")
        try:
            status = self._command(state.connection, lambda c: c.examine())
        except FolderNotFound:
            self._uidvalidity = None
            raise
        if status.uidvalidity != self._uidvalidity:
            self._uidvalidity = None
            self._discard_connection()
            raise MailboxError("UIDVALIDITY changed while reconnecting; not retrying")
        self._set_folder_open(True)
        return state.connection

    def _command[T](
        self, connection: ReadOnlyMailbox, operation: Callable[[ReadOnlyMailbox], T]
    ) -> T:
        """Run one command, discarding the connection unless it is known to be in step."""
        try:
            return operation(connection)
        except (ConnectionLost, CommandFailed):
            raise  # _run handles ConnectionLost; after NO or BAD the connection is fine
        except BaseException:
            self._discard_connection()
            raise

    def _open_connection(self) -> _Connected:
        try:
            connection = self._connect()
        except LoginFailed as exc:
            self._state = _LoginRejected(exc)
            log.error("%s; not logging in again until the server is restarted", exc)
            raise
        self._state = _Connected(connection, folder_open=False)
        return self._state

    def _set_folder_open(self, folder_open: bool) -> None:
        if isinstance(self._state, _Connected):
            self._state = _Connected(self._state.connection, folder_open)

    def _discard_connection(self) -> None:
        if isinstance(self._state, _Connected):
            connection = self._state.connection
            self._state = _Disconnected()
            connection.close()
