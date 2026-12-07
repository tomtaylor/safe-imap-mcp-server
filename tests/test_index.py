from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

from safe_imap_mcp_server.ids import Ref
from safe_imap_mcp_server.index import (
    FoundMessage,
    InvalidCursor,
    InvalidPageToken,
    MessageIndex,
    Page,
)
from tests.fake_mailbox import FakeMailbox, make_message
from tests.helpers import encode_raw

BASE_TIME = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
READ_ONLY_COMMANDS = {"EXAMINE", "SEARCH", "FETCH", "NOOP"}


def message(subject: str) -> bytes:
    return make_message(f"Subject: {subject}")


def message_id(uid: int, uidvalidity: int = 10) -> str:
    return Ref("m", uidvalidity, uid).encode()


def subjects(messages: Sequence[FoundMessage]) -> list[str]:
    return [str(m.headers["Subject"]) for m in messages]


@pytest.fixture
def mailbox() -> FakeMailbox:
    fake = FakeMailbox(uidvalidity=10)
    for i in range(1, 5):
        fake.add_message(message(f"m{i}"), BASE_TIME + timedelta(hours=i))
    return fake


@pytest.fixture
def index(mailbox: FakeMailbox) -> MessageIndex:
    return MessageIndex(mailbox)


# --- Single messages --------------------------------------------------------------------


def test_get_returns_a_message(index: MessageIndex) -> None:
    found = index.get(message_id(1))

    assert found is not None
    assert (found.uidvalidity, found.uid) == (10, 1)
    assert found.id == message_id(1)
    assert found.headers["Subject"] == "m1"
    assert found.internaldate == BASE_TIME + timedelta(hours=1)


@pytest.mark.parametrize(
    "bad_id",
    [
        message_id(999),
        message_id(1, uidvalidity=9),
        Ref("p", 10, 1).encode(),
        Ref("c", 10, 1).encode(),
        encode_raw(["INBOX", 10, 1]),  # the old folder-bearing format
        "garbage",
    ],
)
def test_get_returns_none_for_unknown_stale_or_malformed_ids(
    index: MessageIndex, bad_id: str
) -> None:
    assert index.get(bad_id) is None


def test_malformed_ids_never_reach_the_server(index: MessageIndex, mailbox: FakeMailbox) -> None:
    index.get("garbage")

    assert mailbox.commands == []


def test_new_uids_become_readable_when_they_arrive(
    index: MessageIndex, mailbox: FakeMailbox
) -> None:
    future = message_id(5)
    assert index.get(future) is None

    mailbox.add_message(message("arrived later"))

    assert index.get(future) is not None


# --- Listing ----------------------------------------------------------------------------


def test_list_returns_messages_newest_first(index: MessageIndex) -> None:
    page = index.page()

    assert subjects(page.messages) == ["m4", "m3", "m2", "m1"]
    assert page.next_page_token is None


def test_criteria_narrow_the_listing(index: MessageIndex) -> None:
    assert subjects(index.page(criteria=["SUBJECT", "m3"]).messages) == ["m3"]
    assert index.page(criteria=["SUBJECT", "nothing"]).messages == []


def test_criteria_follow_the_uid_range(index: MessageIndex, mailbox: FakeMailbox) -> None:
    index.page(criteria=["SUBJECT", "m"])

    (program,) = mailbox.search_programs
    assert program == ("UID", "1:4", "SUBJECT", "m")


def test_empty_folder_lists_nothing() -> None:
    assert MessageIndex(FakeMailbox()).page() == Page([], None)


def test_messages_expunged_between_search_and_fetch_are_skipped(
    index: MessageIndex, mailbox: FakeMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    search = mailbox.search

    def search_then_expunge(criteria: Sequence[object]) -> list[int]:
        uids = search(criteria)  # type: ignore[arg-type]
        mailbox.expunge(3)
        return uids

    monkeypatch.setattr(mailbox, "search", search_then_expunge)

    assert subjects(index.page().messages) == ["m4", "m2", "m1"]


# --- Pagination -------------------------------------------------------------------------


def all_pages(index: MessageIndex, limit: int) -> list[Page]:
    pages = [index.page(limit=limit)]
    while pages[-1].next_page_token is not None:
        assert len(pages) < 50, "pagination did not terminate"
        pages.append(index.page(limit=limit, page_token=pages[-1].next_page_token))
    return pages


def test_pages_split_results_in_order(index: MessageIndex) -> None:
    pages = all_pages(index, limit=3)

    assert [subjects(p.messages) for p in pages] == [["m4", "m3", "m2"], ["m1"]]


def test_exact_final_page_has_no_next_token(index: MessageIndex) -> None:
    page = index.page(limit=4)

    assert len(page.messages) == 4
    assert page.next_page_token is None


@pytest.mark.parametrize("limit", [1, 2, 3, 5, 7])
def test_pagination_returns_every_message_exactly_once(limit: int) -> None:
    fake = FakeMailbox()
    for i in range(12):
        fake.add_message(message(f"m{i}"))
    fake.expunge(5)

    returned = [s for page in all_pages(MessageIndex(fake), limit) for s in subjects(page.messages)]

    assert sorted(returned) == sorted(f"m{i}" for i in range(12) if i != 4)
    assert len(returned) == len(set(returned))


@pytest.mark.parametrize("limit", [0, -1, 101])
def test_limit_must_be_between_1_and_100(index: MessageIndex, limit: int) -> None:
    with pytest.raises(ValueError, match="limit"):
        index.page(limit=limit)


@pytest.mark.parametrize(
    "token",
    [
        "garbage",
        message_id(3),
        Ref("c", 10, 3).encode(),
        encode_raw({"v": 1, "folders": {"INBOX": [10, 3]}}),  # the old multi-folder format
        encode_raw(["p", 10, 0]),
    ],
)
def test_invalid_page_tokens_are_rejected(index: MessageIndex, token: str) -> None:
    with pytest.raises(InvalidPageToken):
        index.page(page_token=token)


def test_page_token_expires_when_uidvalidity_changes(
    index: MessageIndex, mailbox: FakeMailbox
) -> None:
    token = index.page(limit=1).next_page_token
    assert token is not None
    mailbox.reset_uidvalidity(11)

    with pytest.raises(InvalidPageToken, match="expired"):
        index.page(limit=1, page_token=token)


def test_page_token_at_the_bottom_of_the_folder_returns_nothing(index: MessageIndex) -> None:
    assert index.page(page_token=Ref("p", 10, 1).encode()) == Page([], None)


# --- New-message cursors ----------------------------------------------------------------


def test_first_check_sets_a_baseline_without_fetching(
    index: MessageIndex, mailbox: FakeMailbox
) -> None:
    result = index.check_new()

    assert result.messages == []
    assert result.cursor
    assert not result.reset
    assert not result.has_more
    assert mailbox.fetched_uids == []


def test_check_returns_only_new_messages_oldest_first(
    index: MessageIndex, mailbox: FakeMailbox
) -> None:
    cursor = index.check_new().cursor
    mailbox.add_message(message("new 1"))
    mailbox.add_message(message("new 2"))

    result = index.check_new(cursor)

    assert subjects(result.messages) == ["new 1", "new 2"]
    assert not result.reset
    assert not result.has_more


def test_check_with_no_new_mail_returns_nothing_despite_uid_star_quirk(
    index: MessageIndex, mailbox: FakeMailbox
) -> None:
    cursor = index.check_new().cursor
    mailbox.add_message(message("new"))
    cursor = index.check_new(cursor).cursor

    assert index.check_new(cursor).messages == []


def test_check_works_from_an_empty_folder() -> None:
    fake = FakeMailbox()
    index = MessageIndex(fake)
    cursor = index.check_new().cursor
    fake.add_message(message("first ever"))

    assert subjects(index.check_new(cursor).messages) == ["first ever"]


def test_uidvalidity_change_redelivers_the_folder_instead_of_skipping_mail(
    index: MessageIndex, mailbox: FakeMailbox
) -> None:
    cursor = index.check_new().cursor
    mailbox.add_message(message("arrived before the reset"))
    mailbox.reset_uidvalidity(11)

    result = index.check_new(cursor)
    assert result.reset
    assert subjects(result.messages) == ["m1", "m2", "m3", "m4", "arrived before the reset"]
    assert not result.has_more

    after = index.check_new(result.cursor)
    assert (after.messages, after.reset) == ([], False)
    mailbox.add_message(message("after reset"))
    assert subjects(index.check_new(after.cursor).messages) == ["after reset"]


def test_redelivery_after_a_reset_is_batched(index: MessageIndex, mailbox: FakeMailbox) -> None:
    cursor = index.check_new().cursor
    mailbox.reset_uidvalidity(11)

    first = index.check_new(cursor, limit=3)
    second = index.check_new(first.cursor, limit=3)

    assert (subjects(first.messages), first.reset, first.has_more) == (
        ["m1", "m2", "m3"],
        True,
        True,
    )
    assert (subjects(second.messages), second.reset, second.has_more) == (["m4"], False, False)


def test_reset_of_an_empty_folder_delivers_nothing() -> None:
    fake = FakeMailbox(uidvalidity=10)
    index = MessageIndex(fake)
    cursor = index.check_new().cursor
    fake.reset_uidvalidity(11)

    result = index.check_new(cursor)

    assert (result.messages, result.reset, result.has_more) == ([], True, False)


def test_check_respects_the_limit_and_resumes(index: MessageIndex, mailbox: FakeMailbox) -> None:
    cursor = index.check_new().cursor
    for i in range(3):
        mailbox.add_message(message(f"n{i}"))

    first = index.check_new(cursor, limit=2)
    second = index.check_new(first.cursor, limit=2)

    assert subjects(first.messages) == ["n0", "n1"]
    assert first.has_more
    assert subjects(second.messages) == ["n2"]
    assert not second.has_more


@pytest.mark.parametrize(
    "cursor",
    [
        "garbage",
        message_id(1),
        Ref("p", 10, 1).encode(),
        encode_raw(["c", 10, -1]),
        encode_raw(["c", 0, 1]),
        encode_raw(["c", 10, True]),
        encode_raw({"v": 1, "folders": {"INBOX": [10, 1]}}),  # the old multi-folder format
    ],
)
def test_invalid_cursors_are_rejected_without_touching_the_server(
    index: MessageIndex, mailbox: FakeMailbox, cursor: str
) -> None:
    with pytest.raises(InvalidCursor):
        index.check_new(cursor)
    assert mailbox.commands == []


@pytest.mark.parametrize("limit", [0, 101])
def test_check_new_limit_must_be_between_1_and_100(index: MessageIndex, limit: int) -> None:
    with pytest.raises(ValueError, match="limit"):
        index.check_new(limit=limit)


def test_every_operation_issues_only_read_only_commands(
    index: MessageIndex, mailbox: FakeMailbox
) -> None:
    cursor = index.check_new().cursor
    mailbox.add_message(message("new"))
    index.check_new(cursor)
    index.page(limit=1)
    index.get_with_body(message_id(1), max_bytes=10_000)

    assert {command[0] for command in mailbox.commands} <= READ_ONLY_COMMANDS


# --- Whole messages ---------------------------------------------------------------------


def body_fetches(mailbox: FakeMailbox) -> list[tuple[object, ...]]:
    return [c for c in mailbox.commands if c[0] == "FETCH" and c[-1] == "BODY.PEEK[]"]


def test_get_with_body_returns_the_raw_message(index: MessageIndex) -> None:
    found = index.get_with_body(message_id(1), max_bytes=10_000)

    assert found is not None
    assert found.message.uid == 1
    assert found.raw is not None
    assert found.raw.endswith(b"body")
    assert found.size == len(found.raw)


def test_unknown_message_bodies_are_never_downloaded(
    index: MessageIndex, mailbox: FakeMailbox
) -> None:
    for bad_id in [message_id(99), message_id(1, uidvalidity=9), "garbage"]:
        assert index.get_with_body(bad_id, max_bytes=10_000) is None
    assert body_fetches(mailbox) == []


def test_oversized_messages_are_not_downloaded(index: MessageIndex, mailbox: FakeMailbox) -> None:
    found = index.get_with_body(message_id(1), max_bytes=5)

    assert found is not None
    assert found.raw is None
    assert found.size > 5
    assert body_fetches(mailbox) == []


def test_servers_under_reporting_size_cannot_bypass_the_limit(
    index: MessageIndex, mailbox: FakeMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GreenMail reports RFC822.SIZE as the body size only.
    def tiny_sizes(uids: Sequence[int]) -> dict[int, int]:
        return dict.fromkeys(uids, 1)

    monkeypatch.setattr(mailbox, "fetch_sizes", tiny_sizes)

    found = index.get_with_body(message_id(1), max_bytes=5)

    assert found is not None
    assert found.raw is None
    assert found.size > 5


def test_message_vanishing_before_size_fetch_is_not_found(
    index: MessageIndex, mailbox: FakeMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_sizes(_uids: Sequence[int]) -> dict[int, int]:
        return {}

    monkeypatch.setattr(mailbox, "fetch_sizes", no_sizes)

    assert index.get_with_body(message_id(1), max_bytes=10_000) is None


def test_message_vanishing_before_body_fetch_is_not_found(
    index: MessageIndex, mailbox: FakeMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_message(_uid: int) -> bytes | None:
        return None

    monkeypatch.setattr(mailbox, "fetch_message", no_message)

    assert index.get_with_body(message_id(1), max_bytes=10_000) is None
