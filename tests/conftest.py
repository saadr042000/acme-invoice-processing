from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest

from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger, create_inventory
from acme_invoices.domain.models import ExtractedInvoice, LineItem

MakeInvoice = Callable[..., ExtractedInvoice]


@pytest.fixture
def inventory(tmp_path: Path) -> SqliteInventory:
    path = tmp_path / "inventory.db"
    create_inventory(path)
    return SqliteInventory(path)


@pytest.fixture
def ledger(tmp_path: Path) -> SqliteLedger:
    return SqliteLedger(tmp_path / "ledger.db")


@pytest.fixture
def make_invoice() -> MakeInvoice:
    """Build a clean invoice for 2 WidgetA, with any fields overridden."""

    def make(**changes: object) -> ExtractedInvoice:
        fields: dict[str, object] = {
            "source_name": "test.txt",
            "source_sha256": "0" * 64,
            "invoice_number": "INV-1",
            "vendor_name": "Widgets Inc.",
            "due_date": "2026-02-01",
            "lines": (line("WidgetA", 2),),
            "total": Decimal("500.00"),
        }
        return ExtractedInvoice.model_validate(fields | changes)

    return make


def line(item: str, quantity: int, price: str = "250.00", amount: str | None = None) -> LineItem:
    return LineItem(
        item=item,
        quantity=Decimal(quantity),
        unit_price=Decimal(price),
        amount=None if amount is None else Decimal(amount),
    )
