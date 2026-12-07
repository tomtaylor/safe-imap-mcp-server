from datetime import UTC, date, datetime

import pytest

from safe_imap_mcp_server.mailbox import FolderNotFound, FolderStatus, MailboxError
from tests.fake_mailbox import FakeMailbox, make_message

T1 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


@pytest.fixture
def mailbox() -> FakeMailbox:
    fake = FakeMailbox(uidvalidity=7)
    fake.add_message(
        make_message(
            "From: Alerts <alerts@vendor.com>",
            "Subject: [agent] invoice",
            body="please pay",
        ),
        internaldate=T1,
    )
    fake.add_message(
        make_message("From: news@newsletter.example", "Subject: weekly news", body="hello"),
        internaldate=T2,
    )
    return fake


def test_examine_reports_uidvalidity_and_uidnext(mailbox: FakeMailbox) -> None:
    assert mailbox.examine() == FolderStatus(uidvalidity=7, uidnext=3)


def test_examine_missing_folder_raises() -> None:
    with pytest.raises(FolderNotFound):
        FakeMailbox(exists=False).examine()


def test_search_requires_an_examined_folder(mailbox: FakeMailbox) -> None:
    with pytest.raises(MailboxError):
        mailbox.search(["ALL"])


@pytest.mark.parametrize(
    ("criteria", "expected"),
    [
        (["ALL"], [1, 2]),
        (["HEADER", "From", "VENDOR.com"], [1]),
        (["SUBJECT", "[AGENT]"], [1]),
        (["TEXT", "please"], [1]),
        (["SINCE", date(2026, 12, 2)], [2]),
        (["BEFORE", date(2026, 12, 2)], [1]),
        (["UID", "2:*"], [2]),
        (["UID", "1"], [1]),
        (["HEADER", "From", "vendor.com", "SUBJECT", "weekly"], []),
        (["UID", "1:2", "SUBJECT", "weekly"], [2]),
    ],
)
def test_search_criteria(mailbox: FakeMailbox, criteria: list[object], expected: list[int]) -> None:
    mailbox.examine()

    assert mailbox.search(criteria) == expected  # type: ignore[arg-type]


def test_uid_star_range_always_includes_the_highest_uid_like_real_imap(
    mailbox: FakeMailbox,
) -> None:
    mailbox.examine()

    assert mailbox.search(["UID", "10:*"]) == [2]


def test_fetch_headers_returns_only_the_header_block(mailbox: FakeMailbox) -> None:
    mailbox.examine()

    fetched = mailbox.fetch_headers([1, 99])

    assert set(fetched) == {1}
    assert fetched[1].internaldate == T1
    assert fetched[1].raw.endswith(b"\r\n\r\n")
    assert b"please pay" not in fetched[1].raw


def test_commands_are_recorded(mailbox: FakeMailbox) -> None:
    mailbox.examine()
    mailbox.search(["ALL"])
    mailbox.fetch_headers([1])
    mailbox.noop()

    assert [command[0] for command in mailbox.commands] == ["EXAMINE", "SEARCH", "FETCH", "NOOP"]


def test_reset_uidvalidity_renumbers_messages(mailbox: FakeMailbox) -> None:
    mailbox.reset_uidvalidity(8)

    assert mailbox.examine() == FolderStatus(uidvalidity=8, uidnext=3)
    assert mailbox.search(["ALL"]) == [1, 2]


@pytest.mark.parametrize("criteria", [["SUBJECT"], ["UID"], ["BOGUS"]])
def test_malformed_search_programs_raise(mailbox: FakeMailbox, criteria: list[object]) -> None:
    mailbox.examine()

    with pytest.raises(MailboxError):
        mailbox.search(criteria)  # type: ignore[arg-type]


def test_expunge_removes_a_message(mailbox: FakeMailbox) -> None:
    mailbox.expunge(1)
    mailbox.examine()

    assert mailbox.search(["ALL"]) == [2]


def test_fetch_sizes(mailbox: FakeMailbox) -> None:
    mailbox.examine()

    sizes = mailbox.fetch_sizes([1, 2, 99])

    assert set(sizes) == {1, 2}
    assert sizes[1] > 0


def test_fetch_message_returns_the_whole_message(mailbox: FakeMailbox) -> None:
    mailbox.examine()

    raw = mailbox.fetch_message(1)

    assert raw is not None
    assert raw.endswith(b"please pay")
    assert mailbox.fetch_message(99) is None
    assert mailbox.commands[-1][0] == "FETCH"
