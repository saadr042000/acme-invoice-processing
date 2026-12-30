import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import MakeInvoice, line

from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger, create_inventory
from acme_invoices.domain.errors import SetupError
from acme_invoices.domain.models import ExtractedInvoice, Outcome, PaymentStatus, RunResult
from acme_invoices.stages.validation import validate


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
        ({"lines": (line("FakeItem", 2),)}, ["OUT_OF_STOCK"]),
        ({"lines": (line("GadgetX", 6),), "total": 1500}, ["OVER_STOCK"]),
        ({"lines": (line("GadgetX", 5),), "total": 1250}, []),
        # Each line fits, but together they exceed the 5 in stock, as in INV-1013.
        ({"lines": (line("GadgetX", 5), line("GadgetX", 1)), "total": 1500}, ["OVER_STOCK"]),
        ({"lines": (line("WidgetA", -2),), "total": -500}, ["INVALID_QUANTITY", "INVALID_TOTAL"]),
        ({"lines": (line("WidgetA", 2, amount="501"),)}, ["LINE_MISMATCH"]),
        ({"subtotal": 499}, ["SUBTOTAL_MISMATCH"]),
        ({"total": 550}, ["TOTAL_MISMATCH"]),
        ({"tax": 30, "shipping": 20, "total": 550}, []),
        ({"currency": "EUR"}, ["FOREIGN_CURRENCY"]),
        ({"due_date": None}, ["UNCLEAR_DUE_DATE"]),
    ],
)
def test_rules(
    changes: dict[str, object],
    expected: list[str],
    make_invoice: MakeInvoice,
    inventory: SqliteInventory,
    ledger: SqliteLedger,
) -> None:
    report = validate(make_invoice(**changes), inventory, ledger)
    assert [finding.code for finding in report.findings] == expected


def test_recognizes_earlier_invoices(
    make_invoice: MakeInvoice, inventory: SqliteInventory, ledger: SqliteLedger
) -> None:
    invoice = make_invoice()
    revised = make_invoice(lines=(line("WidgetA", 3),), total=750)
    key = invoice.key
    assert key is not None

    def codes(candidate: ExtractedInvoice = invoice) -> list[str]:
        report = validate(candidate, inventory, ledger)
        return [finding.code for finding in report.findings]

    ledger.begin_payment(key, "run", Decimal(500), invoice.fingerprint)
    assert codes() == ["PAYMENT_UNKNOWN"]
    ledger.finish_payment(key, PaymentStatus.FAILED)
    assert codes() == []
    ledger.begin_payment(key, "run", Decimal(500), invoice.fingerprint)
    ledger.finish_payment(key, PaymentStatus.SUCCEEDED)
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
    report = validate(invoice, inventory, ledger)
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
