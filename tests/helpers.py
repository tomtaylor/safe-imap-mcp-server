"""Shared test helpers."""

import base64
import json
from email.message import Message

from safe_imap_mcp_server.headers import parse_headers


def headers(*lines: str) -> Message:
    """Build a parsed header block from individual header lines."""
    return parse_headers(("\r\n".join(lines) + "\r\n\r\n").encode())


def encode_raw(payload: object) -> str:
    """Encode any JSON payload the way tokens are encoded, to forge malformed tokens."""
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
