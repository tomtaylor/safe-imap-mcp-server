"""Every tool, through the production wiring, against a real IMAP server (GreenMail).

    docker run --rm -p 3143:3143 greenmail/standalone:2.1.2
    SAFE_IMAP_TEST_HOST=localhost uv run pytest -m integration

GreenMail's TLS certificate is self-signed, so this connects over plain IMAP;
TLS setup is covered by the adapter's unit tests. Each run logs in as a fresh
user (GreenMail creates users on demand), so runs never see each other's mail.
"""

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from safe_imap_mcp_server.config import Config, load_config
from safe_imap_mcp_server.ids import Ref
from safe_imap_mcp_server.imap_adapter import ImapClientMailbox
from safe_imap_mcp_server.server import run_server
from tests.documents import make_pdf

pytestmark = pytest.mark.integration

WHEN = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def message(*headers: str, body: str = "hello", pdf: bytes | None = None) -> bytes:
    msg = EmailMessage()
    for header in headers:
        name, value = header.split(": ", 1)
        msg[name] = value
    msg.set_content(body)
    if pdf is not None:
        msg.add_attachment(pdf, maintype="application", subtype="pdf", filename="invoice.pdf")
    return msg.as_bytes()


INVOICE = message(
    "From: Billing <billing@shop.example>",
    "Subject: Your invoice",
    body="Invoice attached.",
    pdf=make_pdf("Total due 42.00"),
)
ALERT = message("From: Alerts <alerts@vendor.com>", "Subject: Build failed")
# Mail outside the folder, including some that would have matched the old header rules.
SECRET = message("From: friend@elsewhere.example", "Subject: SECRET personal mail")
SECRET_LOOKALIKE = message(
    "Delivered-To: me+agent@example.com",
    "Authentication-Results: mx.example.com; dmarc=pass header.from=vendor.com",
    "From: Alerts <alerts@vendor.com>",
    "Subject: SECRET lookalike in INBOX",
)


class Imap:
    """A writable connection used only to seed mail and inspect flags."""

    def __init__(self, host: str, port: int, username: str) -> None:
        from imapclient import IMAPClient  # pyright: ignore[reportMissingTypeStubs]

        self.host, self.port, self.username = host, port, username
        self.client: Any = IMAPClient(host, port=port, ssl=False)
        self.client.login(username, "pw")

    def append(self, folder: str, raw: bytes) -> None:
        self.client.append(folder, raw, flags=(), msg_time=WHEN)

    def snapshot(self, folders: list[str]) -> dict[str, dict[int, tuple[bytes, ...]]]:
        state: dict[str, dict[int, tuple[bytes, ...]]] = {}
        for folder in folders:
            self.client.select_folder(folder, readonly=True)
            uids = self.client.search(["ALL"])
            # \Recent is a session flag the server clears whenever any session opens the
            # folder (including this one); clients can't set or clear it themselves.
            state[folder] = {
                uid: tuple(sorted(f for f in flags if f != b"\\Recent"))
                for uid, flags in self.client.get_flags(uids).items()
            }
        return state

    def uid_of(self, folder: str, subject: str) -> tuple[int, int]:
        status = self.client.select_folder(folder, readonly=True)
        (uid,) = self.client.search(["SUBJECT", subject])
        return int(status[b"UIDVALIDITY"]), uid


@pytest.fixture
def imap() -> Iterator[Imap]:
    host = os.environ.get("SAFE_IMAP_TEST_HOST")
    if not host:
        pytest.skip("set SAFE_IMAP_TEST_HOST to run against a real IMAP server")
    port = int(os.environ.get("SAFE_IMAP_TEST_PORT", "3143"))
    seeder = Imap(host, port, f"sweep-{uuid.uuid4().hex[:10]}@localhost")
    yield seeder
    seeder.client.logout()


def plain_connect(imap: Imap) -> ImapClientMailbox:
    from imapclient import IMAPClient  # pyright: ignore[reportMissingTypeStubs]

    client: Any = IMAPClient(imap.host, port=imap.port, ssl=False)
    client.login(imap.username, "pw")
    client.normalise_times = False
    return ImapClientMailbox(client, "Agent")


def start(imap: Imap, tmp_path: Path) -> MCPServer:
    config = load_config(
        [
            *("--host", imap.host, "--username", imap.username, "--folder", "Agent"),
            *("--attachment-dir", str(tmp_path), "--attachment-agent-dir", "/agent/files"),
            "--allow-raw-html",
        ],
        {"SAFE_IMAP_PASSWORD": "pw"},
    )
    served: list[MCPServer] = []

    def connect(_config: Config) -> ImapClientMailbox:
        return plain_connect(imap)

    run_server(config, connect=connect, serve=served.append)
    return served[0]


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


async def call_error(client: Client, tool: str, **arguments: Any) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return str(result.content[0].text)  # type: ignore[union-attr]


async def test_every_tool_against_a_real_server(imap: Imap, tmp_path: Path) -> None:
    imap.client.create_folder("Agent")
    imap.client.create_folder("Other")
    for raw in (INVOICE, ALERT):
        imap.append("Agent", raw)
    for raw in (SECRET, SECRET_LOOKALIKE):
        imap.append("INBOX", raw)
    imap.append("Other", SECRET)
    folders = ["INBOX", "Agent", "Other"]
    before = imap.snapshot(folders)

    async with Client(start(imap, tmp_path)) as client:
        listed = await call(client, "list_messages")
        assert sorted(m["subject"] for m in listed["messages"]) == ["Build failed", "Your invoice"]
        by_subject = {m["subject"]: m for m in listed["messages"]}
        invoice = by_subject["Your invoice"]

        searched = await call(client, "search_messages", text="invoice")
        assert [m["subject"] for m in searched["messages"]] == ["Your invoice"]
        by_sender = await call(client, "search_messages", sender="vendor.com")
        assert [m["subject"] for m in by_sender["messages"]] == ["Build failed"]
        assert (await call(client, "search_messages", text="SECRET"))["messages"] == []
        assert (await call(client, "search_messages", subject="SECRET"))["messages"] == []

        detail = await call(client, "get_message", id=invoice["id"])
        assert detail["body"]["content"].strip() == "Invoice attached."
        (attachment,) = detail["attachments"]
        text = await call(
            client,
            "get_attachment_text",
            id=invoice["id"],
            attachment_id=attachment["attachment_id"],
        )
        assert text["text"] == "Total due 42.00"
        saved = await call(
            client, "save_attachment", id=invoice["id"], attachment_id=attachment["attachment_id"]
        )
        assert saved["path"].startswith("/agent/files/")
        assert (tmp_path / Path(saved["path"]).name).read_bytes().startswith(b"%PDF")

        # IDs built from another folder's UIDVALIDITY and UID can only ever name a message
        # in Agent (servers may reuse UIDVALIDITY across folders), never the other message.
        for folder in ("INBOX", "Other"):
            uidvalidity, uid = imap.uid_of(folder, "SECRET personal")
            forged = await client.call_tool(
                "get_message", {"id": Ref("m", uidvalidity, uid).encode()}
            )
            assert "SECRET" not in str(forged.content)
            if not forged.is_error:
                assert forged.structured_content is not None
                assert forged.structured_content["subject"] in by_subject

        cursor = (await call(client, "check_new_messages"))["cursor"]
        imap.append("Agent", message("Subject: Fresh arrival"))
        imap.append("INBOX", message("Subject: SECRET fresh in INBOX"))
        new = await call(client, "check_new_messages", cursor=cursor)
        assert [m["subject"] for m in new["messages"]] == ["Fresh arrival"]

    after = imap.snapshot(folders)
    assert {f: {u: v for u, v in m.items() if u in before[f]} for f, m in after.items()} == before
    assert not any(b"\\Seen" in flags for msgs in after.values() for flags in msgs.values())
    assert [len(after[f]) for f in folders] == [3, 3, 1]  # nothing moved or deleted
