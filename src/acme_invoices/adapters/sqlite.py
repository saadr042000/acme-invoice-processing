"""SQLite inventory and ledger."""

import difflib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError

from acme_invoices.adapters.seed import EXCHANGE_RATES, ITEMS, VENDOR_PRICES, VENDORS
from acme_invoices.domain.errors import SetupError
from acme_invoices.domain.models import (
    AgreedPrice,
    CatalogueItem,
    Event,
    ExchangeRate,
    Need,
    Outcome,
    PaidAmount,
    Payment,
    PaymentStatus,
    PriorInvoice,
    PriorState,
    RunRecord,
    RunResult,
    Vendor,
    VendorHistory,
    WaitingInvoice,
    item_key,
    vendor_key,
)

# A started payment is treated as interrupted only after this long.
IN_PROGRESS = timedelta(minutes=5)
_UNRESOLVED = (PaymentStatus.PENDING, PaymentStatus.UNKNOWN)

# The tables beside the brief's own. Each is created and filled once, so later edits are kept.
_REFERENCE_TABLES = (
    (
        "vendors",
        """name TEXT PRIMARY KEY, status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'BLOCKED')),
           currency TEXT, payment_terms TEXT""",
        tuple(vendor[:4] for vendor in VENDORS),
    ),
    (
        "vendor_categories",
        "vendor TEXT NOT NULL REFERENCES vendors, category TEXT NOT NULL, "
        "PRIMARY KEY (vendor, category)",
        tuple((vendor[0], category) for vendor in VENDORS for category in vendor[4]),
    ),
    (
        "vendor_prices",
        "vendor TEXT NOT NULL REFERENCES vendors, item TEXT NOT NULL REFERENCES inventory, "
        "unit_price TEXT NOT NULL, currency TEXT NOT NULL, PRIMARY KEY (vendor, item)",
        VENDOR_PRICES,
    ),
    (
        "exchange_rates",
        "currency TEXT PRIMARY KEY, usd TEXT NOT NULL, as_of TEXT NOT NULL",
        EXCHANGE_RATES,
    ),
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
    """Create and seed the inventory and its reference tables. Existing rows are left as they are.

    This also upgrades a database made from the brief's snippet or by an older version.
    """
    with _connect(str(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS inventory (item TEXT PRIMARY KEY, stock INTEGER)")
        columns = {row[1] for row in db.execute("PRAGMA table_info(inventory)")}
        for column in ("unit_price", "category"):
            if column not in columns:
                db.execute(f"ALTER TABLE inventory ADD COLUMN {column} TEXT")
        for item, stock, price, category in ITEMS:
            db.execute("INSERT OR IGNORE INTO inventory (item, stock) VALUES (?, ?)", (item, stock))
            db.execute(
                "UPDATE inventory SET unit_price = coalesce(unit_price, ?), "
                "category = coalesce(category, ?) WHERE item = ?",
                (price, category, item),
            )
        existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
        for table, definition, rows in _REFERENCE_TABLES:
            if table not in existing:
                db.execute(f"CREATE TABLE {table} ({definition})")
                marks = ", ".join("?" * len(rows[0]))
                db.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)  # noqa: S608


class SqliteInventory:
    """Read-only view of the inventory, vendors, agreed prices and exchange rates."""

    def __init__(self, path: Path) -> None:
        if not path.is_file():
            raise SetupError("Inventory database not found. Run: python scripts/init_db.py")
        self._uri = f"{path.resolve().as_uri()}?mode=ro"
        try:
            self.find("")
            self.vendor("")
            self.agreed_price("", "")
            self.rate("")
        except sqlite3.DatabaseError as error:
            raise SetupError(
                "The inventory database is out of date or damaged. Run: python scripts/init_db.py"
            ) from error

    def find(self, item: str) -> CatalogueItem | None:
        with _connect(self._uri, uri=True) as db:
            row = db.execute(
                "SELECT stock, unit_price, category FROM inventory "
                "WHERE lower(replace(replace(item, ' ', ''), '-', '')) = ?",
                (item_key(item),),
            ).fetchone()
        if row is None:
            return None
        stock, price, category = row
        return CatalogueItem(
            stock=stock or 0,
            unit_price=None if price is None else Decimal(str(price)),
            category=category,
        )

    def similar(self, item: str) -> tuple[str, ...]:
        with _connect(self._uri, uri=True) as db:
            names = {item_key(row[0]): row[0] for row in db.execute("SELECT item FROM inventory")}
        return tuple(names[key] for key in difflib.get_close_matches(item_key(item), names))

    def vendor(self, name: str) -> Vendor | None:
        with self._with_vendor_key() as db:
            # If two entries differ only in case or punctuation, a blocked one counts.
            row = db.execute(
                "SELECT name, status, currency, payment_terms FROM vendors "
                "WHERE vendor_key(name) = ? ORDER BY status = 'BLOCKED' DESC",
                (vendor_key(name),),
            ).fetchone()
            if row is None:
                return None
            categories = db.execute(
                "SELECT category FROM vendor_categories WHERE vendor = ? ORDER BY category",
                (row[0],),
            ).fetchall()
        return Vendor(
            name=row[0],
            status=row[1],
            currency=row[2],
            payment_terms=row[3],
            categories=tuple(category for (category,) in categories),
        )

    def similar_vendors(self, name: str) -> tuple[str, ...]:
        with _connect(self._uri, uri=True) as db:
            names = {vendor_key(row[0]): row[0] for row in db.execute("SELECT name FROM vendors")}
        return tuple(
            names[key] for key in difflib.get_close_matches(vendor_key(name), names, cutoff=0.8)
        )

    def agreed_price(self, vendor: str, item: str) -> AgreedPrice | None:
        with self._with_vendor_key() as db:
            row = db.execute(
                "SELECT unit_price, currency FROM vendor_prices WHERE vendor_key(vendor) = ? "
                "AND lower(replace(replace(item, ' ', ''), '-', '')) = ?",
                (vendor_key(vendor), item_key(item)),
            ).fetchone()
        return AgreedPrice(unit_price=Decimal(str(row[0])), currency=row[1]) if row else None

    def rate(self, currency: str) -> ExchangeRate | None:
        with _connect(self._uri, uri=True) as db:
            row = db.execute(
                "SELECT usd, as_of FROM exchange_rates WHERE currency = ?", (currency,)
            ).fetchone()
        if row is None:
            return None
        return ExchangeRate(currency=currency, usd=Decimal(str(row[0])), as_of=row[1])

    @contextmanager
    def _with_vendor_key(self) -> Iterator[sqlite3.Connection]:
        """Let queries compare vendor names in the same way as the rest of the code."""
        with _connect(self._uri, uri=True) as db:
            db.create_function("vendor_key", 1, vendor_key, deterministic=True)
            yield db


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
                    findings TEXT NOT NULL, decision TEXT, case_file TEXT, seconds REAL)"""
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
            for name, kind in (("case_file", "TEXT"), ("seconds", "REAL")):  # added later
                if name not in columns:
                    db.execute(f"ALTER TABLE runs ADD COLUMN {name} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS runs_key ON runs (vendor_key, invoice_number)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, at TEXT NOT NULL, run_id TEXT NOT NULL,
                    event TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL)"""
            )
            for action in ("UPDATE", "DELETE"):  # the history can only grow
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS events_no_{action.lower()} "
                    f"BEFORE {action} ON events "
                    "BEGIN SELECT RAISE(ABORT, 'events cannot be changed'); END"
                )
        with _connect(self._path) as db:
            _create_payments(db)

    def history(self, key: tuple[str, str]) -> tuple[PriorInvoice, ...]:
        with _connect(self._path) as db:
            payments = db.execute(
                "SELECT fingerprint, status, amount, currency_amount, currency FROM payments "
                "WHERE vendor_key = ? AND invoice_number = ? AND status != ? ORDER BY id",
                (*key, PaymentStatus.FAILED),
            ).fetchall()
            reviews = db.execute(
                "SELECT fingerprint FROM runs "
                "WHERE vendor_key = ? AND invoice_number = ? AND outcome = ?",
                (*key, Outcome.PENDING_REVIEW),
            ).fetchall()
        return tuple(
            PriorInvoice(
                fingerprint=fingerprint,
                state=PriorState.PAID,
                paid=PaidAmount(usd=usd, amount=amount, currency=currency),
            )
            if status == PaymentStatus.SUCCEEDED
            else PriorInvoice(fingerprint=fingerprint, state=PriorState.PAYMENT_UNKNOWN)
            for fingerprint, status, usd, amount, currency in payments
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

    def record_run(self, result: RunResult) -> None:
        invoice = result.invoice
        key = (invoice.key if invoice else None) or (None, None)
        findings = result.report.findings if result.report else ()
        with _connect(self._path) as db:
            saved = db.execute(
                """INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (run_id) DO UPDATE SET
                     outcome = excluded.outcome, reason = excluded.reason
                   WHERE runs.outcome = ?""",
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
                    # The original document is not kept, only what was read from it.
                    result.model_dump_json(exclude={"invoice": {"source_text"}}),
                    result.seconds,
                    Outcome.PENDING_REVIEW,
                ),
            )
            if result.seconds is not None:  # known only at the end, after a payment closed the run
                db.execute(
                    "UPDATE runs SET seconds = ? WHERE run_id = ?", (result.seconds, result.run_id)
                )
            if saved.rowcount:
                actor = result.decision.decided_by if result.decision else "system"
                _add_event(db, result.run_id, result.outcome, actor, result.reason)

    def begin_payment(
        self, payment: Payment, earlier_payments: int, actor: str, reason: str
    ) -> bool:
        with _connect(self._path) as db:
            # One statement, so two people or processes cannot both claim the same invoice.
            claimed = db.execute(
                """INSERT INTO payments (vendor_key, invoice_number, run_id, amount,
                     currency_amount, currency, fingerprint, status, updated_at)
                   SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?
                   WHERE EXISTS (SELECT 1 FROM runs WHERE run_id = ? AND outcome = ?)
                     AND NOT EXISTS (SELECT 1 FROM payments WHERE vendor_key = ?
                                     AND invoice_number = ? AND status IN (?, ?))
                     AND (SELECT count(*) FROM payments WHERE vendor_key = ?
                          AND invoice_number = ? AND status = ?) = ?""",
                (
                    *payment.key,
                    payment.run_id,
                    str(payment.amount.usd),
                    str(payment.amount.amount),
                    payment.amount.currency,
                    payment.fingerprint,
                    PaymentStatus.PENDING,
                    _now(),
                    payment.run_id,
                    Outcome.PENDING_REVIEW,
                    *payment.key,
                    *_UNRESOLVED,
                    *payment.key,
                    PaymentStatus.SUCCEEDED,
                    earlier_payments,
                ),
            )
            if claimed.rowcount:
                _add_event(db, payment.run_id, "PAYMENT_STARTED", actor, reason)
            return claimed.rowcount == 1

    def finish_payment(self, run_id: str, status: PaymentStatus, actor: str, reason: str) -> None:
        with _connect(self._path) as db:
            updated = db.execute(
                "UPDATE payments SET status = ?, updated_at = ? WHERE run_id = ? AND status = ?",
                (status, _now(), run_id, PaymentStatus.PENDING),
            )
            if updated.rowcount != 1:
                raise RuntimeError("The payment is no longer in progress.")
            _close_payment(db, run_id, status, actor, reason)

    def waiting(self) -> tuple[WaitingInvoice, ...]:
        with _connect(self._path) as db:
            rows = db.execute(
                """SELECT run_id, recorded_at, source_name, reason, case_file,
                     EXISTS (SELECT 1 FROM payments
                             WHERE payments.run_id = runs.run_id AND status IN (?, ?))
                   FROM runs WHERE outcome = ? ORDER BY recorded_at, rowid""",
                (*_UNRESOLVED, Outcome.PENDING_REVIEW),
            ).fetchall()
        return tuple(
            WaitingInvoice(
                run_id=run_id,
                recorded_at=recorded_at,
                source_name=source_name,
                reason=reason,
                need=Need.PAYMENT_CHECK if unresolved else Need.DECISION,
                case=_read_case(case_file),
            )
            for run_id, recorded_at, source_name, reason, case_file, unresolved in rows
        )

    def runs(self) -> tuple[RunRecord, ...]:
        with _connect(self._path) as db:
            rows = db.execute(
                """SELECT run_id, recorded_at, source_name, outcome, reason, seconds, case_file,
                     EXISTS (SELECT 1 FROM events
                             WHERE events.run_id = runs.run_id AND actor LIKE 'human:%'),
                     (SELECT amount FROM payments
                      WHERE payments.run_id = runs.run_id AND status = 'SUCCEEDED')
                   FROM runs ORDER BY recorded_at DESC, rowid DESC"""
            ).fetchall()
        return tuple(
            RunRecord(
                run_id=run_id,
                recorded_at=recorded_at,
                source_name=source_name,
                outcome=outcome,
                reason=reason,
                seconds=seconds,
                by_person=by_person,
                paid_usd=paid or Decimal(0),
                case=_read_case(case_file),
            )
            for (
                run_id,
                recorded_at,
                source_name,
                outcome,
                reason,
                seconds,
                case_file,
                by_person,
                paid,
            ) in rows
        )

    def events(self, run_id: str) -> tuple[Event, ...]:
        with _connect(self._path) as db:
            rows = db.execute(
                "SELECT at, event, actor, reason FROM events WHERE run_id = ? ORDER BY id",
                (run_id,),
            ).fetchall()
        return tuple(
            Event(at=at, event=event, actor=actor, reason=reason)
            for at, event, actor, reason in rows
        )

    def reject(self, run_id: str, actor: str, reason: str) -> bool:
        with _connect(self._path) as db:
            closed = db.execute(
                """UPDATE runs SET outcome = ?, reason = ? WHERE run_id = ? AND outcome = ?
                   AND NOT EXISTS (SELECT 1 FROM payments
                                   WHERE payments.run_id = runs.run_id AND status IN (?, ?))""",
                (Outcome.REJECTED, reason, run_id, Outcome.PENDING_REVIEW, *_UNRESOLVED),
            )
            if closed.rowcount:
                _add_event(db, run_id, Outcome.REJECTED, actor, reason)
            return closed.rowcount == 1

    def settle_payment(self, run_id: str, *, paid: bool, actor: str, reason: str) -> bool:
        status = PaymentStatus.SUCCEEDED if paid else PaymentStatus.FAILED
        interrupted_before = (datetime.now(UTC) - IN_PROGRESS).isoformat(timespec="seconds")
        with _connect(self._path) as db:
            settled = db.execute(
                """UPDATE payments SET status = ?, updated_at = ?
                   WHERE run_id = ? AND (status = ? OR (status = ? AND updated_at < ?))""",
                (status, _now(), run_id, *reversed(_UNRESOLVED), interrupted_before),
            )
            if settled.rowcount:
                _close_payment(db, run_id, status, actor, reason)
                if not paid:
                    db.execute("UPDATE runs SET reason = ? WHERE run_id = ?", (reason, run_id))
            return settled.rowcount == 1


def _create_payments(db: sqlite3.Connection) -> None:
    """Create the payments table, or rebuild one that allowed a single payment per invoice.

    The two indexes are the last defence against paying twice: one payment at a time for each
    invoice number, and one successful payment for each run.
    """
    db.execute("BEGIN IMMEDIATE")  # so that two programs cannot both rebuild it
    columns = {row[1] for row in db.execute("PRAGMA table_info(payments)")}
    if "id" not in columns:
        if columns:
            db.execute("ALTER TABLE payments RENAME TO old_payments")
        db.execute(
            """CREATE TABLE payments (
                id INTEGER PRIMARY KEY, vendor_key TEXT NOT NULL, invoice_number TEXT NOT NULL,
                run_id TEXT NOT NULL, amount TEXT NOT NULL, currency_amount TEXT NOT NULL,
                currency TEXT NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL,
                updated_at TEXT NOT NULL)"""
        )
        if columns:  # older versions paid only in USD
            db.execute(
                """INSERT INTO payments (vendor_key, invoice_number, run_id, amount,
                     currency_amount, currency, fingerprint, status, updated_at)
                   SELECT vendor_key, invoice_number, run_id, amount,
                     amount, 'USD', fingerprint, status, updated_at FROM old_payments"""
            )
            db.execute("DROP TABLE old_payments")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS payments_unresolved ON payments "
        "(vendor_key, invoice_number) WHERE status IN ('PENDING', 'UNKNOWN')"
    )
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS payments_succeeded ON payments (run_id) "
        "WHERE status = 'SUCCEEDED'"
    )


def _close_payment(
    db: sqlite3.Connection, run_id: str, status: PaymentStatus, actor: str, reason: str
) -> None:
    """Close the run in the same transaction, so that the two can never disagree."""
    _add_event(db, run_id, f"PAYMENT_{status}", actor, reason)
    if status is PaymentStatus.SUCCEEDED:
        db.execute(
            "UPDATE runs SET outcome = ?, reason = ? WHERE run_id = ?",
            (Outcome.PAID, reason, run_id),
        )


def _add_event(db: sqlite3.Connection, run_id: str, event: str, actor: str, reason: str) -> None:
    db.execute(
        "INSERT INTO events (at, run_id, event, actor, reason) VALUES (?, ?, ?, ?, ?)",
        (_now(), run_id, event, actor, reason),
    )


def _read_case(case_file: str | None) -> RunResult | None:
    try:
        return RunResult.model_validate_json(case_file) if case_file else None
    except ValidationError:
        return None  # saved by a version with a different format


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
