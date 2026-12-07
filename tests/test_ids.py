import pytest

from safe_imap_mcp_server.ids import Kind, Ref
from tests.helpers import encode_raw


@pytest.mark.parametrize("kind", ["m", "p", "c"])
def test_refs_round_trip(kind: Kind) -> None:
    ref = Ref(kind, uidvalidity=123, uid=45)

    assert Ref.decode(kind, ref.encode()) == ref


def test_encoded_refs_are_url_safe_strings() -> None:
    encoded = Ref("m", 2**32 - 1, 2**32 - 1).encode()

    assert encoded.isascii()
    assert not set(encoded) & set("+/=")


def test_a_ref_only_decodes_as_its_own_kind() -> None:
    message_id = Ref("m", 1, 2).encode()

    assert Ref.decode("p", message_id) is None
    assert Ref.decode("c", message_id) is None


def test_only_cursors_may_point_at_uid_zero() -> None:
    assert Ref.decode("c", Ref("c", 1, 0).encode()) == Ref("c", 1, 0)
    assert Ref.decode("m", Ref("m", 1, 0).encode()) is None
    assert Ref.decode("p", Ref("p", 1, 0).encode()) is None


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not base64 at all!!",
        "AAAA",
        encode_raw("just a string"),
        encode_raw({"m": 1}),
        encode_raw(["m", 1]),
        encode_raw(["m", 1, 2, 3]),
        encode_raw(["INBOX", 1, 2]),
        encode_raw(["m", "1", 2]),
        encode_raw(["m", 1, -2]),
        encode_raw(["m", 0, 2]),
        encode_raw(["m", 1, True]),
        encode_raw(["m", 1, 2**40]),
        "A" * 5000,
    ],
)
def test_decode_rejects_malformed_tokens(value: str) -> None:
    assert Ref.decode("m", value) is None
