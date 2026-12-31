"""SQLite inventory and ledger."""

import difflib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from acme_invoices.domain.errors import SetupError
from acme_invoices.domain.models import (
    CatalogueItem,
    Outcome,
    PaymentStatus,
    PriorInvoice,
    PriorState,
    RunResult,
    VendorHistory,
    item_key,
    vendor_key,
)

# Items and stock come from the brief. Prices are inferred from the sample invoices.
SEED = (
    ("WidgetA", 15, "250.00"),
    ("WidgetB", 10, "500.00"),
    ("GadgetX", 5, "750.00"),
    ("FakeItem", 0, None),
)


@contextmanager
def _connect(database: str, *, uri: bool = False) -> Iterator[sqlite3.Connection]:
    """Open a connection, commit on success, roll back on error, and always close."""
    connection = sqlite3.connect(database, uri=uri, timeout=10)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def create_inventory(path: Path) -> None:
    """Create and seed the inventory. Existing rows are left as they are."""
    with _connect(str(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS inventory (item TEXT PRIMARY KEY, stock INTEGER)")
        columns = {row[1] for row in db.execute("PRAGMA table_info(inventory)")}
        if "unit_price" not in columns:  # also upgrades a database made from the brief's snippet
            db.execute("ALTER TABLE inventory ADD COLUMN unit_price TEXT")
        for item, stock, price in SEED:
            db.execute("INSERT OR IGNORE INTO inventory (item, stock) VALUES (?, ?)", (item, stock))
            db.execute(
                "UPDATE inventory SET unit_price = ? WHERE item = ? AND unit_price IS NULL",
                (price, item),
            )


class SqliteInventory:
    """Read-only view of the inventory."""

    def __init__(self, path: Path) -> None:
        if not path.is_file():
            raise SetupError("Inventory database not found. Run: python scripts/init_db.py")
        self._uri = f"{path.resolve().as_uri()}?mode=ro"
        try:
            self.find("")
        except sqlite3.DatabaseError as error:
            raise SetupError(
                "The inventory database is out of date or damaged. Run: python scripts/init_db.py"
            ) from error

    def find(self, item: str) -> CatalogueItem | None:
        with _connect(self._uri, uri=True) as db:
            row = db.execute(
                "SELECT stock, unit_price FROM inventory "
                "WHERE lower(replace(replace(item, ' ', ''), '-', '')) = ?",
                (item_key(item),),
            ).fetchone()
        if row is None:
            return None
        stock, price = row
        return CatalogueItem(
            stock=stock or 0, unit_price=None if price is None else Decimal(str(price))
        )

    def similar(self, item: str) -> tuple[str, ...]:
        with _connect(self._uri, uri=True) as db:
            names = {item_key(row[0]): row[0] for row in db.execute("SELECT item FROM inventory")}
        return tuple(names[key] for key in difflib.get_close_matches(item_key(item), names))


class SqliteLedger:
    """Record of runs, decisions and payments."""

    def __init__(self, path: Path) -> None:
        self._path = str(path)
        with _connect(self._path) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL,
                    source_name TEXT NOT NULL, source_sha256 TEXT,
                    vendor_key TEXT, invoice_number TEXT, fingerprint TEXT,
                    outcome TEXT NOT NULL, reason TEXT NOT NULL,
                    findings TEXT NOT NULL, decision TEXT)"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS runs_key ON runs (vendor_key, invoice_number)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS payments (
                    vendor_key TEXT NOT NULL, invoice_number TEXT NOT NULL,
                    run_id TEXT NOT NULL, amount TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY (vendor_key, invoice_number))"""
            )

    def history(self, key: tuple[str, str]) -> tuple[PriorInvoice, ...]:
        with _connect(self._path) as db:
            payments = db.execute(
                "SELECT fingerprint, status FROM payments "
                "WHERE vendor_key = ? AND invoice_number = ? AND status != ?",
                (*key, PaymentStatus.FAILED),
            ).fetchall()
            reviews = db.execute(
                "SELECT fingerprint FROM runs "
                "WHERE vendor_key = ? AND invoice_number = ? AND outcome = ?",
                (*key, Outcome.PENDING_REVIEW),
            ).fetchall()
        paid = PaymentStatus.SUCCEEDED
        return tuple(
            PriorInvoice(
                fingerprint=fingerprint,
                state=PriorState.PAID if status == paid else PriorState.PAYMENT_UNKNOWN,
            )
            for fingerprint, status in payments
        ) + tuple(PriorInvoice(fingerprint=row[0], state=PriorState.IN_REVIEW) for row in reviews)

    def vendor_history(self, vendor: str) -> VendorHistory:
        with _connect(self._path) as db:
            counts = dict(
                db.execute(
                    "SELECT outcome, count(*) FROM runs WHERE vendor_key = ? GROUP BY outcome",
                    (vendor_key(vendor),),
                ).fetchall()
            )
        return VendorHistory(
            paid=counts.get(Outcome.PAID, 0),
            rejected=counts.get(Outcome.REJECTED, 0),
            in_review=counts.get(Outcome.PENDING_REVIEW, 0),
        )

    def begin_payment(
        self, key: tuple[str, str], run_id: str, amount: Decimal, fingerprint: str
    ) -> bool:
        with _connect(self._path) as db:
            # One statement, so two processes cannot both claim the same invoice.
            cursor = db.execute(
                """INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (vendor_key, invoice_number) DO UPDATE SET
                     run_id = excluded.run_id, amount = excluded.amount,
                     fingerprint = excluded.fingerprint, status = excluded.status,
                     updated_at = excluded.updated_at
                   WHERE payments.status = ?""",
                (
                    *key,
                    run_id,
                    str(amount),
                    fingerprint,
                    PaymentStatus.PENDING,
                    _now(),
                    PaymentStatus.FAILED,
                ),
            )
            return cursor.rowcount == 1

    def finish_payment(self, key: tuple[str, str], status: PaymentStatus) -> None:
        with _connect(self._path) as db:
            db.execute(
                "UPDATE payments SET status = ?, updated_at = ? "
                "WHERE vendor_key = ? AND invoice_number = ?",
                (status, _now(), *key),
            )

    def record_run(self, result: RunResult) -> None:
        invoice = result.invoice
        key = (invoice.key if invoice else None) or (None, None)
        findings = result.report.findings if result.report else ()
        with _connect(self._path) as db:
            db.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result.run_id,
                    _now(),
                    result.source_name,
                    invoice.source_sha256 if invoice else None,
                    *key,
                    invoice.fingerprint if invoice else None,
                    result.outcome,
                    result.reason,
                    json.dumps([finding.model_dump(mode="json") for finding in findings]),
                    result.decision.model_dump_json() if result.decision else None,
                ),
            )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
