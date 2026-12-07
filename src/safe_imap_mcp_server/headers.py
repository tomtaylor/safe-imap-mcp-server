"""Header parsing helpers.

Headers are parsed with the lenient ``compat32`` policy so malformed input
never raises; values are returned as raw strings and decoded explicitly.
"""

import re
from email.header import decode_header
from email.message import Message
from email.parser import HeaderParser
from email.policy import compat32

_FOLDING_WHITESPACE = re.compile(r"\s+")


def parse_headers(raw: bytes) -> Message:
    # Decode up front so raw UTF-8 headers (RFC 6532) become plain strings rather
    # than surrogate-escaped Header objects. Invalid bytes become U+FFFD.
    return HeaderParser(policy=compat32).parsestr(raw.decode("utf-8", errors="replace"))


def _unfold(value: str) -> str:
    return _FOLDING_WHITESPACE.sub(" ", value).strip()


def all_values(message: Message, name: str) -> list[str]:
    """Every value of a header, in order from top to bottom, unfolded."""
    return [_unfold(str(value)) for value in message.get_all(name, [])]


def topmost(message: Message, name: str) -> str | None:
    """The first (topmost) value of a header, which is the one added last in transit."""
    values = all_values(message, name)
    return values[0] if values else None


def decode_subject(raw: str) -> str:
    """Decode RFC 2047 encoded-words, never raising on bad input."""
    try:
        parts = decode_header(raw)
    except Exception:
        return _unfold(raw)
    decoded: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, str):
            decoded.append(chunk)
            continue
        try:
            decoded.append(chunk.decode(charset or "ascii", errors="replace"))
        except LookupError:
            decoded.append(chunk.decode("ascii", errors="replace"))
    return _unfold("".join(decoded))
