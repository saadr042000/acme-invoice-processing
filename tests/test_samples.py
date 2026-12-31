"""Every sample invoice from the brief, checked against the agreed results."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from brief import BRIEF_TABLE, matches_brief

from acme_invoices.adapters.readers import FileReader
from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger
from acme_invoices.composition import build_services, offline_agents
from acme_invoices.config import Settings
from acme_invoices.domain.models import ExtractedInvoice, RunResult
from acme_invoices.orchestrator import Pipeline
from acme_invoices.spending import Spending

DATA = Path(__file__).parents[1] / "data"
INVOICES = DATA / "invoices"
EXPECTED: dict[str, list[str]] = json.loads((DATA / "expected_outcomes.json").read_text())

# vendor, due date, line count, total
FIELDS = {
    "invoice_1001.txt": ("Widgets Inc.", "2026-02-01", 2, "5000.00"),
    "invoice_1002.txt": ("Gadgets Co.", "2026-01-30", 1, "15000.00"),
    "invoice_1003.txt": ("Fraudster LLC", "None", 1, "100000.00"),
    "invoice_1004.json": ("Precision Parts Ltd.", "2026-02-22", 2, "1890.00"),
    "invoice_1004_revised.json": ("Precision Parts Ltd.", "2026-02-22", 3, "5940.00"),
    "invoice_1005.json": ("Global Supply Chain Partners", "2026-03-18", 3, "15225.00"),
    "invoice_1006.csv": ("Acme Industrial Supplies", "2026-02-10", 2, "2750.00"),
    "invoice_1007.csv": ("MegaWidgets Corp", "2026-02-28", 3, "15525.00"),
    "invoice_1008.txt": ("NoProd Industries", "2026-01-20", 2, "9900.00"),
    "invoice_1009.json": (None, "None", 2, "-250.00"),
    "invoice_1010.txt": ("Consolidated Materials Group", "2026-02-26", 4, "7185.00"),
    "invoice_1011.pdf": ("Summit Manufacturing Co.", "2026-02-20", 2, "3000.00"),
    "invoice_1011.txt": ("Summit Manufacturing Co.", "2026-02-20", 2, "3000.00"),
    "invoice_1012.pdf": ("QuickShip Distributers", "2026-02-25", 3, "9975.00"),
    "invoice_1012.txt": ("QuickShip Distributers", "2026-02-25", 3, "9975.00"),
    "invoice_1013.json": ("Atlas Industrial Supply", "2026-03-24", 8, "22562.80"),
    "invoice_1013.pdf": ("Atlas Industrial Supply", "2026-03-24", 8, "22562.80"),
    "invoice_1014.xml": ("TechParts International", "2026-02-26", 2, "4125.00"),
    "invoice_1015.csv": ("Reliable Components Inc.", "2026-02-28", 3, "6500.00"),
    "invoice_1016.json": ("Widgets Inc.", "2026-02-27", 3, "3233.00"),
}
FINDINGS = {
    "invoice_1004_revised.json": ["REVISION_ONLY"],
    "invoice_1010.txt": ["PRICE_DIFFERS"],
    "invoice_1012.pdf": ["UNKNOWN_VENDOR", "NEAR_LIMIT", "SCAN_CORRECTED"],
    "invoice_1012.txt": ["UNKNOWN_VENDOR", "NEAR_LIMIT", "SCAN_CORRECTED"],
    "invoice_1002.txt": ["OVER_STOCK", "TERMS_MISMATCH"],
    "invoice_1003.txt": [
        "VENDOR_BLOCKED",
        "OUT_OF_STOCK",
        "NO_CATALOGUE_PRICE",
        "UNCLEAR_DUE_DATE",
    ],
    "invoice_1005.json": ["OVER_STOCK"],
    "invoice_1007.csv": ["OVER_STOCK", "OVER_STOCK", "TOTAL_MISMATCH"],
    "invoice_1008.txt": ["UNKNOWN_VENDOR", "UNKNOWN_ITEM", "UNKNOWN_ITEM", "NEAR_LIMIT"],
    "invoice_1009.json": [
        "MISSING_VENDOR",
        "INVALID_QUANTITY",
        "INVALID_TOTAL",
        "SUBTOTAL_MISMATCH",
        "UNCLEAR_DUE_DATE",
    ],
    "invoice_1013.json": ["OVER_STOCK", "OVER_STOCK", "OVER_STOCK", "TOTAL_MISMATCH"],
    "invoice_1013.pdf": ["OVER_STOCK", "OVER_STOCK", "OVER_STOCK", "TOTAL_MISMATCH"],
    "invoice_1014.xml": ["FOREIGN_CURRENCY"],
    "invoice_1016.json": ["UNKNOWN_ITEM"],
}

AGENT_FINDINGS = {
    "invoice_1003.txt": ["PRESSURE_TO_PAY"],
    "invoice_1012.pdf": ["CHANGED_IDENTITY"],
    "invoice_1012.txt": ["CHANGED_IDENTITY"],
}


def _read(name: str) -> ExtractedInvoice:
    return offline_agents().extractor.extract(FileReader().read(INVOICES / name))


def _process(name: str, inventory: SqliteInventory, ledger: SqliteLedger) -> RunResult:
    services = build_services(Settings(), inventory, ledger, Spending(Decimal(0)))
    return Pipeline(services).process(INVOICES / name)


@pytest.mark.parametrize("name", FIELDS)
def test_fields(name: str) -> None:
    invoice = _read(name)
    assert invoice.invoice_number == f"INV-{name[8:12]}"
    actual = (invoice.vendor_name, str(invoice.due_date), len(invoice.lines), str(invoice.total))
    assert actual == FIELDS[name]


@pytest.mark.parametrize("name", EXPECTED)
def test_findings(name: str, inventory: SqliteInventory, ledger: SqliteLedger) -> None:
    report = _process(name, inventory, ledger).report
    assert report is not None
    codes = {
        source: [finding.code for finding in report.findings if finding.source == source]
        for source in ("rule", "agent")
    }
    assert codes == {"rule": FINDINGS.get(name, []), "agent": AGENT_FINDINGS.get(name, [])}


@pytest.mark.parametrize("name", BRIEF_TABLE)
def test_matches_the_table_in_the_brief(
    name: str, inventory: SqliteInventory, ledger: SqliteLedger
) -> None:
    report = _process(name, inventory, ledger).report
    assert report is not None
    assert matches_brief(name, [finding.code for finding in report.findings])


@pytest.mark.parametrize("name", EXPECTED)
def test_outcomes(name: str, inventory: SqliteInventory, ledger: SqliteLedger) -> None:
    assert _process(name, inventory, ledger).outcome == EXPECTED[name][0]


def test_copies_in_different_formats_are_recognized() -> None:
    for first, second in (
        ("invoice_1011.pdf", "invoice_1011.txt"),
        ("invoice_1012.pdf", "invoice_1012.txt"),
        ("invoice_1013.pdf", "invoice_1013.json"),
    ):
        assert _read(first).fingerprint == _read(second).fingerprint
    assert _read("invoice_1004.json").fingerprint != _read("invoice_1004_revised.json").fingerprint
