"""Opaque, URL-safe tokens: message IDs, page tokens and cursors.

Each token is ``[kind, uidvalidity, uid]`` in the configured folder. There is no
folder name in a token, so a token can never refer to another folder. Tokens are
not secret and not signed: anything decoded from one is untrusted input.
"""

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Literal, cast

MAX_TOKEN_LENGTH = 4096
MAX_UID = 2**32 - 1  # IMAP UIDs and UIDVALIDITY are 32-bit unsigned (RFC 3501)

type Kind = Literal["m", "p", "c"]
"""m: a message ID; p: a page token (resume below uid); c: a cursor (last uid seen)."""


def _is_uid(value: object, *, allow_zero: bool = False) -> bool:
    """A valid 32-bit IMAP UID or UIDVALIDITY (bools excluded)."""
    return type(value) is int and (0 if allow_zero else 1) <= value <= MAX_UID


@dataclass(frozen=True)
class Ref:
    kind: Kind
    uidvalidity: int
    uid: int

    def encode(self) -> str:
        raw = json.dumps([self.kind, self.uidvalidity, self.uid], separators=(",", ":"))
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, kind: Kind, token: str) -> "Ref | None":
        """Decode a token of the given kind, returning None for anything malformed."""
        if not token or len(token) > MAX_TOKEN_LENGTH:
            return None
        try:
            payload: object = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(payload, list):
            return None
        items = cast(list[object], payload)
        if len(items) != 3 or items[0] != kind:
            return None
        _, uidvalidity, uid = items
        # A cursor may point at uid 0: "nothing seen yet" in an empty folder.
        if not _is_uid(uidvalidity) or not _is_uid(uid, allow_zero=kind == "c"):
            return None
        return cls(kind, cast(int, uidvalidity), cast(int, uid))
