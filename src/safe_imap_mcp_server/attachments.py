"""Save attachments into the configured directory, safely.

Attacker-controlled filenames never become paths directly. Saved names are
``<hash of message id>-<part>-<sanitised filename>``. Files are written to a
private temp file and hard-linked into place, so a final name never holds a
partial file and never overwrites anything.
"""

import hashlib
import os
import re
import secrets
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path

MAX_NAME_LENGTH = 100
_DISALLOWED = re.compile(r"[^A-Za-z0-9._-]+")
_EXTENSION = re.compile(r"[A-Za-z0-9]{1,10}")
_PART_ID = re.compile(r"[0-9]+(?:\.[0-9]+)*")


class SaveError(Exception):
    """The attachment could not be saved. The message is safe to show the agent."""


@dataclass(frozen=True)
class SavedFile:
    name: str
    host_path: Path
    agent_path: str
    size: int


def _clean(text: str) -> str:
    ascii_text = text.encode("ascii", errors="ignore").decode()
    return _DISALLOWED.sub("_", ascii_text).strip("._-")


def safe_filename(raw: str | None) -> str:
    """A filesystem-safe ASCII name derived from an untrusted filename."""
    if not raw:
        return "attachment"
    text = unicodedata.normalize("NFKD", raw).replace("\\", "/")
    stem_raw, dot, extension_raw = text.rpartition(".")
    extension = extension_raw.encode("ascii", errors="ignore").decode() if dot else ""
    if not _EXTENSION.fullmatch(extension):
        stem_raw, extension = text, ""
    elif not stem_raw.strip("./"):
        stem_raw, extension = extension, ""  # a dotfile such as ".hidden"
    stem = _clean(stem_raw) or "attachment"
    suffix = f".{extension}" if extension else ""
    return stem[: MAX_NAME_LENGTH - len(suffix)] + suffix


def save_attachment(
    data: bytes,
    *,
    message_id: str,
    attachment_id: str,
    filename: str | None,
    host_dir: Path,
    agent_dir: Path,
) -> SavedFile:
    if not _PART_ID.fullmatch(attachment_id):
        raise SaveError("invalid attachment id")
    digest = hashlib.sha256(message_id.encode()).hexdigest()[:12]
    name = f"{digest}-{attachment_id}-{safe_filename(filename)}"
    final = host_dir / name

    def result(size: int) -> SavedFile:
        return SavedFile(name, final, str(agent_dir / name), size)

    existing = _existing_size(final)
    if existing is not None:
        return result(existing)

    temporary = host_dir / f".{name}.{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, final)
        except FileExistsError:
            existing = _existing_size(final)
            if existing is None:  # pragma: no cover - vanished again mid-race
                raise SaveError("could not save the attachment") from None
            return result(existing)
    except OSError as exc:
        raise SaveError("could not save the attachment") from exc
    finally:
        temporary.unlink(missing_ok=True)
    return result(len(data))


def _existing_size(path: Path) -> int | None:
    """Size of an existing regular file at ``path``; refuses anything else (e.g. symlinks)."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise SaveError("could not save the attachment: the target name is in use")
    return info.st_size
