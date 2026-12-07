import pytest

from safe_imap_mcp_server.extract import ExtractedText, ExtractionError, extract_text_inline
from tests.documents import make_docx, make_pdf, make_xlsx, make_zip_bomb

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def extract(
    data: bytes,
    content_type: str,
    filename: str | None = None,
    *,
    charset: str | None = None,
    max_chars: int = 10_000,
    max_uncompressed: int = 50_000_000,
) -> ExtractedText:
    return extract_text_inline(
        data,
        content_type=content_type,
        filename=filename,
        charset=charset,
        max_chars=max_chars,
        max_uncompressed=max_uncompressed,
    )


def test_unsupported_type_lists_supported_types() -> None:
    with pytest.raises(ExtractionError, match=r"PDF.*DOCX.*XLSX"):
        extract(b"MZ", "application/x-msdownload", "setup.exe")


@pytest.mark.parametrize(
    "content_type", ["text/plain", "text/csv", "text/markdown", "application/json"]
)
def test_text_types_are_decoded(content_type: str) -> None:
    assert extract(b"hello, world", content_type) == ExtractedText("hello, world", False)


def test_text_uses_the_declared_charset() -> None:
    assert extract("Café".encode("iso-8859-1"), "text/plain", charset="iso-8859-1").text == "Café"


FRENCH = (
    "Bonjour, voici la facture du mois de décembre. Le montant total à régler est de 120 €. "
    "Merci de procéder au paiement avant Noël; les pénalités de retard s\u2019appliquent dès le "
    "1er janvier. Très cordialement, l\u2019équipe comptabilité."
)


def test_text_detects_charset_when_undeclared_and_not_utf8() -> None:
    assert extract(FRENCH.encode("cp1252"), "text/plain").text == FRENCH


def test_unknown_declared_charset_falls_back() -> None:
    assert extract(b"plain ascii", "text/plain", charset="x-bogus").text == "plain ascii"


def test_extension_fallback_for_generic_content_types() -> None:
    assert extract(b"a,b", "application/octet-stream", "data.CSV").text == "a,b"


def test_html_is_converted_to_text() -> None:
    html = b"<p>Visible</p><script>alert('hi')</script>"

    assert extract(html, "text/html").text == "Visible"


def test_pdf_text_from_every_page() -> None:
    result = extract(make_pdf("Hello PDF", "Page two"), "application/pdf", "a.pdf")

    assert result.text == "Hello PDF\n\nPage two"


def test_docx_paragraphs_and_tables() -> None:
    data = make_docx("First paragraph", "Second", table=[["Name", "Amount"], ["Widget", "42"]])

    text = extract(data, DOCX, "a.docx").text

    assert text == "First paragraph\nSecond\nName\tAmount\nWidget\t42"


def test_xlsx_sheets_as_csv() -> None:
    data = make_xlsx({"Invoices": [["id", "total"], [1, 9.5]], "Notes": [["a, b", None]]})

    text = extract(data, XLSX, "a.xlsx").text

    assert text == '## Sheet: Invoices\nid,total\n1,9.5\n\n## Sheet: Notes\n"a, b",'


def test_output_is_truncated() -> None:
    assert extract(b"x" * 100, "text/plain", max_chars=10) == ExtractedText("x" * 10, True)


def test_long_pdfs_stop_early_once_truncated() -> None:
    data = make_pdf(*[f"page {i}" for i in range(50)])

    result = extract(data, "application/pdf", max_chars=20)

    assert result.truncated
    assert len(result.text) == 20


@pytest.mark.parametrize(
    ("content_type", "inner"), [(DOCX, "word/document.xml"), (XLSX, "xl/workbook.xml")]
)
def test_zip_bombs_are_rejected(content_type: str, inner: str) -> None:
    bomb = make_zip_bomb(inner, 2_000_000)

    with pytest.raises(ExtractionError, match="too large when uncompressed"):
        extract(bomb, content_type, max_uncompressed=1_000_000)


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        (b"%PDF-1.4 garbage", "application/pdf"),
        (b"not a zip", DOCX),
        (b"not a zip", XLSX),
        (b"PK\x03\x04truncated", DOCX),
    ],
)
def test_corrupt_documents_raise_extraction_errors(data: bytes, content_type: str) -> None:
    with pytest.raises(ExtractionError, match="could not read"):
        extract(data, content_type)


def test_encrypted_pdfs_are_reported() -> None:
    import io

    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf("secret"))))
    writer.encrypt(user_password="pw", owner_password="owner")
    out = io.BytesIO()
    writer.write(out)

    with pytest.raises(ExtractionError, match="encrypted"):
        extract(out.getvalue(), "application/pdf")


def test_docx_skips_empty_paragraphs() -> None:
    assert extract(make_docx("one", "", "   ", "two"), DOCX).text == "one\ntwo"


def test_xlsx_stops_reading_rows_once_truncated() -> None:
    data = make_xlsx({"Big": [[f"row {i}", i] for i in range(1000)]})

    result = extract(data, XLSX, max_chars=50)

    assert result.truncated
    assert len(result.text) == 50


def test_xlsx_stops_reading_sheets_once_truncated() -> None:
    data = make_xlsx({f"S{i}": [["x" * 30]] for i in range(20)})

    result = extract(data, XLSX, max_chars=60)

    assert result.truncated
    assert "## Sheet: S19" not in result.text
