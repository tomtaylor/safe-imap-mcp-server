"""Serve a FakeMailbox over real stdio, for the end-to-end transport test.

Run as ``python -m tests.stdio_harness``. Uses the production server wiring
and the isolated (spawned) attachment extractor.
"""

from email.message import EmailMessage

from safe_imap_mcp_server.config import load_config
from safe_imap_mcp_server.server import run_server
from tests.documents import make_pdf
from tests.fake_mailbox import FakeMailbox


def build_mailbox() -> FakeMailbox:
    message = EmailMessage()
    message["Subject"] = "stdio invoice"
    message.set_content("see attached")
    message.add_attachment(
        make_pdf("Paid over stdio"), maintype="application", subtype="pdf", filename="i.pdf"
    )
    mailbox = FakeMailbox()
    mailbox.add_message(message.as_bytes())
    return mailbox


def main() -> None:
    config = load_config(
        ["--host", "unused", "--username", "unused", "--folder", "Agent"],
        {"SAFE_IMAP_PASSWORD": "unused"},
    )
    mailbox = build_mailbox()
    run_server(config, connect=lambda _config: mailbox)


if __name__ == "__main__":
    main()
