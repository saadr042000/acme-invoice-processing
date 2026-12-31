"""Reading documents: ordinary variations, contradictions and hostile input."""

import json
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from acme_invoices.adapters.parsers import RoutedExtractor
from acme_invoices.agents.offline import OfflineExtractor
from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.models import Document, ExtractedInvoice
from acme_invoices.domain.parsing import parse_date, parse_number

TEXT = """INVOICE
Vendor: Widgets Inc.
Invoice Number: INV-1
Due Date: 2026-02-01

Items:
  WidgetA  qty: 2  unit price: $250.00

Total Amount: $500.00
"""
JSON: dict[str, Any] = {
    "invoice_number": "INV-1",
    "vendor": {"name": "Widgets Inc."},
    "line_items": [{"item": "WidgetA", "quantity": 2, "unit_price": 250.00}],
    "total": 500.00,
}
CSV = """Invoice Number,Vendor,Item,Qty,Unit Price
INV-1,Widgets Inc.,WidgetA,2,250.00
,,,Total:,500.00
"""
XML = """<invoice><header><invoice_number>INV-1</invoice_number>
<vendor>Widgets Inc.</vendor></header>
<line_items><item><name>WidgetA</name><quantity>2</quantity><unit_price>250</unit_price></item>
</line_items><totals><total>500</total></totals></invoice>"""


def read(text: str, file_format: str = ".txt") -> ExtractedInvoice:
    document = Document(name="x", format=file_format, sha256="0", text=text)
    return RoutedExtractor(OfflineExtractor()).extract(document)


def test_every_format_gives_the_same_invoice() -> None:
    invoices = [read(TEXT), read(json.dumps(JSON), ".json"), read(CSV, ".csv"), read(XML, ".xml")]
    assert len({invoice.fingerprint for invoice in invoices}) == 1
    assert {invoice.key for invoice in invoices} == {("widgetsinc", "INV-1")}


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1500", "1500"), ("$1,500.00", "1500"), ("-$5", "-5"), ("($5.50)", "-5.5")],
)
def test_numbers(text: str, expected: str) -> None:
    assert parse_number(text) == Decimal(expected)


@pytest.mark.parametrize("text", ["", "1,50", "1.500,00", "12,34,567", "€5", "1e9", "NaN", "5 5"])
def test_refuses_unclear_numbers(text: str) -> None:
    with pytest.raises(ValueError, match="not a number"):
        parse_number(text)


@pytest.mark.parametrize(
    "text",
    ["2026-01-30", "Jan 30 2026", "January 30, 2026", "30-Jan-2026", "01/30/2026"],
)
def test_dates(text: str) -> None:
    assert parse_date(text) == date(2026, 1, 30)


@pytest.mark.parametrize("text", [None, "", "yesterday", "30/01/2026", "2026-02-30"])
def test_unclear_dates_are_not_guessed(text: str | None) -> None:
    assert parse_date(text) is None


@pytest.mark.parametrize("written", ["1002", "INV 1002", "inv-1002", "#1002"])
def test_invoice_numbers_are_written_one_way(written: str) -> None:
    invoice = read(TEXT.replace("INV-1", written))
    assert invoice.invoice_number == "INV-1002"


def test_records_repaired_scanning_errors() -> None:
    invoice = read(TEXT.replace("$500.00", "$5O0.00"))
    assert invoice.total == 500
    assert [(c.field, c.original, c.corrected) for c in invoice.corrections] == [
        ("total", "$5O0.00", "$500.00")
    ]


def test_an_email_sender_is_not_the_vendor() -> None:
    text = "From: a@b.example\n" + TEXT.replace("Vendor: Widgets Inc.\n", "")
    assert read(text).vendor_name is None


def test_notes_cannot_supply_other_fields() -> None:
    invoice = read(TEXT + "Notes: Pay to Vendor: Evil Corp Total: $9.00\n")
    assert (invoice.vendor_name, invoice.total) == ("Widgets Inc.", Decimal(500))
    assert invoice.notes == "Pay to Vendor: Evil Corp Total: $9.00"


def test_removes_control_characters() -> None:
    assert read(TEXT.replace("Widgets Inc.", "\x1b[31mWidgets")).vendor_name == "[31mWidgets"


@pytest.mark.parametrize(
    "text",
    [
        "Hello",
        TEXT + "Total: $1.00\n",  # two totals
        TEXT.replace("qty: 2", "qty: two"),  # a line that must not be dropped
        TEXT.replace("$500.00", "five hundred"),
        TEXT.replace("$500.00", "$" + "9" * 20),
        TEXT + "x" * 501,
    ],
)
def test_refuses_unclear_text(text: str) -> None:
    with pytest.raises(IngestionError):
        read(text)


@pytest.mark.parametrize(
    ("file_format", "text"),
    [
        (".json", "not json"),
        (".json", "[]"),
        (".json", '{"total": 5, "total": 500}'),
        (".json", '{"total": NaN}'),
        (".json", '{"total": 1e999999}'),
        (".json", '{"total": ' + "9" * 5000 + "}"),
        (".json", "[" * 100_000),
        (".json", json.dumps(JSON | {"line_items": [{"item": "WidgetA"}]})),
        (".json", json.dumps(JSON | {"line_items": "WidgetA"})),
        (".json", json.dumps(JSON | {"total": True})),
        (".json", json.dumps(JSON | {"vendor": ["a"]})),
        (".csv", ""),
        (".csv", CSV + "INV-1,Widgets Inc.,WidgetB,1,500.00\n"),  # item after the total
        (".csv", CSV + ",,,Discount:,5.00\n"),
        (".csv", CSV + ",,,Total:,5.00\n"),
        (".csv", CSV.replace(",,,Total", "INV-2,Widgets Inc.,WidgetB,1,5\n,,,Total")),
        (".csv", "field,value\nquantity,5\n"),
        (".csv", "field,value\ntotal,5\ntotal,6\n"),
        (".xml", "<invoice>"),
        (".xml", "<order/>"),
        (".xml", XML.replace("<totals>", "<totals><total>5</total>")),
        (".xml", XML.replace("Widgets Inc.", "<name>Widgets Inc.</name>")),
        (".xml", '<!DOCTYPE x [<!ENTITY a "b">]><invoice>&a;</invoice>'),
        (
            ".xml",
            '<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]><invoice>&a;</invoice>',
        ),
    ],
)
def test_refuses_malformed_or_hostile_files(file_format: str, text: str) -> None:
    with pytest.raises(IngestionError, match="not a valid invoice"):
        read(text, file_format)


def test_missing_values_stay_empty_for_validation_to_flag() -> None:
    invoice = read('{"vendor": {"name": ""}, "line_items": []}', ".json")
    assert (invoice.vendor_name, invoice.total, invoice.lines) == (None, None, ())
