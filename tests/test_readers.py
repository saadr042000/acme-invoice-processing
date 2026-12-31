from pathlib import Path

import pytest

from acme_invoices.adapters import readers
from acme_invoices.adapters.readers import FileReader
from acme_invoices.domain.errors import IngestionError

INVOICES = Path(__file__).parents[1] / "data" / "invoices"


def test_reads_pdf_text() -> None:
    document = FileReader().read(INVOICES / "invoice_1011.pdf")
    assert document.format == ".pdf"
    assert "WidgetA 6 $250.00 $1,500.00" in document.text


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("a.exe", b"x", "Unsupported"),
        ("a.txt", b"\xff\xfe\x00", "UTF-8"),
        ("a.txt", b"x" * 101, "larger"),
        ("a.pdf", b"%PDF-1.4 broken", "damaged"),
    ],
)
def test_refuses_unsafe_files(
    name: str, content: bytes, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readers, "MAX_BYTES", 100)
    path = tmp_path / name
    path.write_bytes(content)
    with pytest.raises(IngestionError, match=message):
        FileReader().read(path)


def test_refuses_paths_that_are_not_files(tmp_path: Path) -> None:
    for path in (tmp_path, tmp_path / "missing.txt"):
        with pytest.raises(IngestionError, match="not a file"):
            FileReader().read(path)


def test_limits_pdf_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readers, "MAX_PDF_PAGES", 0)
    with pytest.raises(IngestionError, match="pages"):
        FileReader().read(INVOICES / "invoice_1011.pdf")


def test_reports_a_pdf_without_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pdfplumber.page.Page.extract_text", lambda self: "")
    with pytest.raises(IngestionError, match="Scanned"):
        FileReader().read(INVOICES / "invoice_1011.pdf")
