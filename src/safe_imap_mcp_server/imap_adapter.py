"""ReadOnlyMailbox implementation over imapclient.

This is the only module that touches an IMAP connection. It is bound to one
folder when created and never opens any other. It calls nothing on the client
except read-only commands: the folder is opened with EXAMINE
(``select_folder(readonly=True)``) and bodies are fetched with ``BODY.PEEK``
so ``\\Seen`` is never set.
"""

import ssl
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from imapclient import IMAPClient  # pyright: ignore[reportMissingTypeStubs]
from imapclient.exceptions import (  # pyright: ignore[reportMissingTypeStubs]
    IMAPClientAbortError,
    IMAPClientError,
    LoginError,
    ProtocolError,
)
from imapclient.imapclient import literal  # pyright: ignore[reportMissingTypeStubs]

from safe_imap_mcp_server.config import Config
from safe_imap_mcp_server.mailbox import (
    CommandFailed,
    ConnectionLost,
    Criterion,
    FetchedHeaders,
    FolderNotFound,
    FolderStatus,
    LoginFailed,
    MailboxError,
    SearchText,
)

TIMEOUT_SECONDS = 60


@contextmanager
def _errors(command: str) -> Generator[None]:
    """Map client exceptions onto the states a connection can be left in.

    A dropped connection is ``ConnectionLost``. A NO or BAD answer is
    ``CommandFailed``: the connection is still in step. A response imapclient
    couldn't parse is a plain ``MailboxError``: the connection can't be trusted.
    """
    try:
        yield
    except (IMAPClientAbortError, OSError) as exc:  # OSError covers socket, SSL and timeouts
        raise ConnectionLost(f"connection lost during {command}: {exc}") from exc
    except ProtocolError as exc:
        raise MailboxError(f"unparseable response to {command}: {exc}") from exc
    except IMAPClientError as exc:
        raise CommandFailed(f"{command} failed: {exc}") from exc


def _literal(value: SearchText) -> bytes:
    return cast(bytes, literal(value.encode("utf-8")))


_HEADER_ITEMS = [b"BODY.PEEK[HEADER]", b"INTERNALDATE"]


class _ReadOnlyClient(Protocol):
    """The only IMAPClient methods the mailbox adapter is allowed to call."""

    def select_folder(self, folder: str, readonly: bool = ...) -> dict[bytes, Any]: ...
    def search(self, criteria: list[Criterion | bytes], charset: str | None = ...) -> list[int]: ...
    def fetch(self, messages: list[int], data: list[bytes]) -> dict[int, dict[bytes, Any]]: ...
    def noop(self) -> Any: ...
    def logout(self) -> Any: ...


class _ConnectingClient(_ReadOnlyClient, Protocol):
    normalise_times: bool

    def starttls(self, ssl_context: ssl.SSLContext | None = ...) -> Any: ...
    def login(self, username: str, password: str) -> Any: ...


type ClientFactory = Callable[..., _ConnectingClient]
_DEFAULT_FACTORY = cast(ClientFactory, IMAPClient)


class ImapClientMailbox:
    def __init__(self, client: _ReadOnlyClient, folder: str) -> None:
        self._client = client
        self._folder = folder

    def examine(self) -> FolderStatus:
        try:
            with _errors("EXAMINE"):
                response = self._client.select_folder(self._folder, readonly=True)
        except CommandFailed as exc:
            raise FolderNotFound(self._folder) from exc
        if b"UIDVALIDITY" not in response:
            raise MailboxError("EXAMINE response has no UIDVALIDITY")
        uidvalidity = int(response[b"UIDVALIDITY"])
        if b"UIDNEXT" in response:
            uidnext = int(response[b"UIDNEXT"])
        else:
            # UIDNEXT is optional in some servers' EXAMINE responses.
            uids = self.search(["ALL"])
            uidnext = (max(uids) + 1) if uids else 1
        return FolderStatus(uidvalidity=uidvalidity, uidnext=uidnext)

    def search(self, criteria: Sequence[Criterion]) -> list[int]:
        needs_utf8 = any(isinstance(c, str) and not c.isascii() for c in criteria)
        # imapclient only quotes values containing a space, quote or backslash, so
        # agent-supplied values are always sent as literals.
        program: list[Criterion | bytes] = [
            _literal(c) if isinstance(c, SearchText) else c for c in criteria
        ]
        with _errors("SEARCH"):
            uids = self._client.search(program, charset="UTF-8" if needs_utf8 else None)
        return sorted(int(uid) for uid in uids)

    def fetch_headers(self, uids: Sequence[int]) -> dict[int, FetchedHeaders]:
        if not uids:
            return {}
        response = self._fetch(list(uids), _HEADER_ITEMS)
        fetched: dict[int, FetchedHeaders] = {}
        for uid, data in response.items():
            raw = data.get(b"BODY[HEADER]")
            when = data.get(b"INTERNALDATE")
            if not isinstance(raw, bytes) or not isinstance(when, datetime):
                continue
            fetched[int(uid)] = FetchedHeaders(
                raw, when if when.tzinfo else when.replace(tzinfo=UTC)
            )
        return fetched

    def fetch_sizes(self, uids: Sequence[int]) -> dict[int, int]:
        if not uids:
            return {}
        response = self._fetch(list(uids), [b"RFC822.SIZE"])
        return {
            int(uid): int(data[b"RFC822.SIZE"])
            for uid, data in response.items()
            if b"RFC822.SIZE" in data
        }

    def fetch_message(self, uid: int) -> bytes | None:
        raw = self._fetch([uid], [b"BODY.PEEK[]"]).get(uid, {}).get(b"BODY[]")
        return raw if isinstance(raw, bytes) else None

    def _fetch(self, uids: list[int], items: list[bytes]) -> dict[int, dict[bytes, Any]]:
        with _errors("FETCH"):
            return self._client.fetch(uids, items)

    def noop(self) -> None:
        with _errors("NOOP"):
            self._client.noop()

    def close(self) -> None:
        with suppress(IMAPClientError, OSError):
            self._client.logout()


def connect(config: Config, client_factory: ClientFactory = _DEFAULT_FACTORY) -> ImapClientMailbox:
    """Open an authenticated connection, bound to the configured folder."""
    context = ssl.create_default_context()
    try:
        if config.security == "tls":
            client = client_factory(
                config.host,
                port=config.port,
                ssl=True,
                ssl_context=context,
                timeout=TIMEOUT_SECONDS,
            )
        else:
            client = client_factory(
                config.host, port=config.port, ssl=False, timeout=TIMEOUT_SECONDS
            )
            client.starttls(ssl_context=context)
    except (IMAPClientError, OSError) as exc:
        raise ConnectionLost(f"could not connect to {config.host}:{config.port}: {exc}") from exc
    try:
        client.login(config.username, config.password)
    except (IMAPClientAbortError, OSError):
        # No cause or detail, as for login failures below.
        raise ConnectionLost("connection lost during login") from None
    except (LoginError, IMAPClientError):
        # Deliberately drop the cause: server messages might echo credentials.
        raise LoginFailed(f"IMAP login failed for {config.username}") from None
    client.normalise_times = False
    return ImapClientMailbox(client, config.folder)
