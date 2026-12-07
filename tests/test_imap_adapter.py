"""Unit tests for the real imapclient adapter, against a recording stand-in client."""

import socket
import ssl
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from imapclient import IMAPClient  # pyright: ignore[reportMissingTypeStubs]
from imapclient.exceptions import (  # pyright: ignore[reportMissingTypeStubs]
    IMAPClientAbortError,
    IMAPClientError,
    LoginError,
    ProtocolError,
)
from imapclient.imapclient import literal  # pyright: ignore[reportMissingTypeStubs]

from safe_imap_mcp_server.config import load_config
from safe_imap_mcp_server.imap_adapter import ImapClientMailbox, connect
from safe_imap_mcp_server.mailbox import (
    CommandFailed,
    ConnectionLost,
    FetchedHeaders,
    FolderNotFound,
    FolderStatus,
    LoginFailed,
    MailboxError,
    SearchText,
)

READ_ONLY_METHODS = {"select_folder", "search", "fetch", "noop", "logout"}
ALLOWED_FETCH_ITEMS = {b"BODY.PEEK[HEADER]", b"INTERNALDATE", b"RFC822.SIZE", b"BODY.PEEK[]"}
WHEN = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


class RecordingClient:
    """Implements just enough of IMAPClient, recording every call."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = [("__init__", args, kwargs)]
        self.normalise_times = True
        self.select_response: dict[bytes, Any] = {b"UIDVALIDITY": 42, b"UIDNEXT": 7, b"EXISTS": 6}
        self.search_response: list[int] = [5, 3, 4]
        self.fetch_response: dict[int, dict[bytes, Any]] = {
            3: {b"BODY[HEADER]": b"Subject: three\r\n\r\n", b"INTERNALDATE": WHEN},
        }
        self.select_error: Exception | None = None
        self.login_error: Exception | None = None

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))

    def select_folder(self, folder: str, readonly: bool = False) -> dict[bytes, Any]:
        self._record("select_folder", folder, readonly=readonly)
        if self.select_error is not None:
            raise self.select_error
        return self.select_response

    def search(self, criteria: Any = "ALL", charset: str | None = None) -> list[int]:
        self._record("search", criteria, charset=charset)
        return self.search_response

    def fetch(self, messages: Sequence[int], data: Sequence[bytes]) -> dict[int, dict[bytes, Any]]:
        self._record("fetch", list(messages), list(data))
        return self.fetch_response

    def noop(self) -> None:
        self._record("noop")

    def logout(self) -> None:
        self._record("logout")

    def starttls(self, ssl_context: ssl.SSLContext | None = None) -> None:
        self._record("starttls", ssl_context=ssl_context)

    def login(self, username: str, password: str) -> None:
        self._record("login", username, password)
        if self.login_error is not None:
            raise self.login_error

    def method_names(self) -> list[str]:
        return [name for name, _, _ in self.calls]


@pytest.fixture
def client() -> RecordingClient:
    return RecordingClient()


@pytest.fixture
def mailbox(client: RecordingClient) -> ImapClientMailbox:
    return ImapClientMailbox(client, "Agent")  # type: ignore[arg-type]


def test_examine_selects_the_configured_folder_read_only(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    assert mailbox.examine() == FolderStatus(uidvalidity=42, uidnext=7)
    assert client.calls[-1] == ("select_folder", ("Agent",), {"readonly": True})


def test_examine_falls_back_when_server_omits_uidnext(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    client.select_response = {b"UIDVALIDITY": 42}

    assert mailbox.examine() == FolderStatus(uidvalidity=42, uidnext=6)
    assert client.calls[-1][0] == "search"


def test_examine_maps_missing_folder(client: RecordingClient, mailbox: ImapClientMailbox) -> None:
    client.select_error = IMAPClientError("select failed: [NONEXISTENT] no such mailbox")

    with pytest.raises(FolderNotFound):
        mailbox.examine()


def test_connection_aborts_are_not_mistaken_for_missing_folders(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    client.select_error = IMAPClientAbortError("socket closed")

    with pytest.raises(MailboxError) as exc_info:
        mailbox.examine()
    assert not isinstance(exc_info.value, FolderNotFound)


def test_search_passes_criteria_and_returns_sorted_uids(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    assert mailbox.search(["SUBJECT", "invoice"]) == [3, 4, 5]
    assert client.calls[-1] == ("search", (["SUBJECT", "invoice"],), {"charset": None})


def test_search_uses_utf8_charset_for_non_ascii_criteria(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    mailbox.search(["SUBJECT", "café"])

    assert client.calls[-1][2] == {"charset": "UTF-8"}


def test_search_sends_agent_values_as_literals(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    mailbox.search(["UID", "1:9", "TEXT", SearchText("{5}"), "SUBJECT", SearchText("café")])

    program = client.calls[-1][1][0]
    assert program[:3] == ["UID", "1:9", "TEXT"]
    assert isinstance(program[3], literal)
    assert program[3] == b"{5}"
    assert program[4] == "SUBJECT"
    assert isinstance(program[5], literal)
    assert program[5] == "café".encode()


@pytest.mark.parametrize("value", ["{5}", "{0+}", "(ALL", "x)", 'a "b" c\\', "café"])
def test_search_values_cannot_break_the_command_on_the_wire(value: str) -> None:
    """Against a scripted server: the value arrives intact as a synchronising literal."""
    received = _search_over_socket(SearchText(value))

    command, data = received
    assert command.endswith(b"TEXT {%d}\r\n" % len(value.encode()))
    assert data == value.encode()


def _search_over_socket(value: SearchText) -> tuple[bytes, bytes]:
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    received: list[bytes] = []

    def serve() -> None:
        connection, _ = server.accept()
        with connection, connection.makefile("rwb") as stream:
            stream.write(b"* OK ready\r\n")
            stream.flush()
            while line := stream.readline():
                tag = line.split()[0]
                if b"SEARCH" in line:
                    size = int(line[line.rindex(b"{") + 1 : -3])
                    stream.write(b"+ go ahead\r\n")
                    stream.flush()
                    received.extend([line, stream.read(size)])
                    stream.readline()  # the CRLF ending the command
                    stream.write(b"* SEARCH 7\r\n" + tag + b" OK done\r\n")
                else:
                    if b"CAPABILITY" in line:
                        stream.write(b"* CAPABILITY IMAP4rev1\r\n")
                    stream.write(tag + b" OK done\r\n")
                stream.flush()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        client = IMAPClient("127.0.0.1", port=port, ssl=False, timeout=5)
        assert ImapClientMailbox(cast(Any, client), "Agent").search(["TEXT", value]) == [7]
    finally:
        server.close()
    return received[0], received[1]


def test_search_errors_become_mailbox_errors(mailbox: ImapClientMailbox) -> None:
    def broken_search(*_args: Any, **_kwargs: Any) -> list[int]:
        raise IMAPClientError("BAD")

    mailbox._client.search = broken_search  # type: ignore[attr-defined,method-assign]

    with pytest.raises(MailboxError):
        mailbox.search(["ALL"])


def test_fetch_headers_peeks_and_maps_response(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    fetched = mailbox.fetch_headers([3, 99])

    assert fetched == {3: FetchedHeaders(b"Subject: three\r\n\r\n", WHEN)}
    assert client.calls[-1] == ("fetch", ([3, 99], [b"BODY.PEEK[HEADER]", b"INTERNALDATE"]), {})


def test_fetch_headers_with_no_uids_does_not_call_the_server(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    assert mailbox.fetch_headers([]) == {}
    assert "fetch" not in client.method_names()


def test_naive_internaldates_are_treated_as_utc(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    client.fetch_response = {
        1: {b"BODY[HEADER]": b"\r\n", b"INTERNALDATE": datetime(2026, 12, 1, 9, 0)}
    }

    assert mailbox.fetch_headers([1])[1].internaldate == WHEN


def test_only_read_only_client_methods_on_the_configured_folder_are_ever_called(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    mailbox.examine()
    mailbox.search(["ALL"])
    mailbox.fetch_headers([3])
    mailbox.fetch_sizes([3])
    mailbox.fetch_message(3)
    mailbox.noop()

    assert set(client.method_names()) - {"__init__"} <= READ_ONLY_METHODS
    for name, args, kwargs in client.calls:
        if name == "select_folder":
            assert args == ("Agent",)
            assert kwargs == {"readonly": True}
        if name == "fetch":
            assert all(item in ALLOWED_FETCH_ITEMS for item in args[1])


# --- connect ----------------------------------------------------------------------------

BASE_ARGS = ["--host", "imap.example.com", "--username", "me@example.com", "--folder", "Agent"]


def test_connect_over_tls(client: RecordingClient) -> None:
    created: list[RecordingClient] = []

    def factory(*args: Any, **kwargs: Any) -> RecordingClient:
        created.append(RecordingClient(*args, **kwargs))
        return created[-1]

    config = load_config(BASE_ARGS, {"SAFE_IMAP_PASSWORD": "pw"})
    mailbox = connect(config, client_factory=factory)  # type: ignore[arg-type]

    made = created[0]
    mailbox.examine()
    assert made.calls[-1] == ("select_folder", ("Agent",), {"readonly": True})
    made.calls.pop()
    init_kwargs = made.calls[0][2]
    assert made.calls[0][1] == ("imap.example.com",)
    assert init_kwargs["port"] == 993
    assert init_kwargs["ssl"] is True
    assert isinstance(init_kwargs["ssl_context"], ssl.SSLContext)
    assert init_kwargs["ssl_context"].verify_mode == ssl.CERT_REQUIRED
    assert init_kwargs["timeout"] == 60
    assert made.method_names()[1:] == ["login"]
    assert made.calls[1][1] == ("me@example.com", "pw")
    assert made.normalise_times is False


def test_connect_with_starttls() -> None:
    created: list[RecordingClient] = []

    def factory(*args: Any, **kwargs: Any) -> RecordingClient:
        created.append(RecordingClient(*args, **kwargs))
        return created[-1]

    config = load_config(
        [*BASE_ARGS, "--security", "starttls", "--port", "143"], {"SAFE_IMAP_PASSWORD": "pw"}
    )
    connect(config, client_factory=factory)  # type: ignore[arg-type]

    made = created[0]
    assert made.calls[0][2]["ssl"] is False
    assert made.calls[0][2]["timeout"] == 60
    assert made.method_names()[1:] == ["starttls", "login"]
    starttls_context = made.calls[1][2]["ssl_context"]
    assert starttls_context.verify_mode == ssl.CERT_REQUIRED


def test_login_failure_is_reported_without_the_password() -> None:
    def factory(*args: Any, **kwargs: Any) -> RecordingClient:
        fake = RecordingClient(*args, **kwargs)
        fake.login_error = LoginError("authentication failed for hunter2-secret")
        return fake

    config = load_config(BASE_ARGS, {"SAFE_IMAP_PASSWORD": "hunter2-secret"})

    with pytest.raises(LoginFailed) as exc_info:
        connect(config, client_factory=factory)  # type: ignore[arg-type]
    assert "hunter2-secret" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def _raise(exc: Exception) -> Any:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return broken


CALLS: dict[str, tuple[str, Callable[[ImapClientMailbox], object]]] = {
    "fetch_headers": ("fetch", lambda m: m.fetch_headers([1])),
    "fetch_sizes": ("fetch", lambda m: m.fetch_sizes([1])),
    "fetch_message": ("fetch", lambda m: m.fetch_message(1)),
    "noop": ("noop", lambda m: m.noop()),
}


@pytest.mark.parametrize("operation", list(CALLS))
def test_no_and_bad_answers_become_command_failures(
    client: RecordingClient, mailbox: ImapClientMailbox, operation: str
) -> None:
    client_method, call = CALLS[operation]
    setattr(client, client_method, _raise(IMAPClientError("boom")))

    with pytest.raises(CommandFailed):
        call(mailbox)


@pytest.mark.parametrize("operation", [*CALLS, "search"])
def test_unparseable_responses_are_not_mistaken_for_command_failures(
    client: RecordingClient, mailbox: ImapClientMailbox, operation: str
) -> None:
    """The connection may be out of step, so it must not look reusable."""
    client_method, call = CALLS.get(operation, ("search", lambda m: m.search(["ALL"])))
    setattr(client, client_method, _raise(ProtocolError("unexpected response")))

    with pytest.raises(MailboxError) as exc_info:
        call(mailbox)
    assert not isinstance(exc_info.value, CommandFailed | ConnectionLost)


@pytest.mark.parametrize(
    ("select", "response"),
    [
        (_raise(ProtocolError("unexpected response")), None),
        (None, {b"UIDNEXT": 5}),
    ],
)
def test_broken_examine_responses_are_not_mistaken_for_missing_folders(
    client: RecordingClient,
    mailbox: ImapClientMailbox,
    select: Callable[..., Any] | None,
    response: dict[bytes, Any] | None,
) -> None:
    if select is not None:
        client.select_folder = select  # type: ignore[method-assign]
    if response is not None:
        client.select_response = response

    with pytest.raises(MailboxError) as exc_info:
        mailbox.examine()
    assert not isinstance(exc_info.value, CommandFailed | ConnectionLost)


def test_fetch_skips_incomplete_response_items(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    client.fetch_response = {
        1: {b"INTERNALDATE": WHEN},
        2: {b"BODY[HEADER]": b"\r\n"},
        3: {b"BODY[HEADER]": b"Subject: ok\r\n\r\n", b"INTERNALDATE": WHEN},
    }

    assert set(mailbox.fetch_headers([1, 2, 3])) == {3}


@pytest.mark.parametrize("error", [OSError("connection refused"), IMAPClientError("bad greeting")])
def test_connection_failures_become_mailbox_errors(error: Exception) -> None:
    def factory(*_args: Any, **_kwargs: Any) -> RecordingClient:
        raise error

    config = load_config(BASE_ARGS, {"SAFE_IMAP_PASSWORD": "pw"})

    with pytest.raises(ConnectionLost, match="could not connect"):
        connect(config, client_factory=factory)  # type: ignore[arg-type]


def test_fetch_sizes_uses_rfc822_size(client: RecordingClient, mailbox: ImapClientMailbox) -> None:
    client.fetch_response = {3: {b"RFC822.SIZE": 1234}, 4: {}}

    assert mailbox.fetch_sizes([3, 4]) == {3: 1234}
    assert client.calls[-1] == ("fetch", ([3, 4], [b"RFC822.SIZE"]), {})


def test_fetch_sizes_with_no_uids_does_not_call_the_server(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    assert mailbox.fetch_sizes([]) == {}
    assert "fetch" not in client.method_names()


def test_fetch_message_peeks_the_whole_message(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    client.fetch_response = {3: {b"BODY[]": b"Subject: x\r\n\r\nbody"}}

    assert mailbox.fetch_message(3) == b"Subject: x\r\n\r\nbody"
    assert client.calls[-1] == ("fetch", ([3], [b"BODY.PEEK[]"]), {})


def test_fetch_message_returns_none_when_missing(
    client: RecordingClient, mailbox: ImapClientMailbox
) -> None:
    client.fetch_response = {}

    assert mailbox.fetch_message(3) is None


ALL_CALLS: dict[str, tuple[str, Callable[[ImapClientMailbox], object]]] = {
    **CALLS,
    "examine": ("select_folder", lambda m: m.examine()),
    "search": ("search", lambda m: m.search(["ALL"])),
}
LOST = [
    IMAPClientAbortError("socket error: EOF"),
    BrokenPipeError(32, "Broken pipe"),
    ConnectionResetError(54, "Connection reset by peer"),
    TimeoutError("timed out"),
    ssl.SSLError("bad record mac"),
]


@pytest.mark.parametrize("error", LOST, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("operation", list(ALL_CALLS))
def test_dropped_connections_raise_connection_lost(
    client: RecordingClient, mailbox: ImapClientMailbox, operation: str, error: Exception
) -> None:
    client_method, call = ALL_CALLS[operation]
    setattr(client, client_method, _raise(error))

    with pytest.raises(ConnectionLost):
        call(mailbox)


@pytest.mark.parametrize("operation", ["fetch_headers", "search", "noop"])
def test_command_errors_are_not_connection_loss(
    client: RecordingClient, mailbox: ImapClientMailbox, operation: str
) -> None:
    client_method, call = ALL_CALLS[operation]
    setattr(client, client_method, _raise(IMAPClientError("BAD command")))

    with pytest.raises(MailboxError) as exc_info:
        call(mailbox)
    assert not isinstance(exc_info.value, ConnectionLost)


def test_close_logs_out(client: RecordingClient, mailbox: ImapClientMailbox) -> None:
    mailbox.close()

    assert client.method_names()[-1] == "logout"


@pytest.mark.parametrize("error", [IMAPClientError("BYE"), OSError("gone")])
def test_close_ignores_errors(
    client: RecordingClient, mailbox: ImapClientMailbox, error: Exception
) -> None:
    client.logout = _raise(error)  # type: ignore[method-assign]

    mailbox.close()


@pytest.mark.parametrize("error", [IMAPClientAbortError("EOF"), ConnectionResetError(54, "reset")])
def test_connection_drop_during_login_is_retriable_and_reveals_nothing(error: Exception) -> None:
    def factory(*args: Any, **kwargs: Any) -> RecordingClient:
        fake = RecordingClient(*args, **kwargs)
        fake.login_error = error
        return fake

    config = load_config(BASE_ARGS, {"SAFE_IMAP_PASSWORD": "pw"})

    with pytest.raises(ConnectionLost) as exc_info:
        connect(config, client_factory=factory)  # type: ignore[arg-type]
    assert exc_info.value.__cause__ is None
