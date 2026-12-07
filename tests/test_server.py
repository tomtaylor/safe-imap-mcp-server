"""End-to-end tool tests through an in-process MCP client, against FakeMailbox."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from safe_imap_mcp_server.config import Config, load_config
from safe_imap_mcp_server.extract import extract_text, extract_text_inline
from safe_imap_mcp_server.ids import Ref
from safe_imap_mcp_server.index import MessageIndex
from safe_imap_mcp_server.mailbox import LoginFailed, MailboxError, SearchText
from safe_imap_mcp_server.server import _serve_stdio, build_server  # pyright: ignore[reportPrivateUsage]
from safe_imap_mcp_server.service import MailService, ToolFailure
from tests.documents import make_docx, make_pdf
from tests.fake_mailbox import FakeMailbox, make_message
from tests.helpers import encode_raw

ME = "me@example.com"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
BASE_ARGS = ["--host", "imap.example.com", "--username", ME, "--folder", "Agent"]
SUMMARY_FIELDS = {"id", "received_at", "date", "sender", "to", "cc", "subject"}


def mid(uid: int, uidvalidity: int = 10) -> str:
    return Ref("m", uidvalidity, uid).encode()


def plain(subject: str, body: str = "hello") -> bytes:
    return make_message(
        "From: Vendor <alerts@vendor.com>",
        f"To: {ME}",
        f"Subject: {subject}",
        "Date: Tue, 01 Dec 2026 09:00:00 +0000",
        body=body,
    )


def make_config(*extra: str) -> Config:
    return load_config([*BASE_ARGS, *extra], {"SAFE_IMAP_PASSWORD": "pw"})


@pytest.fixture
def mailbox() -> FakeMailbox:
    fake = FakeMailbox(uidvalidity=10)
    fake.add_message(plain("first"), T0)
    fake.add_message(plain("second"), T0 + timedelta(hours=2))
    return fake


ClientFactory = Callable[..., AbstractAsyncContextManager[Client]]


@pytest.fixture
def connect(mailbox: FakeMailbox) -> ClientFactory:
    @asynccontextmanager
    async def factory(*extra: str) -> AsyncGenerator[Client]:
        config = make_config(*extra)
        service = MailService(MessageIndex(mailbox), config, extract=extract_text_inline)
        server = build_server(
            service,
            allow_raw_html=config.allow_raw_html,
            allow_save=config.attachment_dir is not None,
        )
        async with Client(server) as client:
            yield client

    return factory


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


async def call_error(client: Client, tool: str, **arguments: Any) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text  # type: ignore[union-attr]


# --- Tool surface -----------------------------------------------------------------------


async def test_exposes_exactly_the_read_only_tools(connect: ClientFactory) -> None:
    async with connect() as client:
        tools = (await client.list_tools()).tools

        assert sorted(t.name for t in tools) == [
            "check_new_messages",
            "get_attachment_text",
            "get_message",
            "list_messages",
            "search_messages",
        ]
        for tool in tools:
            assert tool.annotations is not None
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            assert tool.description
            assert "untrusted" in tool.description.lower()


async def test_no_tool_accepts_a_folder(connect: ClientFactory, tmp_path: Path) -> None:
    async with connect("--allow-raw-html", "--attachment-dir", str(tmp_path)) as client:
        tools = (await client.list_tools()).tools

        for tool in tools:
            assert "folder" not in tool.input_schema["properties"], tool.name


async def test_folder_arguments_have_no_effect(connect: ClientFactory) -> None:
    async with connect() as client:
        plain_listing = await call(client, "list_messages")
        with_folder = await call(client, "list_messages", folder="INBOX")

        assert with_folder == plain_listing


async def test_get_message_has_no_format_parameter_by_default(connect: ClientFactory) -> None:
    async with connect() as client:
        tool = next(t for t in (await client.list_tools()).tools if t.name == "get_message")

        assert "format" not in tool.input_schema["properties"]


async def test_get_message_has_format_parameter_when_raw_html_allowed(
    connect: ClientFactory,
) -> None:
    async with connect("--allow-raw-html") as client:
        tool = next(t for t in (await client.list_tools()).tools if t.name == "get_message")

        assert "format" in tool.input_schema["properties"]


# --- list_messages ----------------------------------------------------------------------


async def test_list_messages_returns_summaries(connect: ClientFactory) -> None:
    async with connect() as client:
        result = await call(client, "list_messages")

        assert [m["subject"] for m in result["messages"]] == ["second", "first"]
        assert result["next_page_token"] is None
        first = result["messages"][1]
        assert set(first) == SUMMARY_FIELDS
        assert first["sender"] == "Vendor <alerts@vendor.com>"
        assert first["to"] == ME
        assert first["received_at"] == T0.isoformat()
        assert first["date"] == "2026-12-01T09:00:00+00:00"
        assert first["id"] == mid(1)


async def test_list_messages_paginates(connect: ClientFactory) -> None:
    async with connect() as client:
        page1 = await call(client, "list_messages", limit=1)
        page2 = await call(client, "list_messages", limit=1, page_token=page1["next_page_token"])

        assert [m["subject"] for m in page1["messages"]] == ["second"]
        assert [m["subject"] for m in page2["messages"]] == ["first"]
        assert page2["next_page_token"] is None


async def test_list_messages_filters_by_date(connect: ClientFactory, mailbox: FakeMailbox) -> None:
    mailbox.add_message(plain("later"), T0 + timedelta(days=3))
    async with connect() as client:
        result = await call(client, "list_messages", since="2026-12-02")

        assert [m["subject"] for m in result["messages"]] == ["later"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"limit": 0},
        {"limit": 101},
        {"since": "yesterday"},
        {"since": "2026-13-01"},
        {"page_token": "garbage"},
    ],
)
async def test_list_messages_rejects_invalid_arguments(
    connect: ClientFactory, arguments: dict[str, Any]
) -> None:
    async with connect() as client:
        await call_error(client, "list_messages", **arguments)


# --- check_new_messages -----------------------------------------------------------------


async def test_check_new_messages_baseline_then_new_mail(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    async with connect() as client:
        baseline = await call(client, "check_new_messages")
        mailbox.add_message(plain("brand new"), T0 + timedelta(days=1))
        update = await call(client, "check_new_messages", cursor=baseline["cursor"])

        assert baseline["messages"] == []
        assert [m["subject"] for m in update["messages"]] == ["brand new"]
        assert set(update["messages"][0]) == SUMMARY_FIELDS
        assert update["reset"] is False
        assert update["has_more"] is False
        assert update["cursor"] != baseline["cursor"]


async def test_check_new_messages_rejects_invalid_cursors(connect: ClientFactory) -> None:
    async with connect() as client:
        message = await call_error(client, "check_new_messages", cursor="garbage")

        assert "cursor" in message.lower()


# --- search_messages --------------------------------------------------------------------


async def test_search_messages_narrows_results(connect: ClientFactory) -> None:
    async with connect() as client:
        by_subject = await call(client, "search_messages", subject="second")
        by_sender = await call(client, "search_messages", sender="vendor.com")
        by_text = await call(client, "search_messages", text="hello")

        assert [m["subject"] for m in by_subject["messages"]] == ["second"]
        assert [m["subject"] for m in by_sender["messages"]] == ["second", "first"]
        assert [m["subject"] for m in by_text["messages"]] == ["second", "first"]


async def test_search_by_date_range(connect: ClientFactory, mailbox: FakeMailbox) -> None:
    mailbox.add_message(plain("way later"), T0 + timedelta(days=10))
    async with connect() as client:
        result = await call(client, "search_messages", since="2026-12-01", before="2026-12-05")

        assert [m["subject"] for m in result["messages"]] == ["second", "first"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"text": ""},
        {"text": "x" * 201},
        {"subject": "line\r\nbreak"},
        {"sender": "nul\x00byte"},
        {"before": "not-a-date"},
    ],
)
async def test_search_rejects_invalid_arguments(
    connect: ClientFactory, arguments: dict[str, Any]
) -> None:
    async with connect() as client:
        await call_error(client, "search_messages", **arguments)


async def test_search_values_are_marked_as_agent_text(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    # Unmarked, values like "{5}" or "(" would be sent to the server as IMAP syntax.
    async with connect() as client:
        await call(client, "search_messages", text="{5}", sender="(x", subject="y)")

    program = mailbox.search_programs[-1]
    values = [
        program[program.index(key) + offset]
        for key, offset in [("TEXT", 1), ("From", 1), ("SUBJECT", 1)]
    ]
    assert values == ["{5}", "(x", "y)"]
    assert all(isinstance(value, SearchText) for value in values)
    assert not any(isinstance(token, SearchText) for token in program if token not in values)


# --- get_message ------------------------------------------------------------------------


def rich_message() -> bytes:
    message = EmailMessage()
    message["From"] = "=?utf-8?q?Caf=C3=A9?= <cafe@vendor.com>"
    message["To"] = ME
    message["Cc"] = "boss@example.com"
    message["Reply-To"] = "replies@vendor.com"
    message["Subject"] = "Invoice"
    message["Date"] = "Tue, 01 Dec 2026 09:00:00 +0000"
    message["Message-ID"] = "<abc@vendor.com>"
    message["In-Reply-To"] = "<prev@example.com>"
    message["References"] = "<root@example.com> <prev@example.com>"
    message.set_content("Plain body")
    message.add_alternative("<p>HTML body</p>", subtype="html")
    message.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="inv.pdf")
    return message.as_bytes()


async def test_get_message_returns_headers_body_and_attachments(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    uid = mailbox.add_message(rich_message(), T0)
    async with connect() as client:
        result = await call(client, "get_message", id=mid(uid))

        assert result["sender"] == "Café <cafe@vendor.com>"
        assert result["cc"] == "boss@example.com"
        assert result["reply_to"] == "replies@vendor.com"
        assert result["subject"] == "Invoice"
        assert result["message_id"] == "<abc@vendor.com>"
        assert result["in_reply_to"] == "<prev@example.com>"
        assert result["references"] == "<root@example.com> <prev@example.com>"
        assert result["body"] == {"format": "text", "content": "Plain body", "truncated": False}
        assert result["body_unavailable_reason"] is None
        assert result["attachments"] == [
            {
                "attachment_id": "2",
                "filename": "inv.pdf",
                "content_type": "application/pdf",
                "size": 8,
                "text_extractable": True,
            }
        ]
        assert "untrusted" in result["notice"].lower()


async def test_missing_stale_and_malformed_ids_give_the_same_error(
    connect: ClientFactory,
) -> None:
    async with connect() as client:
        errors = {
            await call_error(client, "get_message", id=message_id)
            for message_id in [
                mid(999),
                mid(1, uidvalidity=9),
                Ref("p", 10, 1).encode(),
                encode_raw(["INBOX", 10, 1]),  # the old folder-bearing format
                "garbage",
            ]
        }

        assert len(errors) == 1
        assert "not found" in errors.pop().lower()


async def test_get_message_reports_oversized_bodies(connect: ClientFactory) -> None:
    async with connect("--max-message-bytes", "10") as client:
        result = await call(client, "get_message", id=mid(1))

        assert result["subject"] == "first"
        assert result["body"] is None
        assert result["attachments"] == []
        assert "too large" in result["body_unavailable_reason"]


async def test_get_message_truncates_long_bodies(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    uid = mailbox.add_message(plain("long", body="y" * 100), T0)
    async with connect("--max-body-chars", "10") as client:
        result = await call(client, "get_message", id=mid(uid))

        assert result["body"] == {"format": "text", "content": "y" * 10, "truncated": True}


async def test_get_message_raw_html_when_allowed(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    uid = mailbox.add_message(rich_message(), T0)
    async with connect("--allow-raw-html") as client:
        message_id = mid(uid)

        as_text = await call(client, "get_message", id=message_id)
        as_html = await call(client, "get_message", id=message_id, format="html")

        assert as_text["body"]["format"] == "text"
        assert as_html["body"]["format"] == "html"
        assert "<p>HTML body</p>" in as_html["body"]["content"]


async def test_format_argument_is_ignored_when_raw_html_is_not_allowed(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    uid = mailbox.add_message(rich_message(), T0)
    async with connect() as client:
        result = await call(client, "get_message", id=mid(uid), format="html")

        assert result["body"]["format"] == "text"


# --- Failures ---------------------------------------------------------------------------


async def test_mailbox_failures_do_not_leak_details(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    async with connect() as client:

        def broken(*_args: object) -> object:
            raise MailboxError("internal detail: Secret folder exists at /var/mail/secret")

        mailbox.search = broken  # type: ignore[method-assign]
        message = await call_error(client, "list_messages")

        assert "Secret" not in message
        assert "unavailable" in message.lower()


async def test_login_failures_tell_the_agent_not_to_retry(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    async with connect() as client:

        def rejected(*_args: object) -> object:
            raise LoginFailed("IMAP login failed for me@example.com")

        mailbox.search = rejected  # type: ignore[method-assign]
        message = await call_error(client, "list_messages")

        assert "rejected the login" in message
        assert "will not help" in message


async def test_tools_issue_only_read_only_commands(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    async with connect() as client:
        baseline = await call(client, "check_new_messages")
        await call(client, "list_messages")
        await call(client, "search_messages", text="hello")
        await call(client, "get_message", id=mid(1))
        await call(client, "check_new_messages", cursor=baseline["cursor"])

        assert {command[0] for command in mailbox.commands} <= {
            "EXAMINE",
            "SEARCH",
            "FETCH",
            "NOOP",
        }


async def test_unparseable_date_header_is_reported_as_none(
    connect: ClientFactory, mailbox: FakeMailbox
) -> None:
    raw = make_message("Subject: bad date", "Date: not a date")
    mailbox.add_message(raw, T0 + timedelta(days=5))
    async with connect() as client:
        result = await call(client, "list_messages", limit=1)

    assert result["messages"][0]["subject"] == "bad date"
    assert result["messages"][0]["date"] is None


async def test_message_without_a_text_body(connect: ClientFactory, mailbox: FakeMailbox) -> None:
    message = EmailMessage()
    message["Subject"] = "just a pdf"
    message.set_content(b"%PDF", maintype="application", subtype="pdf", filename="a.pdf")
    uid = mailbox.add_message(message.as_bytes(), T0)
    async with connect() as client:
        result = await call(client, "get_message", id=mid(uid))

    assert result["body"] is None
    assert result["body_unavailable_reason"] is None
    assert [a["filename"] for a in result["attachments"]] == ["a.pdf"]


@pytest.mark.parametrize("limit", [0, 101])
def test_service_validates_limits_independently_of_the_schema(
    mailbox: FakeMailbox, limit: int
) -> None:
    config = make_config()
    service = MailService(MessageIndex(mailbox), config)

    for call_with_limit in [
        lambda: service.list_messages(limit=limit),
        lambda: service.search_messages(limit=limit),
        lambda: service.check_new_messages(limit=limit),
    ]:
        with pytest.raises(ToolFailure, match="limit"):
            call_with_limit()


def test_serve_stdio_runs_the_stdio_transport() -> None:
    calls: list[str] = []

    class StubServer:
        def run(self, transport: str) -> None:
            calls.append(transport)

    _serve_stdio(StubServer())  # type: ignore[arg-type]

    assert calls == ["stdio"]


# --- Attachments ------------------------------------------------------------------------

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def message_with(*attachments: tuple[bytes, str, str, str]) -> bytes:
    message = EmailMessage()
    message["Subject"] = "with attachments"
    message.set_content("see attached")
    for data, maintype, subtype, filename in attachments:
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return message.as_bytes()


@pytest.fixture
def attachment_message(mailbox: FakeMailbox) -> str:
    raw = message_with(
        (make_pdf("Invoice total 42"), "application", "pdf", "invoice.pdf"),
        (b"PNGDATA", "image", "png", "logo.png"),
        (make_docx("Contract terms"), "application", DOCX_TYPE.split("/")[1], "contract.docx"),
        (b"%PDF-1.4 corrupt", "application", "pdf", "broken.pdf"),
    )
    uid = mailbox.add_message(raw, T0)
    return mid(uid)


async def test_get_attachment_text_extracts_pdf_and_docx(
    connect: ClientFactory, attachment_message: str
) -> None:
    async with connect() as client:
        pdf = await call(client, "get_attachment_text", id=attachment_message, attachment_id="2")
        docx = await call(client, "get_attachment_text", id=attachment_message, attachment_id="4")

    assert pdf["text"] == "Invoice total 42"
    assert pdf["truncated"] is False
    assert pdf["filename"] == "invoice.pdf"
    assert pdf["content_type"] == "application/pdf"
    assert "untrusted" in pdf["notice"].lower()
    assert docx["text"] == "Contract terms"


async def test_get_attachment_text_truncates_to_max_chars(
    connect: ClientFactory, attachment_message: str
) -> None:
    async with connect() as client:
        result = await call(
            client, "get_attachment_text", id=attachment_message, attachment_id="2", max_chars=7
        )

    assert result["text"] == "Invoice"
    assert result["truncated"] is True


async def test_get_attachment_text_max_chars_is_capped_by_config(
    connect: ClientFactory, attachment_message: str
) -> None:
    async with connect("--max-body-chars", "100") as client:
        message = await call_error(
            client, "get_attachment_text", id=attachment_message, attachment_id="2", max_chars=101
        )

    assert "max_chars" in message


async def test_get_attachment_text_rejects_unsupported_types(
    connect: ClientFactory, attachment_message: str
) -> None:
    async with connect() as client:
        message = await call_error(
            client, "get_attachment_text", id=attachment_message, attachment_id="3"
        )

    assert "PDF" in message
    assert "DOCX" in message


async def test_get_attachment_text_reports_unreadable_documents(
    connect: ClientFactory, attachment_message: str
) -> None:
    async with connect() as client:
        message = await call_error(
            client, "get_attachment_text", id=attachment_message, attachment_id="5"
        )

    assert "could not read" in message


@pytest.mark.parametrize("attachment_id", ["1", "6", "garbage"])
async def test_unknown_attachments_are_not_found(
    connect: ClientFactory, attachment_message: str, attachment_id: str
) -> None:
    async with connect() as client:
        message = await call_error(
            client, "get_attachment_text", id=attachment_message, attachment_id=attachment_id
        )

    assert message.endswith("attachment not found")


async def test_attachments_of_unknown_messages_are_not_found(connect: ClientFactory) -> None:
    async with connect() as client:
        attachment_error = await call_error(
            client, "get_attachment_text", id=mid(999), attachment_id="2"
        )
        message_error = await call_error(client, "get_message", id=mid(999))

    assert attachment_error == message_error.replace("get_message", "get_attachment_text")


async def test_oversized_attachments_are_refused(
    connect: ClientFactory, attachment_message: str
) -> None:
    async with connect("--max-attachment-bytes", "10") as client:
        message = await call_error(
            client, "get_attachment_text", id=attachment_message, attachment_id="2"
        )

    assert "too large" in message


async def test_attachments_of_oversized_messages_are_refused(
    connect: ClientFactory, attachment_message: str
) -> None:
    async with connect("--max-message-bytes", "100") as client:
        message = await call_error(
            client, "get_attachment_text", id=attachment_message, attachment_id="2"
        )

    assert "too large" in message


def test_service_extracts_in_an_isolated_process_by_default(mailbox: FakeMailbox) -> None:
    config = make_config()
    service = MailService(MessageIndex(mailbox), config)

    assert service._extract is extract_text  # pyright: ignore[reportPrivateUsage]


# --- save_attachment --------------------------------------------------------------------


async def test_save_attachment_is_absent_without_an_attachment_dir(connect: ClientFactory) -> None:
    async with connect() as client:
        names = {t.name for t in (await client.list_tools()).tools}

    assert "save_attachment" not in names


async def test_save_attachment_writes_to_host_dir_and_returns_agent_path(
    connect: ClientFactory, attachment_message: str, tmp_path: Path
) -> None:
    async with connect(
        "--attachment-dir", str(tmp_path), "--attachment-agent-dir", "/agent/inbox"
    ) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        result = await call(client, "save_attachment", id=attachment_message, attachment_id="3")

    assert tools["save_attachment"].annotations is not None
    assert tools["save_attachment"].annotations.destructive_hint is False
    assert result["path"].startswith("/agent/inbox/")
    assert result["path"].endswith("-3-logo.png")
    assert result["filename"] == "logo.png"
    assert result["content_type"] == "image/png"
    assert result["size"] == 7
    saved = tmp_path / result["path"].rsplit("/", 1)[1]
    assert saved.read_bytes() == b"PNGDATA"


async def test_save_attachment_refuses_unknown_messages_without_writing(
    connect: ClientFactory, tmp_path: Path
) -> None:
    async with connect("--attachment-dir", str(tmp_path)) as client:
        message = await call_error(client, "save_attachment", id=mid(999), attachment_id="1")

    assert "message not found" in message
    assert list(tmp_path.iterdir()) == []


async def test_save_attachment_refuses_oversized_attachments(
    connect: ClientFactory, attachment_message: str, tmp_path: Path
) -> None:
    async with connect("--attachment-dir", str(tmp_path), "--max-attachment-bytes", "5") as client:
        message = await call_error(
            client, "save_attachment", id=attachment_message, attachment_id="3"
        )

    assert "too large" in message
    assert list(tmp_path.iterdir()) == []


def test_service_refuses_to_save_when_not_enabled(mailbox: FakeMailbox) -> None:
    config = make_config()
    service = MailService(MessageIndex(mailbox), config)

    with pytest.raises(ToolFailure, match="not enabled"):
        service.save_attachment(mid(1), "2")


async def test_save_failures_are_reported_safely(
    connect: ClientFactory, attachment_message: str, tmp_path: Path
) -> None:
    async with connect("--attachment-dir", str(tmp_path)) as client:
        tmp_path.chmod(0o500)
        try:
            message = await call_error(
                client, "save_attachment", id=attachment_message, attachment_id="3"
            )
        finally:
            tmp_path.chmod(0o700)

    assert "could not save" in message
    assert str(tmp_path) not in message
