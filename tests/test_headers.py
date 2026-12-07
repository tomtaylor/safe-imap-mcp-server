import pytest

from safe_imap_mcp_server.headers import decode_subject, parse_headers, topmost
from tests.helpers import headers


def test_parse_headers_reads_a_raw_header_block() -> None:
    parsed = parse_headers(b"Subject: Hello\r\nFrom: a@example.com\r\n\r\n")

    assert parsed["Subject"] == "Hello"


def test_topmost_returns_the_first_occurrence() -> None:
    parsed = headers("Subject: first", "Received: from somewhere", "Subject: second")

    assert topmost(parsed, "Subject") == "first"


def test_topmost_is_case_insensitive_on_header_name() -> None:
    parsed = headers("reply-to: someone@example.com")

    assert topmost(parsed, "Reply-To") == "someone@example.com"


def test_topmost_returns_none_when_absent() -> None:
    assert topmost(headers("Subject: hi"), "Reply-To") is None


def test_topmost_unfolds_folded_values() -> None:
    parsed = headers("X-Long: first", "\tsecond")

    assert topmost(parsed, "X-Long") == "first second"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Plain subject", "Plain subject"),
        ("=?utf-8?q?Caf=C3=A9_report?=", "Café report"),
        ("=?utf-8?b?W2FnZW50XSBoZWxsbw==?=", "[agent] hello"),
        ("=?utf-8?q?part_one?= =?utf-8?q?_part_two?=", "part one part two"),
        ("Mixed =?utf-8?q?enc=C3=B6ded?= words", "Mixed encöded words"),
    ],
)
def test_decode_subject(raw: str, expected: str) -> None:
    assert decode_subject(raw) == expected


def test_decode_subject_never_raises_on_bad_encoding() -> None:
    assert isinstance(decode_subject("=?bogus-charset?q?abc?="), str)
    assert isinstance(decode_subject("=?utf-8?b?not-base64!!?="), str)


def test_raw_utf8_header_values_are_decoded_to_text() -> None:
    parsed = parse_headers("Subject: Café 📬\r\n\r\n".encode())

    assert topmost(parsed, "Subject") == "Café 📬"


def test_invalid_8bit_header_bytes_do_not_raise() -> None:
    parsed = parse_headers(b"Subject: caf\xe9\r\n\r\n")

    value = topmost(parsed, "Subject")
    assert value is not None
    assert value.startswith("caf")
