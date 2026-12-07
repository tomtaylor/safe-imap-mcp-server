"""ReconnectingMailbox: reconnects with backoff, without ever fetching the wrong mail."""

from collections.abc import Callable

import pytest

from safe_imap_mcp_server.mailbox import (
    CommandFailed,
    ConnectionLost,
    FolderNotFound,
    FolderStatus,
    LoginFailed,
    MailboxError,
)
from safe_imap_mcp_server.reconnect import ReconnectingMailbox
from tests.fake_mailbox import FakeConnection as Connection
from tests.fake_mailbox import FakeMailbox, make_message


class Harness:
    def __init__(self) -> None:
        self.server = FakeMailbox(uidvalidity=10)
        self.server.add_message(make_message("Subject: one"))
        self.server.add_message(make_message("Subject: two"))
        self.drops: dict[str, int] = {}
        self.connect_failures: list[Exception] = []
        self.connections: list[Connection] = []
        self.sleeps: list[float] = []
        self.before_connect: Callable[[], None] = lambda: None

    def connect(self) -> Connection:
        self.before_connect()
        if self.connect_failures:
            raise self.connect_failures.pop(0)
        self.connections.append(Connection(self.server, self.drops))
        return self.connections[-1]

    def mailbox(self, attempts: int = 3) -> ReconnectingMailbox:
        return ReconnectingMailbox(
            self.connect, attempts=attempts, base_delay=1.0, sleep=self.sleeps.append
        )


@pytest.fixture
def harness() -> Harness:
    return Harness()


def test_connects_once_up_front_and_reuses_the_connection(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()

    assert mailbox.search(["ALL"]) == [1, 2]
    assert len(harness.connections) == 1


def test_initial_connection_failures_propagate(harness: Harness) -> None:
    harness.connect_failures = [LoginFailed("bad password")]

    with pytest.raises(LoginFailed):
        harness.mailbox()


def test_reconnects_and_re_examines_the_folder_when_the_connection_drops(
    harness: Harness,
) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    harness.drops["search"] = 1

    assert mailbox.search(["ALL"]) == [1, 2]
    assert len(harness.connections) == 2
    assert harness.connections[0].closed
    assert harness.connections[1].selected
    assert harness.sleeps == []  # the first retry is immediate


def test_examine_after_a_drop_is_not_doubled(harness: Harness) -> None:
    mailbox = harness.mailbox()
    harness.drops["examine"] = 1

    assert mailbox.examine() == FolderStatus(10, 3)
    examines = [c for c in harness.server.commands if c[0] == "EXAMINE"]
    assert len(examines) == 1


def test_operations_without_a_folder_reconnect_without_examining(harness: Harness) -> None:
    mailbox = harness.mailbox()
    harness.drops["noop"] = 1

    mailbox.noop()
    assert not harness.connections[1].selected


def test_uidvalidity_change_across_a_reconnect_aborts_instead_of_fetching(
    harness: Harness,
) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    harness.drops["fetch_message"] = 1
    harness.before_connect = lambda: harness.server.reset_uidvalidity(11)

    with pytest.raises(MailboxError) as exc_info:
        mailbox.fetch_message(1)

    assert not isinstance(exc_info.value, ConnectionLost)
    assert "UIDVALIDITY" in str(exc_info.value)
    assert harness.server.fetched_uids == []


def test_backs_off_exponentially_then_gives_up(harness: Harness) -> None:
    mailbox = harness.mailbox(attempts=4)
    mailbox.examine()
    harness.drops["search"] = 1
    harness.connect_failures = [ConnectionLost("refused")] * 3

    with pytest.raises(ConnectionLost):
        mailbox.search(["ALL"])

    assert harness.sleeps == [1.0, 2.0]


def test_backoff_is_capped(harness: Harness) -> None:
    mailbox = ReconnectingMailbox(
        harness.connect, attempts=8, base_delay=1.0, max_delay=5.0, sleep=harness.sleeps.append
    )
    harness.drops["noop"] = 1
    harness.connect_failures = [ConnectionLost("refused")] * 7

    with pytest.raises(ConnectionLost):
        mailbox.noop()

    assert harness.sleeps == [1.0, 2.0, 4.0, 5.0, 5.0, 5.0]


def test_recovers_after_failed_reconnect_attempts(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    harness.drops["search"] = 1
    harness.connect_failures = [ConnectionLost("refused")]

    assert mailbox.search(["ALL"]) == [1, 2]
    assert harness.sleeps == [1.0]


def test_login_failure_while_reconnecting_is_not_retried(harness: Harness) -> None:
    mailbox = harness.mailbox(attempts=5)
    harness.drops["noop"] = 1
    harness.connect_failures = [LoginFailed("password changed")]

    with pytest.raises(LoginFailed):
        mailbox.noop()

    assert harness.sleeps == []


def test_after_a_login_failure_no_later_call_logs_in_again(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    attempts: list[None] = []
    harness.before_connect = lambda: attempts.append(None)
    harness.drops["search"] = 1
    harness.connect_failures = [LoginFailed("password changed")]
    with pytest.raises(LoginFailed):
        mailbox.search(["ALL"])

    for _ in range(3):
        with pytest.raises(LoginFailed, match="password changed"):
            mailbox.search(["ALL"])
        with pytest.raises(LoginFailed):
            mailbox.examine()

    assert len(attempts) == 1
    assert len(harness.connections) == 1


def test_command_errors_are_not_retried(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()

    with pytest.raises(MailboxError):
        mailbox.search(["BOGUS"])

    assert len(harness.connections) == 1


def test_tries_again_on_the_next_call_after_giving_up(harness: Harness) -> None:
    mailbox = harness.mailbox(attempts=2)
    mailbox.examine()
    harness.drops["search"] = 1
    harness.connect_failures = [ConnectionLost("refused")]
    with pytest.raises(ConnectionLost):
        mailbox.search(["ALL"])

    assert mailbox.search(["ALL"]) == [1, 2]


def test_close_closes_the_connection(harness: Harness) -> None:
    mailbox = harness.mailbox()

    mailbox.close()

    assert harness.connections[0].closed


def test_folder_is_re_examined_even_if_the_reconnect_happened_during_noop(
    harness: Harness,
) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    harness.drops["noop"] = 1
    mailbox.noop()

    assert mailbox.search(["ALL"]) == [1, 2]


def test_uidvalidity_change_is_caught_even_if_the_reconnect_happened_during_noop(
    harness: Harness,
) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    harness.drops["noop"] = 1
    harness.before_connect = lambda: harness.server.reset_uidvalidity(11)
    mailbox.noop()

    with pytest.raises(MailboxError, match="UIDVALIDITY"):
        mailbox.fetch_message(1)
    assert harness.server.fetched_uids == []


def test_uids_stay_unusable_after_a_uidvalidity_abort_until_examined_again(
    harness: Harness,
) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    harness.drops["fetch_message"] = 1
    harness.before_connect = lambda: harness.server.reset_uidvalidity(11)
    with pytest.raises(MailboxError, match="UIDVALIDITY"):
        mailbox.fetch_message(1)
    harness.before_connect = lambda: None

    with pytest.raises(MailboxError):
        mailbox.fetch_message(1)
    assert harness.server.fetched_uids == []

    assert mailbox.examine().uidvalidity == 11
    assert mailbox.fetch_message(1) is not None


def test_fetch_sizes_and_headers_survive_drops(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    harness.drops.update(fetch_sizes=1, fetch_headers=1)

    assert set(mailbox.fetch_sizes([1, 2])) == {1, 2}
    assert set(mailbox.fetch_headers([1, 2])) == {1, 2}


# --- Connection states ------------------------------------------------------------------


def fail_once(harness: Harness, method: str, error: BaseException) -> None:
    """Make the next call of a FakeMailbox method raise ``error``."""
    original = getattr(harness.server, method)

    def failing(*args: object) -> object:
        setattr(harness.server, method, original)
        raise error

    setattr(harness.server, method, failing)


def searches(harness: Harness) -> int:
    return sum(1 for c in harness.server.commands if c[0] == "SEARCH")


def test_after_no_or_bad_the_connection_is_kept(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    fail_once(harness, "search", CommandFailed("NO: try later"))
    with pytest.raises(CommandFailed):
        mailbox.search(["ALL"])

    assert mailbox.search(["ALL"]) == [1, 2]
    assert len(harness.connections) == 1
    assert not harness.connections[0].closed


@pytest.mark.parametrize(
    "error",
    [
        MailboxError("unparseable response to SEARCH"),
        RuntimeError("bug in response handling"),
        KeyboardInterrupt(),
    ],
)
def test_a_connection_left_in_an_unknown_state_is_discarded_not_retried(
    harness: Harness, error: BaseException
) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    fail_once(harness, "search", error)
    with pytest.raises(type(error)):
        mailbox.search(["ALL"])

    assert harness.connections[0].closed
    assert len(harness.connections) == 1  # not retried

    assert mailbox.search(["ALL"]) == [1, 2]
    assert len(harness.connections) == 2
    assert harness.connections[1].selected  # the folder was examined again first


def test_uid_commands_are_refused_until_the_folder_is_examined(harness: Harness) -> None:
    mailbox = harness.mailbox()

    with pytest.raises(MailboxError, match="examined"):
        mailbox.search(["ALL"])
    with pytest.raises(MailboxError, match="examined"):
        mailbox.fetch_message(1)

    assert harness.server.commands == []
    assert not harness.connections[0].closed  # refusing sent nothing, so the connection is fine


def test_uid_commands_are_refused_after_the_folder_disappears(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    fail_once(harness, "examine", FolderNotFound("the folder"))
    with pytest.raises(FolderNotFound):
        mailbox.examine()

    with pytest.raises(MailboxError, match="examined"):
        mailbox.search(["ALL"])
    assert searches(harness) == 0


def test_uid_commands_are_refused_after_a_uidvalidity_abort(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    harness.drops["search"] = 1
    harness.before_connect = lambda: harness.server.reset_uidvalidity(11)
    with pytest.raises(MailboxError, match="UIDVALIDITY"):
        mailbox.search(["ALL"])

    with pytest.raises(MailboxError, match="examined"):
        mailbox.search(["ALL"])
    assert searches(harness) == 0

    assert mailbox.examine().uidvalidity == 11
    assert mailbox.search(["ALL"]) == [1, 2]


def test_a_closed_mailbox_never_reconnects(harness: Harness) -> None:
    mailbox = harness.mailbox()
    mailbox.examine()
    mailbox.close()

    with pytest.raises(MailboxError, match="closed"):
        mailbox.examine()
    with pytest.raises(MailboxError, match="closed"):
        mailbox.noop()

    assert len(harness.connections) == 1
