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

from acme_invoices.domain.errors import SetupError
from acme_invoices.domain.models import (
    CatalogueItem,
    Event,
    Need,
    Outcome,
    PaymentStatus,
    PriorInvoice,
    PriorState,
    RunRecord,
    RunResult,
    VendorHistory,
    WaitingInvoice,
    item_key,
    vendor_key,
)

# A started payment is treated as interrupted only after this long.
IN_PROGRESS = timedelta(minutes=5)
_UNRESOLVED = (PaymentStatus.PENDING, PaymentStatus.UNKNOWN)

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
                    findings TEXT NOT NULL, decision TEXT, case_file TEXT, seconds REAL)"""
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
            for name, kind in (("case_file", "TEXT"), ("seconds", "REAL")):  # added later
                if name not in columns:
                    db.execute(f"ALTER TABLE runs ADD COLUMN {name} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS runs_key ON runs (vendor_key, invoice_number)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS payments (
                    vendor_key TEXT NOT NULL, invoice_number TEXT NOT NULL,
                    run_id TEXT NOT NULL, amount TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY (vendor_key, invoice_number))"""
            )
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
        self,
        run_id: str,
        key: tuple[str, str],
        amount: Decimal,
        fingerprint: str,
        actor: str,
        reason: str,
    ) -> bool:
        with _connect(self._path) as db:
            # One statement, so two people or processes cannot both claim the same invoice.
            claimed = db.execute(
                """INSERT INTO payments SELECT ?, ?, ?, ?, ?, ?, ?
                   WHERE EXISTS (SELECT 1 FROM runs WHERE run_id = ? AND outcome = ?)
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
                    run_id,
                    Outcome.PENDING_REVIEW,
                    PaymentStatus.FAILED,
                ),
            )
            if claimed.rowcount:
                _add_event(db, run_id, "PAYMENT_STARTED", actor, reason)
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
                             WHERE events.run_id = runs.run_id AND actor LIKE 'human:%')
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
