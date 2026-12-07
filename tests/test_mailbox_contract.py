"""Behaviour every ReadOnlyMailbox must share, so tests against FakeMailbox are meaningful.

Runs against FakeMailbox always, and against a real IMAP server (e.g. GreenMail)
with ``pytest -m integration`` when SAFE_IMAP_TEST_HOST etc. are set:

    docker run -p 3143:3143 greenmail/standalone
    SAFE_IMAP_TEST_HOST=localhost SAFE_IMAP_TEST_PORT=3143 \\
    SAFE_IMAP_TEST_USERNAME=test@localhost SAFE_IMAP_TEST_PASSWORD=test \\
        uv run pytest -m integration
"""

import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pytest

from safe_imap_mcp_server.headers import decode_subject, parse_headers
from safe_imap_mcp_server.mailbox import FolderNotFound, ReadOnlyMailbox, SearchText
from tests.fake_mailbox import FakeMailbox, make_message

SEEDED = [
    (
        make_message("From: Alerts <Alerts@Vendor.com>", "Subject: from vendor"),
        datetime(2026, 11, 1, tzinfo=UTC),
    ),
    (
        make_message("Subject: =?utf-8?q?=5BAgent=5D_encoded?="),
        datetime(2026, 12, 2, tzinfo=UTC),
    ),
    (
        make_message("From: other@elsewhere.example", "Subject: unrelated", body="needle"),
        datetime(2026, 12, 3, tzinfo=UTC),
    ),
]
ELSEWHERE = make_message("Subject: in another folder")


@dataclass
class Backend:
    mailbox: ReadOnlyMailbox
    missing: Callable[[], ReadOnlyMailbox]
    """A mailbox bound to a folder that doesn't exist."""
    seen_flags: Callable[[], dict[int, bool]] | None = None


def _fake_backend() -> Backend:
    fake = FakeMailbox(uidvalidity=5)
    for raw, when in SEEDED:
        fake.add_message(raw, when)
    return Backend(fake, lambda: FakeMailbox(exists=False))


def _real_backend() -> Iterator[Backend]:
    host = os.environ.get("SAFE_IMAP_TEST_HOST")
    if not host:
        pytest.skip("set SAFE_IMAP_TEST_HOST to run against a real IMAP server")
    from imapclient import IMAPClient  # pyright: ignore[reportMissingTypeStubs]

    from safe_imap_mcp_server.imap_adapter import ImapClientMailbox

    port = int(os.environ.get("SAFE_IMAP_TEST_PORT", "3143"))
    username = os.environ.get("SAFE_IMAP_TEST_USERNAME", "test@localhost")
    password = os.environ.get("SAFE_IMAP_TEST_PASSWORD", "test")

    # A separate, writable connection seeds the data; the adapter under test only reads.
    seeder: Any = IMAPClient(host, port=port, ssl=False)
    seeder.login(username, password)
    folder = f"Contract-{uuid.uuid4().hex[:8]}"
    seeder.create_folder(folder)
    for raw, when in SEEDED:
        seeder.append(folder, raw, flags=(), msg_time=when)
    seeder.append("INBOX", ELSEWHERE, flags=())

    reader: Any = IMAPClient(host, port=port, ssl=False)
    reader.login(username, password)
    reader.normalise_times = False

    def seen_flags() -> dict[int, bool]:
        seeder.select_folder(folder, readonly=True)
        flags: dict[int, tuple[bytes, ...]] = seeder.get_flags(seeder.search(["ALL"]))
        return {uid: b"\\Seen" in f for uid, f in flags.items()}

    def missing() -> ReadOnlyMailbox:
        return ImapClientMailbox(reader, f"Missing-{uuid.uuid4().hex}")

    try:
        yield Backend(ImapClientMailbox(reader, folder), missing, seen_flags)
    finally:
        seeder.delete_folder(folder)
        seeder.logout()
        reader.logout()


@pytest.fixture(params=["fake", pytest.param("real", marks=pytest.mark.integration)])
def backend(request: pytest.FixtureRequest) -> Iterator[Backend]:
    if request.param == "fake":
        yield _fake_backend()
    else:
        yield from _real_backend()


def subjects_of(backend: Backend, uids: list[int]) -> set[str]:
    fetched = backend.mailbox.fetch_headers(uids)
    return {decode_subject(str(parse_headers(f.raw)["Subject"])) for f in fetched.values()}


def test_examine_reports_status_of_only_the_bound_folder(backend: Backend) -> None:
    status = backend.mailbox.examine()
    uids = backend.mailbox.search(["ALL"])

    assert status.uidvalidity > 0
    assert len(uids) == len(SEEDED)
    assert status.uidnext > max(uids)
    assert "in another folder" not in subjects_of(backend, uids)


def test_examine_missing_folder(backend: Backend) -> None:
    with pytest.raises(FolderNotFound):
        backend.missing().examine()


def test_search_all_is_ascending(backend: Backend) -> None:
    backend.mailbox.examine()
    uids = backend.mailbox.search(["ALL"])

    assert uids == sorted(uids)


@pytest.mark.parametrize(
    ("criteria", "expected_subjects"),
    [
        (["HEADER", "From", SearchText("vendor.com")], {"from vendor"}),
        (["SUBJECT", SearchText("[agent]")], {"[Agent] encoded"}),
        (["TEXT", SearchText("needle")], {"unrelated"}),
        # IMAP syntax in agent values is matched as text, not interpreted.
        (["TEXT", SearchText("{5}")], set[str]()),
        (["SUBJECT", SearchText("(agent")], set[str]()),
        (["SUBJECT", SearchText('"agent" \\')], set[str]()),
        (["SINCE", date(2026, 12, 1)], {"[Agent] encoded", "unrelated"}),
        (["BEFORE", date(2026, 12, 1)], {"from vendor"}),
    ],
)
def test_search_semantics(
    backend: Backend, criteria: list[object], expected_subjects: set[str]
) -> None:
    backend.mailbox.examine()
    uids = backend.mailbox.search(criteria)  # type: ignore[arg-type]

    assert subjects_of(backend, uids) == expected_subjects


def test_uid_star_range_returns_at_most_the_highest_uid(backend: Backend) -> None:
    status = backend.mailbox.examine()

    # RFC 3501 says "n:*" includes the highest UID even when it's below n; GreenMail
    # returns nothing. MessageIndex tolerates both.
    assert backend.mailbox.search(["UID", f"{status.uidnext + 5}:*"]) in ([], [status.uidnext - 1])


def test_fetch_headers_returns_header_block_and_aware_date(backend: Backend) -> None:
    backend.mailbox.examine()
    uids = backend.mailbox.search(["ALL"])

    fetched = backend.mailbox.fetch_headers(uids[:1])

    only = fetched[uids[0]]
    # Servers differ on whether the terminating blank line is included.
    assert only.raw.endswith(b"\r\n")
    assert b"body" not in only.raw
    assert only.internaldate.tzinfo is not None


def test_fetch_sizes_and_whole_messages(backend: Backend) -> None:
    backend.mailbox.examine()
    uids = backend.mailbox.search(["ALL"])

    sizes = backend.mailbox.fetch_sizes(uids)
    raw = backend.mailbox.fetch_message(uids[0])

    assert set(sizes) == set(uids)
    assert all(size > 0 for size in sizes.values())
    assert raw is not None
    assert raw.endswith(b"body")
    # Not asserted: sizes[uid] == len(raw). GreenMail reports the body size only, so
    # MessageIndex re-checks the downloaded length against the limit.


def test_reading_never_sets_seen(backend: Backend) -> None:
    if backend.seen_flags is None:
        pytest.skip("flags are only observable on a real server")
    backend.mailbox.examine()
    uids = backend.mailbox.search(["ALL"])
    backend.mailbox.fetch_headers(uids)
    backend.mailbox.fetch_sizes(uids)
    for uid in uids:
        backend.mailbox.fetch_message(uid)

    assert not any(backend.seen_flags().values())
