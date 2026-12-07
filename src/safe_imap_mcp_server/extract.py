"""Extract text from attachments.

Documents are attacker-controlled, so ``extract_text`` runs the parsers in a
separate process with a hard timeout, and zipped Office formats are checked
for decompression bombs before parsing.
"""

import csv
import io
import multiprocessing
import os
import sys
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import PurePosixPath
from typing import Literal

from charset_normalizer import from_bytes

from safe_imap_mcp_server.content import html_to_text

type Kind = Literal["pdf", "docx", "xlsx", "html", "text"]

DEFAULT_TIMEOUT = 30.0
SUPPORTED_DESCRIPTION = "PDF, DOCX, XLSX, HTML, plain text, CSV, Markdown and JSON"
DEFAULT_MAX_UNCOMPRESSED = 100 * 1024 * 1024
MAX_ZIP_ENTRIES = 10_000

_BY_TYPE: dict[str, Kind] = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "text/html": "html",
    "text/plain": "text",
    "text/csv": "text",
    "text/markdown": "text",
    "application/json": "text",
}
_BY_EXTENSION: dict[str, Kind] = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".html": "html",
    ".htm": "html",
    ".txt": "text",
    ".csv": "text",
    ".md": "text",
    ".markdown": "text",
    ".json": "text",
}


class ExtractionError(Exception):
    """Text could not be extracted. The message is safe to show the agent."""


@dataclass(frozen=True)
class ExtractedText:
    text: str
    truncated: bool


def kind_of(content_type: str, filename: str | None) -> Kind | None:
    if content_type in _BY_TYPE:
        return _BY_TYPE[content_type]
    extension = PurePosixPath(filename).suffix.lower() if filename else ""
    return _BY_EXTENSION.get(extension)


def extract_text(
    data: bytes,
    *,
    content_type: str,
    filename: str | None,
    charset: str | None,
    max_chars: int,
    max_uncompressed: int = DEFAULT_MAX_UNCOMPRESSED,
    timeout: float = DEFAULT_TIMEOUT,
) -> ExtractedText:
    """Extract text in a separate process that is killed if it exceeds ``timeout``."""
    return run_isolated(
        extract_text_inline,
        {
            "data": data,
            "content_type": content_type,
            "filename": filename,
            "charset": charset,
            "max_chars": max_chars,
            "max_uncompressed": max_uncompressed,
        },
        timeout=timeout,
    )


def run_isolated[T](func: Callable[..., T], kwargs: Mapping[str, object], *, timeout: float) -> T:
    """Run ``func(**kwargs)`` in a fresh process; raise ExtractionError on failure or timeout."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    worker = context.Process(target=_worker, args=(sender, func, dict(kwargs)), daemon=True)
    worker.start()
    sender.close()
    try:
        if not receiver.poll(timeout):
            raise ExtractionError("text extraction timed out")
        try:
            ok, payload = receiver.recv()
        except EOFError:
            raise ExtractionError("text extraction failed") from None
    finally:
        if worker.is_alive():
            worker.kill()
        worker.join(timeout=5)
        receiver.close()
    if ok:
        return payload
    raise ExtractionError(payload)


def _worker(  # pragma: no cover - runs in the child process; see tests/test_isolation.py
    sender: Connection, func: Callable[..., object], kwargs: dict[str, object]
) -> None:
    # The parent's stdout carries the MCP protocol: send anything a parser prints
    # to stderr instead, at the file-descriptor level.
    sys.stdout.flush()
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    try:
        result: tuple[bool, object] = (True, func(**kwargs))
    except ExtractionError as exc:
        result = (False, str(exc))
    except Exception:
        result = (False, "text extraction failed")
    sender.send(result)
    sender.close()


def extract_text_inline(
    data: bytes,
    *,
    content_type: str,
    filename: str | None,
    charset: str | None,
    max_chars: int,
    max_uncompressed: int = DEFAULT_MAX_UNCOMPRESSED,
) -> ExtractedText:
    """Extract text in this process. Prefer ``extract_text``, which isolates the parsers."""
    kind = kind_of(content_type, filename)
    if kind is None:
        raise ExtractionError(
            f"cannot extract text from this type; supported: {SUPPORTED_DESCRIPTION}"
        )
    try:
        match kind:
            case "text":
                text = _decode(data, charset)
            case "html":
                text = html_to_text(_decode(data, charset))
            case "pdf":
                text = _pdf(data, max_chars)
            case "docx":
                _check_zip(data, max_uncompressed)
                text = _docx(data)
            case "xlsx":
                _check_zip(data, max_uncompressed)
                text = _xlsx(data, max_chars)
    except ExtractionError:
        raise
    except Exception as exc:
        raise ExtractionError(f"could not read this {kind.upper()} file") from exc
    return ExtractedText(text[:max_chars], len(text) > max_chars)


def _decode(data: bytes, charset: str | None) -> str:
    if charset:
        try:
            return data.decode(charset, errors="replace")
        except LookupError:
            pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        best = from_bytes(data).best()
        return str(best) if best is not None else data.decode("latin-1")


def _check_zip(data: bytes, max_uncompressed: int) -> None:
    # Python's zipfile never inflates an entry past its declared file_size, so
    # checking declared sizes bounds the work even if the headers lie.
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
    except zipfile.BadZipFile as exc:
        raise ExtractionError("could not read this file: not a valid document") from exc
    if len(entries) > MAX_ZIP_ENTRIES or sum(e.file_size for e in entries) > max_uncompressed:
        raise ExtractionError("document is too large when uncompressed")


def _pdf(data: bytes, max_chars: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ExtractionError("PDF is encrypted and cannot be read")
    pages: list[str] = []
    length = 0
    for page in reader.pages:
        text = page.extract_text().strip()
        pages.append(text)
        length += len(text) + 2
        if length > max_chars:
            break
    return "\n\n".join(pages)


def _docx(data: bytes) -> str:
    from docx import Document
    from docx.table import Table

    lines: list[str] = []
    for block in Document(io.BytesIO(data)).iter_inner_content():
        if isinstance(block, Table):
            lines.extend("\t".join(cell.text for cell in row.cells) for row in block.rows)
        elif block.text.strip():
            lines.append(block.text)
    return "\n".join(lines)


def _xlsx(data: bytes, max_chars: int) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheets: list[str] = []
        length = 0
        for sheet in workbook.worksheets:
            out = io.StringIO()
            writer = csv.writer(out, lineterminator="\n")
            for row in sheet.iter_rows(values_only=True):
                writer.writerow(["" if v is None else v for v in row])
                if length + out.tell() > max_chars:
                    break
            block = f"## Sheet: {sheet.title}\n{out.getvalue().rstrip(chr(10))}"
            sheets.append(block)
            length += len(block) + 2
            if length > max_chars:
                break
        return "\n\n".join(sheets)
    finally:
        workbook.close()
