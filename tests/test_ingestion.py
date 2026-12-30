from decimal import Decimal
from pathlib import Path

import pytest

from acme_invoices.adapters import readers
from acme_invoices.adapters.readers import TextReader
from acme_invoices.agents.offline import OfflineExtractor
from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.models import ExtractedInvoice
from acme_invoices.stages.ingestion import ingest

INVOICES = Path(__file__).parents[1] / "data" / "invoices"


def _ingest(path: Path) -> ExtractedInvoice:
    return ingest(path, TextReader(), OfflineExtractor())


def test_reads_every_field_of_a_clean_invoice() -> None:
    invoice = _ingest(INVOICES / "invoice_1001.txt")

    assert invoice.invoice_number == "INV-1001"
    assert invoice.vendor_name == "Widgets Inc."
    assert str(invoice.invoice_date) == "2026-01-15"
    assert str(invoice.due_date) == "2026-02-01"
    assert [(x.item, x.quantity, x.unit_price) for x in invoice.lines] == [
        ("WidgetA", Decimal(10), Decimal(250)),
        ("WidgetB", Decimal(5), Decimal(500)),
    ]
    assert (invoice.subtotal, invoice.tax, invoice.total) == (
        Decimal(5000),
        Decimal(0),
        Decimal(5000),
    )
    assert invoice.payment_terms == "Net 15"


def test_keeps_an_unclear_due_date_as_written() -> None:
    invoice = _ingest(INVOICES / "invoice_1003.txt")
    assert (invoice.due_date, invoice.due_date_raw) == (None, "yesterday")


@pytest.mark.parametrize("name", ["invoice_1002", "invoice_1008", "invoice_1010", "invoice_1012"])
def test_refuses_layouts_it_cannot_read_in_full(name: str) -> None:
    with pytest.raises(IngestionError):
        _ingest(INVOICES / f"{name}.txt")


def test_never_drops_an_unclear_line(tmp_path: Path) -> None:
    text = (INVOICES / "invoice_1001.txt").read_text().replace("qty: 5 ", "qty: 5O")
    path = tmp_path / "bad.txt"
    path.write_text(text)
    with pytest.raises(IngestionError, match="unclear item line"):
        _ingest(path)


def test_refuses_unsafe_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrong_type, binary, large = tmp_path / "a.exe", tmp_path / "b.txt", tmp_path / "c.txt"
    wrong_type.write_text("x")
    binary.write_bytes(b"\xff\xfe\x00")
    large.write_text("x" * 11)
    monkeypatch.setattr(readers, "MAX_BYTES", 10)
    for path in (wrong_type, binary, large, tmp_path, tmp_path / "missing.txt"):
        with pytest.raises(IngestionError):
            TextReader().read(path)


def test_removes_control_characters(tmp_path: Path) -> None:
    text = (INVOICES / "invoice_1001.txt").read_text().replace("Widgets Inc.", "\x1b[31mWidgets")
    path = tmp_path / "escape.txt"
    path.write_text(text)
    assert _ingest(path).vendor_name == "[31mWidgets"
