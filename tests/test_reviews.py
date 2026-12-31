"""People deciding on waiting invoices, and recovery from interrupted payments."""

import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from acme_invoices.adapters import sqlite
from acme_invoices.adapters.mock_bank import MockBank
from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger
from acme_invoices.cli import main
from acme_invoices.composition import build_services
from acme_invoices.config import Settings
from acme_invoices.domain.errors import ReviewError
from acme_invoices.domain.models import Need, Outcome, RunResult
from acme_invoices.orchestrator import Pipeline
from acme_invoices.reviews import ReviewDesk
from acme_invoices.spending import Spending

INVOICES = Path(__file__).parents[1] / "data" / "invoices"
WHO = ("Dana", "Checked with the vendor")


class Bank:
    def __init__(self, *answers: bool | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[Decimal] = []

    def pay(self, vendor: str, amount: Decimal) -> bool:
        self.calls.append(amount)
        answer = self.answers.pop(0) if self.answers else True
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "ledger.db"  # the same file that the ledger fixture uses


def _process(name: str, inventory: SqliteInventory, ledger: SqliteLedger) -> RunResult:
    services = build_services(Settings(), inventory, ledger, Spending(Decimal(0)))
    return Pipeline(services).process(INVOICES / name)


def _rows(path: Path, query: str) -> list[tuple[str, ...]]:
    db = sqlite3.connect(path)
    try:
        return db.execute(query).fetchall()
    finally:
        db.close()


@pytest.fixture
def held(inventory: SqliteInventory, ledger: SqliteLedger) -> RunResult:
    """An invoice held because the vendor changed its name."""
    result = _process("invoice_1012.pdf", inventory, ledger)
    assert result.outcome is Outcome.PENDING_REVIEW
    return result


def test_a_person_can_approve_a_held_invoice(
    held: RunResult, ledger: SqliteLedger, path: Path
) -> None:
    bank = Bank()
    desk = ReviewDesk(SqliteLedger(path), bank)  # as if the program had been restarted
    (waiting,) = desk.waiting()
    assert (waiting.run_id, waiting.need) == (held.run_id, Need.DECISION)
    assert waiting.case is not None and waiting.case.report == held.report
    assert desk.obstacle(waiting) is None

    assert desk.approve(held.run_id[:8], *WHO) == (Outcome.PAID, WHO[1])
    assert bank.calls == [Decimal("9975.00")]
    assert desk.waiting() == ()
    assert _rows(path, "SELECT event, actor FROM events ORDER BY id") == [
        ("PENDING_REVIEW", "agent:approver"),
        ("PAYMENT_STARTED", "human:Dana"),
        ("PAYMENT_SUCCEEDED", "human:Dana"),
    ]
    assert ledger.vendor_history("QuickShip Distributers").paid == 1


def test_a_person_can_reject_a_held_invoice_and_the_vendor_can_resubmit(
    held: RunResult, inventory: SqliteInventory, ledger: SqliteLedger, path: Path
) -> None:
    desk = ReviewDesk(ledger, Bank())
    desk.reject(held.run_id, *WHO)
    assert desk.waiting() == ()
    assert _rows(path, "SELECT outcome, reason FROM runs") == [("REJECTED", WHO[1])]
    assert _process("invoice_1012.pdf", inventory, ledger).outcome is Outcome.PENDING_REVIEW


def test_a_decision_is_final(held: RunResult, ledger: SqliteLedger) -> None:
    bank = Bank()
    desk = ReviewDesk(ledger, bank)
    desk.reject(held.run_id, *WHO)
    with pytest.raises(ReviewError, match="Nothing is waiting"):
        desk.approve(held.run_id, *WHO)
    assert not bank.calls


@pytest.mark.parametrize(
    ("reviewer", "reason"), [("", "why"), (" ", "why"), ("Dana", ""), ("Dana", "\x1b\x07")]
)
def test_a_name_and_a_reason_are_required(
    reviewer: str, reason: str, held: RunResult, ledger: SqliteLedger
) -> None:
    desk = ReviewDesk(ledger, Bank())
    for act in (desk.approve, desk.reject):
        with pytest.raises(ReviewError, match="Give a"):
            act(held.run_id, reviewer, reason)
    assert len(desk.waiting()) == 1


@pytest.mark.parametrize("review_id", ["", "abc", "%%%%%%", "ffffffffffff"])
def test_unclear_ids_are_refused(review_id: str, held: RunResult, ledger: SqliteLedger) -> None:
    with pytest.raises(ReviewError):
        ReviewDesk(ledger, Bank()).approve(review_id, *WHO)


def test_nobody_can_pay_euros_as_dollars(inventory: SqliteInventory, ledger: SqliteLedger) -> None:
    result = _process("invoice_1014.xml", inventory, ledger)
    bank = Bank()
    desk = ReviewDesk(ledger, bank)
    assert "EUR" in (desk.obstacle(desk.waiting()[0]) or "")
    with pytest.raises(ReviewError, match="EUR"):
        desk.approve(result.run_id, *WHO)
    assert not bank.calls
    assert desk.waiting()[0].need is Need.DECISION  # still open, so it can be rejected


def test_a_revision_cannot_be_paid_on_top_of_the_original(
    inventory: SqliteInventory, ledger: SqliteLedger
) -> None:
    assert _process("invoice_1004.json", inventory, ledger).outcome is Outcome.PAID
    revision = _process("invoice_1004_revised.json", inventory, ledger)
    bank = Bank()
    desk = ReviewDesk(ledger, bank)
    assert "already paid" in (desk.obstacle(desk.waiting()[0]) or "")
    outcome, message = desk.approve(revision.run_id, *WHO)
    assert (outcome, "already paid" in message) == (Outcome.PENDING_REVIEW, True)
    assert not bank.calls
    desk.reject(revision.run_id, *WHO)


def test_a_declined_payment_stays_in_the_queue(held: RunResult, ledger: SqliteLedger) -> None:
    bank = Bank(False, True)
    desk = ReviewDesk(ledger, bank)
    assert desk.approve(held.run_id, *WHO)[0] is Outcome.FAILED
    assert desk.waiting()[0].need is Need.DECISION
    assert desk.approve(held.run_id, *WHO)[0] is Outcome.PAID


def test_an_unknown_result_must_be_checked_with_the_bank(
    held: RunResult, ledger: SqliteLedger
) -> None:
    bank = Bank(TimeoutError())
    desk = ReviewDesk(ledger, bank)
    assert desk.approve(held.run_id, *WHO)[0] is Outcome.PENDING_REVIEW
    assert desk.waiting()[0].need is Need.PAYMENT_CHECK
    for act in (desk.approve, desk.reject):
        with pytest.raises(ReviewError, match="Check with the bank"):
            act(held.run_id, *WHO)
    assert len(bank.calls) == 1

    desk.confirm_payment(held.run_id, *WHO, paid=False)
    assert desk.waiting()[0].need is Need.DECISION
    assert desk.approve(held.run_id, *WHO)[0] is Outcome.PAID
    assert len(bank.calls) == 2


def test_only_unknown_payments_can_be_confirmed(held: RunResult, ledger: SqliteLedger) -> None:
    with pytest.raises(ReviewError, match="no unknown payment"):
        ReviewDesk(ledger, Bank()).confirm_payment(held.run_id, *WHO, paid=True)


def test_many_people_approving_at_once_pay_once(held: RunResult, path: Path) -> None:
    bank, start = Bank(), threading.Barrier(8)
    outcomes: list[Outcome] = []
    refused: list[ReviewError] = []

    def approve() -> None:
        desk = ReviewDesk(SqliteLedger(path), bank)
        start.wait()
        try:
            outcomes.append(desk.approve(held.run_id, *WHO)[0])
        except ReviewError as error:
            refused.append(error)

    threads = [threading.Thread(target=approve) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(bank.calls) == 1
    assert outcomes.count(Outcome.PAID) == 1
    assert len(outcomes) + len(refused) == 8


CRASH = """
import os, sys
from acme_invoices.adapters.mock_bank import MockBank
from acme_invoices.cli import main
MockBank.pay = lambda *_: os._exit(9)  # stop at once, as a power cut would
main(["--invoice_path", sys.argv[1], "--ledger_db", sys.argv[2], "--log_file", sys.argv[3]])
"""


@pytest.mark.parametrize("paid", [True, False])
def test_a_crash_during_payment_is_found_and_never_paid_twice(
    paid: bool,
    inventory: SqliteInventory,
    ledger: SqliteLedger,
    path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invoice = INVOICES / "invoice_1001.txt"
    arguments = [str(invoice), str(path), str(tmp_path / "log.jsonl")]
    crashed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", CRASH, *arguments],
        cwd=tmp_path,
        env={"LLM_PROVIDER": "offline", "PYTHONPATH": str(INVOICES.parents[1] / "src")},
        check=False,
        timeout=60,
    )
    assert crashed.returncode == 9

    bank = Bank()
    desk = ReviewDesk(ledger, bank)
    (waiting,) = desk.waiting()
    assert waiting.need is Need.PAYMENT_CHECK
    again = _process("invoice_1001.txt", inventory, ledger)  # sending it again does not pay it
    assert again.outcome is Outcome.PENDING_REVIEW
    assert desk.approve(again.run_id, *WHO)[0] is Outcome.PENDING_REVIEW
    assert not bank.calls

    with pytest.raises(ReviewError, match="in progress"):  # it could still be running elsewhere
        desk.confirm_payment(waiting.run_id, *WHO, paid=paid)
    monkeypatch.setattr(sqlite, "IN_PROGRESS", timedelta(seconds=-5))
    desk.confirm_payment(waiting.run_id, *WHO, paid=paid)
    if not paid:
        assert desk.approve(waiting.run_id, *WHO)[0] is Outcome.PAID
    assert len(bank.calls) == (0 if paid else 1)
    assert desk.approve(again.run_id, *WHO)[0] is Outcome.PENDING_REVIEW
    assert ledger.vendor_history("Widgets Inc.").paid == 1


def test_a_crash_before_payment_can_be_approved(
    inventory: SqliteInventory, ledger: SqliteLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(*_: object) -> bool:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "begin_payment", stop)
        with pytest.raises(KeyboardInterrupt):
            _process("invoice_1001.txt", inventory, ledger)
    desk = ReviewDesk(ledger, Bank())
    (waiting,) = desk.waiting()
    assert waiting.need is Need.DECISION
    assert desk.approve(waiting.run_id, *WHO)[0] is Outcome.PAID


def test_the_history_cannot_be_changed(held: RunResult, path: Path) -> None:
    for statement in ("UPDATE events SET actor = 'x'", "DELETE FROM events"):
        with pytest.raises(sqlite3.IntegrityError, match="cannot be changed"):
            _rows(path, statement)


def test_the_original_document_is_not_kept(held: RunResult, path: Path) -> None:
    assert held.invoice is not None and held.invoice.source_text
    ((case,),) = _rows(path, "SELECT case_file FROM runs")
    assert "source_text" not in case


def test_a_ledger_from_an_older_version_still_works(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE runs (run_id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, "
        "source_name TEXT NOT NULL, source_sha256 TEXT, vendor_key TEXT, invoice_number TEXT, "
        "fingerprint TEXT, outcome TEXT NOT NULL, reason TEXT NOT NULL, "
        "findings TEXT NOT NULL, decision TEXT)"
    )
    db.execute(
        "INSERT INTO runs VALUES ('abcdef12', ?, 'a.txt', '', 'v', 'INV-1', 'f', "
        "'PENDING_REVIEW', 'why', '[]', NULL)",
        (datetime.now(UTC).isoformat(),),
    )
    db.commit()
    db.close()
    desk = ReviewDesk(SqliteLedger(path), Bank())
    with pytest.raises(ReviewError, match="older version"):
        desk.approve("abcdef12", *WHO)
    desk.reject("abcdef12", *WHO)
    assert desk.waiting() == ()


def test_review_commands(
    held: RunResult,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_PROVIDER", "other")  # reviews need no model or settings
    review_id = held.run_id[:8]
    assert main(["--reviews"]) == 0
    output = capsys.readouterr().out
    assert review_id in output and "CHANGED_IDENTITY" in output and "9975.00 USD" in output

    assert main(["--approve", review_id]) == 1
    assert "Give a reviewer" in capsys.readouterr().err
    assert main(["--confirm_paid", review_id, "--reviewer", "Dana", "--reason", "ok"]) == 1
    with monkeypatch.context() as patch:
        patch.setattr(MockBank, "pay", lambda *_: False)
        assert main(["--approve", review_id, "--reviewer", "Dana", "--reason", "ok"]) == 1
        assert "still waiting" in capsys.readouterr().out
    assert main(["--approve", review_id, "--reviewer", "Dana", "--reason", "ok"]) == 0
    assert "Result: PAID" in capsys.readouterr().out
    assert main(["--reviews"]) == 0
    assert "No invoices are waiting" in capsys.readouterr().out
    assert "Dana" not in (tmp_path / "logs" / "pipeline.jsonl").read_text()


def test_suggested_commands_use_the_same_ledger(
    inventory: SqliteInventory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_PROVIDER", "offline")
    ledger = "--ledger_db=my ledger.db"
    euros = f"--invoice_path={INVOICES / 'invoice_1014.xml'}"
    assert main([euros, ledger]) == 0
    assert "python main.py --reviews --ledger_db='my ledger.db'" in capsys.readouterr().out
    assert main([euros, ledger]) == 0
    assert "already waiting for review" in capsys.readouterr().out
    assert main(["--reviews", ledger]) == 0
    output = capsys.readouterr().out
    assert "It cannot be approved: only USD can be paid, not EUR" in output
    assert "--reason \"Why\" --ledger_db='my ledger.db'" in output
