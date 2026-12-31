import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import MakeInvoice, line

from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger, create_inventory
from acme_invoices.domain.errors import SetupError
from acme_invoices.domain.models import (
    Correction,
    ExtractedInvoice,
    Outcome,
    PaymentStatus,
    RunResult,
)
from acme_invoices.domain.policy import Policy
from acme_invoices.stages.validation import validate

FIX = Correction(field="total", original="5O0", corrected="500")
TERMS: dict[str, object] = {"invoice_date": "2026-01-01", "payment_terms": "Net 30"}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, []),
        ({"vendor_name": ""}, ["MISSING_VENDOR"]),
        ({"invoice_number": None}, ["MISSING_INVOICE_NUMBER"]),
        ({"total": None}, ["MISSING_TOTAL"]),
        ({"lines": ()}, ["MISSING_LINES"]),
        ({"lines": (line("widget a", 2),)}, []),
        ({"lines": (line("WidgetC", 2),)}, ["UNKNOWN_ITEM"]),
        ({"lines": (line("FakeItem", 2),)}, ["OUT_OF_STOCK", "NO_CATALOGUE_PRICE"]),
        ({"lines": (line("GadgetX", 6, "750"),), "total": 4500}, ["OVER_STOCK"]),
        ({"lines": (line("GadgetX", 5, "750"),), "total": 3750}, []),
        # Each line fits, but together they exceed the 5 in stock, as in INV-1013.
        (
            {"lines": (line("GadgetX", 5, "750"), line("GadgetX", 1, "750")), "total": 4500},
            ["OVER_STOCK"],
        ),
        ({"lines": (line("WidgetA", -2),), "total": -500}, ["INVALID_QUANTITY", "INVALID_TOTAL"]),
        ({"lines": (line("WidgetA", 2, amount="501"),)}, ["LINE_MISMATCH"]),
        ({"subtotal": 499}, ["SUBTOTAL_MISMATCH"]),
        ({"total": 550}, ["TOTAL_MISMATCH"]),
        ({"tax": 30, "shipping": 20, "total": 550}, []),
        ({"currency": "EUR"}, ["FOREIGN_CURRENCY"]),
        ({"due_date": None}, ["UNCLEAR_DUE_DATE"]),
        # Prices: catalogue 250. A small rise is noted, a large one needs a person.
        ({"lines": (line("WidgetA", 2, "275"),), "total": 550}, []),
        ({"lines": (line("WidgetA", 2, "275.01"),), "total": "550.02"}, ["PRICE_DIFFERS"]),
        ({"lines": (line("WidgetA", 2, "312.50"),), "total": 625}, ["PRICE_DIFFERS"]),
        ({"lines": (line("WidgetA", 2, "312.51"),), "total": "625.02"}, ["PRICE_TOO_HIGH"]),
        ({"lines": (line("WidgetA", 2, "25"),), "total": 50}, ["PRICE_DIFFERS"]),
        (
            {"lines": (line("WidgetA", 2, "900"),), "total": 1800, "currency": "EUR"},
            ["FOREIGN_CURRENCY"],
        ),
        # Terms: 30 days from January 1 is January 31, with 3 days allowed.
        (TERMS | {"due_date": "2026-02-03"}, []),
        (TERMS | {"due_date": "2026-02-04"}, ["TERMS_MISMATCH"]),
        (TERMS | {"due_date": "2026-01-01"}, ["TERMS_MISMATCH"]),
        (TERMS | {"payment_terms": "Immediate"}, []),
        # Limit: $9,000 to $10,000.
        ({"tax": "8499.99", "total": "8999.99"}, []),
        ({"tax": 8500, "total": 9000}, ["NEAR_LIMIT"]),
        ({"tax": 9500, "total": 10000}, ["NEAR_LIMIT"]),
        ({"tax": "9500.01", "total": "10000.01"}, []),
        ({"corrections": (FIX,)}, ["SCAN_CORRECTED"]),
        ({"revision": "R1"}, ["REVISION_ONLY"]),
    ],
)
def test_rules(
    changes: dict[str, object],
    expected: list[str],
    make_invoice: MakeInvoice,
    inventory: SqliteInventory,
    ledger: SqliteLedger,
) -> None:
    report = validate(make_invoice(**changes), inventory, ledger, Policy())
    assert [finding.code for finding in report.findings] == expected


def test_recognizes_earlier_invoices(
    make_invoice: MakeInvoice, inventory: SqliteInventory, ledger: SqliteLedger
) -> None:
    invoice = make_invoice()
    revised = make_invoice(lines=(line("WidgetA", 3),), total=750)
    key = invoice.key
    assert key is not None

    def codes(candidate: ExtractedInvoice = invoice) -> list[str]:
        report = validate(candidate, inventory, ledger, Policy())
        return [finding.code for finding in report.findings]

    def record(run_id: str, outcome: Outcome) -> None:
        ledger.record_run(
            RunResult(run_id=run_id, source_name="a", outcome=outcome, reason="", invoice=invoice)
        )

    def begin(run_id: str) -> None:
        record(run_id, Outcome.PENDING_REVIEW)
        assert ledger.begin_payment(run_id, key, Decimal(500), invoice.fingerprint, "a", "b")

    begin("1")
    assert codes() == ["PAYMENT_UNKNOWN"]
    ledger.finish_payment("1", PaymentStatus.FAILED, "a", "b")
    record("1", Outcome.FAILED)
    assert codes() == []
    begin("2")
    ledger.finish_payment("2", PaymentStatus.SUCCEEDED, "a", "b")
    assert codes() == ["DUPLICATE"]
    assert codes(revised) == ["REVISION"]


@pytest.mark.parametrize(
    ("outcome", "expected"), [(Outcome.PENDING_REVIEW, ["DUPLICATE"]), (Outcome.REJECTED, [])]
)
def test_rejected_invoices_may_be_resubmitted(
    outcome: Outcome,
    expected: list[str],
    make_invoice: MakeInvoice,
    inventory: SqliteInventory,
    ledger: SqliteLedger,
) -> None:
    invoice = make_invoice()
    ledger.record_run(
        RunResult(run_id="1", source_name="a", outcome=outcome, reason="", invoice=invoice)
    )
    report = validate(invoice, inventory, ledger, Policy())
    assert [finding.code for finding in report.findings] == expected


def test_inventory_setup(tmp_path: Path) -> None:
    path = tmp_path / "from_brief.db"
    with pytest.raises(SetupError, match="init_db"):
        SqliteInventory(path)

    # A database made with the brief's own snippet is upgraded, and its stock is kept.
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE inventory (item TEXT PRIMARY KEY, stock INTEGER)")
    db.execute("INSERT INTO inventory VALUES ('WidgetA', 99)")
    db.commit()
    with pytest.raises(SetupError, match="init_db"):
        SqliteInventory(path)
    create_inventory(path)
    create_inventory(path)
    rows = db.execute("SELECT item, stock, unit_price FROM inventory ORDER BY item").fetchall()
    db.close()
    assert rows == [
        ("FakeItem", 0, None),
        ("GadgetX", 5, "750.00"),
        ("WidgetA", 99, "250.00"),
        ("WidgetB", 10, "500.00"),
    ]
