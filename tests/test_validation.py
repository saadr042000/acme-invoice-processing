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
    PaidAmount,
    Payment,
    PaymentStatus,
    RunResult,
)
from acme_invoices.domain.policy import Policy
from acme_invoices.stages.validation import validate

FIX = Correction(field="total", original="5O0", corrected="500")
GADGETS: dict[str, object] = {"vendor_name": "Precision Parts Ltd."}
EUROS: dict[str, object] = {"vendor_name": "TechParts International", "currency": "EUR"}
EURO_LINES = (line("WidgetA", 2, "225"),)
EURO_NEAR_LIMIT = ["FOREIGN_CURRENCY", "NEAR_LIMIT"]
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
        (GADGETS | {"lines": (line("GadgetX", 6, "750"),), "total": 4500}, ["OVER_STOCK"]),
        (GADGETS | {"lines": (line("GadgetX", 5, "750"),), "total": 3750}, []),
        # Each line fits, but together they exceed the 5 in stock, as in INV-1013.
        (
            GADGETS
            | {"lines": (line("GadgetX", 5, "750"), line("GadgetX", 1, "750")), "total": 4500},
            ["OVER_STOCK"],
        ),
        ({"lines": (line("WidgetA", -2),), "total": -500}, ["INVALID_QUANTITY", "INVALID_TOTAL"]),
        ({"lines": (line("WidgetA", 2, amount="501"),)}, ["LINE_MISMATCH"]),
        ({"subtotal": 499}, ["SUBTOTAL_MISMATCH"]),
        ({"total": 550}, ["TOTAL_MISMATCH"]),
        ({"tax": 30, "shipping": 20, "total": 550}, []),
        ({"currency": "EUR"}, ["VENDOR_CURRENCY", "FOREIGN_CURRENCY"]),
        ({"currency": "gbp"}, ["VENDOR_CURRENCY", "PRICE_TOO_HIGH", "FOREIGN_CURRENCY"]),
        ({"currency": "CAD"}, ["VENDOR_CURRENCY", "UNSUPPORTED_CURRENCY"]),
        ({"due_date": None}, ["UNCLEAR_DUE_DATE"]),
        # Prices: catalogue 250. A small rise is noted, a large one needs a person.
        ({"lines": (line("WidgetA", 2, "275"),), "total": 550}, []),
        ({"lines": (line("WidgetA", 2, "275.01"),), "total": "550.02"}, ["PRICE_DIFFERS"]),
        ({"lines": (line("WidgetA", 2, "312.50"),), "total": 625}, ["PRICE_DIFFERS"]),
        ({"lines": (line("WidgetA", 2, "312.51"),), "total": "625.02"}, ["PRICE_TOO_HIGH"]),
        ({"lines": (line("WidgetA", 2, "25"),), "total": 50}, ["PRICE_DIFFERS"]),
        (
            {"lines": (line("WidgetA", 2, "900"),), "total": 1800, "currency": "EUR"},
            ["VENDOR_CURRENCY", "PRICE_TOO_HIGH", "FOREIGN_CURRENCY"],
        ),
        # Vendors: the name is matched without case or punctuation, but never by likeness.
        ({"vendor_name": "WIDGETS, INC"}, []),
        ({"vendor_name": "Widgets lnc."}, ["UNKNOWN_VENDOR"]),
        ({"vendor_name": "---"}, ["MISSING_VENDOR"]),
        ({"vendor_name": "Fraudster LLC"}, ["VENDOR_BLOCKED"]),
        (GADGETS | {"payment_terms": "net  30"}, []),
        (GADGETS | {"payment_terms": "Net 10"}, ["VENDOR_TERMS"]),
        ({"lines": (line("GadgetX", 1, "750"),), "total": 750}, ["VENDOR_CATEGORY"]),
        # Agreed prices: any difference counts, in the agreed currency.
        (EUROS | {"lines": (line("WidgetA", 2, "225"),), "total": 450}, ["FOREIGN_CURRENCY"]),
        (
            EUROS | {"lines": (line("WidgetA", 2, "226"),), "total": 452},
            ["PRICE_DIFFERS", "FOREIGN_CURRENCY"],
        ),
        (EUROS | {"currency": "USD"}, ["VENDOR_CURRENCY"]),  # compared with the catalogue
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
        # 8,200 EUR is 9,020 USD, so the limit is checked after conversion.
        (EUROS | {"lines": EURO_LINES, "tax": 7750, "total": 8200}, EURO_NEAR_LIMIT),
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
        amount = PaidAmount(usd=Decimal(500), amount=Decimal(500), currency="USD")
        payment = Payment(run_id=run_id, key=key, fingerprint=invoice.fingerprint, amount=amount)
        assert not ledger.begin_payment(payment, 1, "a", "b")  # the amount would be out of date
        assert ledger.begin_payment(payment, 0, "a", "b")
        assert not ledger.begin_payment(payment, 0, "a", "b")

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
    db.execute("DELETE FROM vendors WHERE name = 'Gadgets Co.'")
    db.execute("UPDATE exchange_rates SET usd = '1.25' WHERE currency = 'EUR'")
    db.commit()
    create_inventory(path)  # running it again keeps changes made since
    reference = SqliteInventory(path)
    assert reference.vendor("Gadgets Co.") is None
    euro = reference.rate("EUR")
    assert euro is not None and euro.usd == Decimal("1.25")
    rows = db.execute(
        "SELECT item, stock, unit_price, category FROM inventory ORDER BY item"
    ).fetchall()
    db.close()
    assert rows == [
        ("FakeItem", 0, None, None),
        ("GadgetX", 5, "750.00", "Gadgets"),
        ("WidgetA", 99, "250.00", "Widgets"),
        ("WidgetB", 10, "500.00", "Widgets"),
    ]
