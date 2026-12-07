import time
from email.message import EmailMessage

import pytest

from safe_imap_mcp_server.content import (
    AttachmentInfo,
    Body,
    ParsedMessage,
    html_to_text,
    parse_message,
)


def test_html_to_text_keeps_text_and_block_breaks() -> None:
    text = html_to_text(
        "<html><body><h1>Title</h1><p>First <b>bold</b> para.</p><p>Second</p></body></html>"
    )

    assert text == "Title\n\nFirst bold para.\n\nSecond"


def test_html_to_text_decodes_entities() -> None:
    assert html_to_text("<p>Fish &amp; chips &lt;3 &eacute;</p>") == "Fish & chips <3 é"


@pytest.mark.parametrize(
    "html",
    [
        "<p>Visible</p><script>alert('hi')</script>",
        "<p>Visible</p><style>.x { color: red }</style>",
        "<p>Visible</p><!-- a comment -->",
    ],
)
def test_html_to_text_drops_scripts_styles_and_comments(html: str) -> None:
    assert html_to_text(html) == "Visible"


def test_html_to_text_collapses_whitespace() -> None:
    html = "<p>  lots   of\n\n   space </p>\n\n\n<div>\n\n</div><p>next</p>"

    assert html_to_text(html) == "lots of space\n\nnext"


def test_html_to_text_handles_broken_markup() -> None:
    assert html_to_text("<p>unclosed <b>text <div><span>") == "unclosed text"


@pytest.mark.parametrize("html", ["", "   ", "<!-- only a comment -->"])
def test_html_to_text_of_empty_documents_is_empty(html: str) -> None:
    assert html_to_text(html) == ""


def test_html_to_text_is_fast_on_large_nested_html() -> None:
    # The previous implementation was quadratic in nesting depth: 96 KB took ~15s.
    html = ("<div>" * 200 + "<span>x</span> " * 50 + "</div>" * 200) * 100

    started = time.monotonic()
    text = html_to_text(html)

    assert time.monotonic() - started < 2
    assert text.count("x") == 5000


# --- parse_message ----------------------------------------------------------------------

PDF = b"%PDF-1.4 fake pdf bytes"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def email(**headers: str) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = "test"
    for name, value in headers.items():
        message[name] = value
    return message


def parse(
    message: EmailMessage, max_body_chars: int = 10_000, body_format: str = "text"
) -> ParsedMessage:
    return parse_message(
        message.as_bytes(),
        max_body_chars=max_body_chars,
        body_format=body_format,  # type: ignore[arg-type]
    )


def test_plain_text_body() -> None:
    message = email()
    message.set_content("Hello there.\n")

    parsed = parse(message)

    assert parsed.body == Body(format="text", content="Hello there.", truncated=False)
    assert parsed.attachments == []


def test_alternative_prefers_plain_text() -> None:
    message = email()
    message.set_content("plain version")
    message.add_alternative("<p>html version</p>", subtype="html")

    assert parse(message).body == Body("text", "plain version", False)


def test_html_only_is_converted_to_text() -> None:
    message = email()
    message.set_content("<p>Hi <b>you</b></p>", subtype="html")

    assert parse(message).body == Body("text", "Hi you", False)


def test_raw_html_format_returns_the_html_part() -> None:
    message = email()
    message.set_content("plain version")
    message.add_alternative("<p>html version</p>", subtype="html")

    body = parse(message, body_format="html").body

    assert body is not None
    assert body.format == "html"
    assert "<p>html version</p>" in body.content


def test_raw_html_format_falls_back_to_text_without_an_html_part() -> None:
    message = email()
    message.set_content("only plain")

    assert parse(message, body_format="html").body == Body("text", "only plain", False)


@pytest.mark.parametrize(
    ("charset", "cte"), [("iso-8859-1", "quoted-printable"), ("utf-8", "base64")]
)
def test_body_charsets_and_transfer_encodings(charset: str, cte: str) -> None:
    message = email()
    message.set_content("Café crème", charset=charset, cte=cte)

    assert parse(message).body == Body("text", "Café crème", False)


def test_unknown_charset_does_not_raise() -> None:
    raw = (
        b"Subject: x\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=x-made-up\r\n\r\nhello\xff"
    )

    parsed = parse_message(raw, max_body_chars=100)

    assert parsed.body is not None
    assert parsed.body.content.startswith("hello")


def test_body_is_truncated() -> None:
    message = email()
    message.set_content("x" * 50)

    assert parse(message, max_body_chars=10).body == Body("text", "x" * 10, True)


def test_attachments_are_listed_with_imap_part_numbers() -> None:
    message = email()
    message.set_content("see attached")
    message.add_alternative("<p>see attached</p>", subtype="html")
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="invoice.pdf")
    message.add_attachment(b"PNGDATA", maintype="image", subtype="png", filename="logo.png")

    parsed = parse(message)

    assert parsed.body == Body("text", "see attached", False)
    assert parsed.attachments == [
        AttachmentInfo("2", "invoice.pdf", "application/pdf", len(PDF), True),
        AttachmentInfo("3", "logo.png", "image/png", 7, False),
    ]


def test_text_attachments_are_not_used_as_the_body() -> None:
    message = email()
    message.set_content("the real body")
    message.add_attachment("a,b\n1,2\n", subtype="csv", filename="data.csv")

    parsed = parse(message)

    assert parsed.body == Body("text", "the real body", False)
    assert parsed.attachments == [AttachmentInfo("2", "data.csv", "text/csv", 8, True)]


def test_extractable_types_include_office_documents_and_extension_fallback() -> None:
    message = email()
    message.set_content("body")
    message.add_attachment(
        b"PK..", maintype="application", subtype=DOCX.split("/")[1], filename="a.docx"
    )
    message.add_attachment(
        b"%PDF", maintype="application", subtype="octet-stream", filename="b.PDF"
    )
    message.add_attachment(b"MZ", maintype="application", subtype="octet-stream", filename="c.exe")

    extractable = [a.text_extractable for a in parse(message).attachments]

    assert extractable == [True, True, False]


def test_encoded_filenames_are_decoded() -> None:
    message = email()
    message.set_content("body")
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="réçu 2026.pdf")

    assert parse(message).attachments[0].filename == "réçu 2026.pdf"


def test_filename_control_characters_are_removed() -> None:
    message = email()
    message.set_content("body")
    message.add_attachment(
        PDF, maintype="application", subtype="pdf", filename="a\x00b\x1b[31m.pdf"
    )

    assert parse(message).attachments[0].filename == "ab[31m.pdf"


def test_attached_emails_are_not_descended_into() -> None:
    inner = email()
    inner.set_content("inner body")
    inner.add_attachment(PDF, maintype="application", subtype="pdf", filename="inner.pdf")
    message = email()
    message.set_content("outer body")
    message.add_attachment(inner)

    parsed = parse(message)

    assert parsed.body == Body("text", "outer body", False)
    assert [(a.attachment_id, a.content_type) for a in parsed.attachments] == [
        ("2", "message/rfc822")
    ]


def test_single_part_non_text_message_is_an_attachment() -> None:
    message = email()
    message.set_content(PDF, maintype="application", subtype="pdf", filename="only.pdf")

    parsed = parse(message)

    assert parsed.body is None
    assert parsed.attachments == [
        AttachmentInfo("1", "only.pdf", "application/pdf", len(PDF), True)
    ]


def test_attachment_without_filename_gets_none() -> None:
    message = email()
    message.set_content("body")
    message.add_attachment(b"data", maintype="application", subtype="octet-stream")

    assert parse(message).attachments[0].filename is None


def test_malformed_mime_does_not_raise() -> None:
    raw = (
        b"Subject: x\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed\r\n\r\n--nobound\r\nhello\r\n"
    )

    parsed = parse_message(raw, max_body_chars=100)

    assert parsed.attachments == []


def test_html_to_text_turns_br_into_line_breaks() -> None:
    assert html_to_text("<p>one<br>two<br/>three</p>") == "one\ntwo\nthree"


def test_second_inline_text_part_is_listed_as_an_attachment() -> None:
    raw = (
        b"Subject: x\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
        b"--B\r\nContent-Type: text/plain\r\n\r\nfirst\r\n"
        b"--B\r\nContent-Type: text/plain\r\n\r\nsecond\r\n--B--\r\n"
    )

    parsed = parse_message(raw, max_body_chars=100)

    assert parsed.body == Body("text", "first", False)
    assert [(a.attachment_id, a.content_type) for a in parsed.attachments] == [("2", "text/plain")]


def test_malformed_attached_email_does_not_raise() -> None:
    raw = (
        b"Subject: x\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
        b"--B\r\nContent-Type: text/plain\r\n\r\nbody\r\n"
        b"--B\r\nContent-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        b"!!!not base64!!!\r\n--B--\r\n"
    )

    parsed = parse_message(raw, max_body_chars=100)

    assert parsed.body == Body("text", "body", False)
    assert [a.content_type for a in parsed.attachments] == ["message/rfc822"]


def test_decoded_payload_of_message_part_with_unparsed_payload() -> None:
    from email.message import Message

    from safe_imap_mcp_server.content import decoded_payload

    part = Message()
    part["Content-Type"] = "message/rfc822"
    part.set_payload("raw text")

    assert decoded_payload(part) == b"raw text"


# --- find_attachment --------------------------------------------------------------------


def message_with_attachments() -> bytes:
    message = email()
    message.set_content("body text")
    message.add_alternative("<p>body</p>", subtype="html")
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="inv.pdf")
    message.add_attachment("Café", subtype="plain", charset="iso-8859-1", filename="note.txt")
    return message.as_bytes()


def test_find_attachment_returns_decoded_bytes_and_metadata() -> None:
    from safe_imap_mcp_server.content import find_attachment

    found = find_attachment(message_with_attachments(), "2")

    assert found is not None
    assert found.info == AttachmentInfo("2", "inv.pdf", "application/pdf", len(PDF), True)
    assert found.data == PDF


def test_find_attachment_reports_the_text_charset() -> None:
    from safe_imap_mcp_server.content import find_attachment

    found = find_attachment(message_with_attachments(), "3")

    assert found is not None
    assert found.charset == "iso-8859-1"
    assert found.data.decode("iso-8859-1").strip() == "Café"


@pytest.mark.parametrize(
    "attachment_id", ["1", "1.1", "1.2", "4", "0", "", "2.1", "../2", "2 ", "x"]
)
def test_find_attachment_only_returns_listed_attachments(attachment_id: str) -> None:
    from safe_imap_mcp_server.content import find_attachment

    assert find_attachment(message_with_attachments(), attachment_id) is None
