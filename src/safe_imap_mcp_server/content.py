"""Turn raw messages into agent-facing content: body text and attachment metadata.

Pure functions, no I/O. Email content is untrusted.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from email import message_from_bytes
from email.message import Message
from email.policy import compat32
from pathlib import PurePosixPath
from typing import Literal, cast

import html_text

from safe_imap_mcp_server.headers import decode_subject

type BodyFormat = Literal["text", "html"]

EXTRACTABLE_TYPES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "text/html",
        "text/plain",
        "text/csv",
        "text/markdown",
        "application/json",
    }
)
EXTRACTABLE_EXTENSIONS = frozenset(
    {".pdf", ".docx", ".xlsx", ".html", ".htm", ".txt", ".csv", ".md", ".markdown", ".json"}
)


@dataclass(frozen=True)
class Body:
    format: BodyFormat
    content: str
    truncated: bool


@dataclass(frozen=True)
class AttachmentInfo:
    attachment_id: str
    filename: str | None
    content_type: str
    size: int
    text_extractable: bool


@dataclass(frozen=True)
class ParsedMessage:
    body: Body | None
    attachments: list[AttachmentInfo]


def html_to_text(html: str) -> str:
    """Readable text from HTML, without scripts, styles or comments."""
    return html_text.extract_text(html)  # pyright: ignore[reportUnknownMemberType]


# --- MIME -----------------------------------------------------------------------------


@dataclass(frozen=True)
class FoundAttachment:
    info: AttachmentInfo
    data: bytes
    """Decoded content (transfer encoding removed)."""
    charset: str | None


@dataclass(frozen=True)
class _Classified:
    plain: Message | None
    html: Message | None
    attachments: list[tuple[str, Message]]


def _classify(raw: bytes) -> _Classified:
    message = message_from_bytes(raw, policy=compat32)
    plain: Message | None = None
    html: Message | None = None
    attachments: list[tuple[str, Message]] = []
    for part_id, part in leaf_parts(message):
        content_type = part.get_content_type()
        if part.get_content_maintype() == "multipart":
            continue  # a malformed multipart with no parseable children
        if _is_body_candidate(part):
            if content_type == "text/plain" and plain is None:
                plain = part
                continue
            if content_type == "text/html" and html is None:
                html = part
                continue
        attachments.append((part_id, part))
    return _Classified(plain, html, attachments)


def parse_message(
    raw: bytes, *, max_body_chars: int, body_format: BodyFormat = "text"
) -> ParsedMessage:
    """Select the body and list attachments. Never raises on malformed MIME."""
    classified = _classify(raw)
    return ParsedMessage(
        _select_body(classified.plain, classified.html, body_format, max_body_chars),
        [_attachment_info(part_id, part) for part_id, part in classified.attachments],
    )


def find_attachment(raw: bytes, attachment_id: str) -> FoundAttachment | None:
    """An attachment listed by ``parse_message``, by ID. Body parts are not returned."""
    for part_id, part in _classify(raw).attachments:
        if part_id == attachment_id:
            return FoundAttachment(
                _attachment_info(part_id, part), decoded_payload(part), part.get_content_charset()
            )
    return None


def leaf_parts(message: Message) -> Iterator[tuple[str, Message]]:
    """Leaf MIME parts with IMAP part numbers ("1", "2.1", ...). Attached emails are leaves."""

    def walk(part: Message, number: str) -> Iterator[tuple[str, Message]]:
        payload = part.get_payload()
        if part.get_content_maintype() == "multipart" and isinstance(payload, list):
            children = cast(list[Message], payload)
            for index, child in enumerate(children, start=1):
                yield from walk(child, f"{number}.{index}" if number else str(index))
        else:
            yield number or "1", part

    return walk(message, "")


def _is_body_candidate(part: Message) -> bool:
    disposition = (part.get_content_disposition() or "").lower()
    return (
        part.get_content_type() in ("text/plain", "text/html")
        and disposition != "attachment"
        and part.get_filename() is None
    )


def _select_body(
    plain: Message | None, html: Message | None, body_format: BodyFormat, max_chars: int
) -> Body | None:
    if body_format == "html" and html is not None:
        return _truncate("html", _decode_text(html), max_chars)
    if plain is not None:
        return _truncate("text", _decode_text(plain).strip(), max_chars)
    if html is not None:
        return _truncate("text", html_to_text(_decode_text(html)), max_chars)
    return None


def _truncate(body_format: BodyFormat, content: str, max_chars: int) -> Body:
    return Body(body_format, content[:max_chars], len(content) > max_chars)


def decoded_payload(part: Message) -> bytes:
    """The part's content with its transfer encoding removed."""
    if part.get_content_maintype() == "message":
        inner = part.get_payload()
        if isinstance(inner, list) and inner and isinstance(inner[0], Message):
            return cast(Message, inner[0]).as_bytes()
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""


def _decode_text(part: Message) -> str:
    data = decoded_payload(part)
    charset = part.get_content_charset() or "utf-8"
    try:
        return data.decode(charset, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def _attachment_info(part_id: str, part: Message) -> AttachmentInfo:
    filename = attachment_filename(part)
    content_type = part.get_content_type()
    return AttachmentInfo(
        attachment_id=part_id,
        filename=filename,
        content_type=content_type,
        size=len(decoded_payload(part)),
        text_extractable=is_text_extractable(content_type, filename),
    )


def attachment_filename(part: Message) -> str | None:
    """The decoded filename with control characters removed, or None."""
    raw = part.get_filename()
    if raw is None:
        return None
    name = "".join(c for c in decode_subject(str(raw)) if c.isprintable())
    return name or None


def is_text_extractable(content_type: str, filename: str | None) -> bool:
    if content_type in EXTRACTABLE_TYPES:
        return True
    extension = PurePosixPath(filename).suffix.lower() if filename else ""
    return extension in EXTRACTABLE_EXTENSIONS
