import sqlite3
from decimal import Decimal
from uuid import uuid4

import pytest
from conftest import MakeInvoice

from acme_invoices.adapters.sqlite import SqliteLedger
from acme_invoices.domain.errors import PaymentRefusedError
from acme_invoices.domain.models import (
    ApprovalDecision,
    Decision,
    ExtractedInvoice,
    Finding,
    Outcome,
    PaymentStatus,
    PriorState,
    RunResult,
    Severity,
    ValidationReport,
)
from acme_invoices.stages.payment import pay

CLEAN = ValidationReport(findings=(), computed_total=Decimal(500))


class Bank:
    def __init__(self, answer: bool | Exception = True) -> None:
        self.answer = answer
        self.calls: list[tuple[str, Decimal]] = []

    def pay(self, vendor: str, amount: Decimal) -> bool:
        self.calls.append((vendor, amount))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _pay(
    invoice: ExtractedInvoice,
    ledger: SqliteLedger,
    bank: Bank,
    decision: Decision = Decision.APPROVE,
    report: ValidationReport = CLEAN,
) -> Outcome:
    approval = ApprovalDecision(
        decision=decision,
        reasoning="ok",
        cited_findings=(),
        critique_rounds=(),
        decided_by="agent:approver",
        policy_version="1",
        model="test",
    )
    run_id = uuid4().hex
    ledger.record_run(
        RunResult(
            run_id=run_id,
            source_name="test.txt",
            outcome=Outcome.PENDING_REVIEW,
            reason="Paying",
            invoice=invoice,
        )
    )
    return pay(run_id, invoice, report, approval, ledger, bank)[0]


def _states(invoice: ExtractedInvoice, ledger: SqliteLedger) -> list[PriorState]:
    assert invoice.key is not None
    return [prior.state for prior in ledger.history(invoice.key)]


def test_pays_once(make_invoice: MakeInvoice, ledger: SqliteLedger) -> None:
    invoice, bank = make_invoice(), Bank()
    assert _pay(invoice, ledger, bank) is Outcome.PAID
    assert _pay(invoice, ledger, bank) is Outcome.PENDING_REVIEW
    assert bank.calls == [("Widgets Inc.", Decimal("500.00"))]


def test_a_declined_payment_can_be_tried_again(
    make_invoice: MakeInvoice, ledger: SqliteLedger
) -> None:
    invoice = make_invoice()
    assert _pay(invoice, ledger, Bank(False)) is Outcome.FAILED
    assert _pay(invoice, ledger, Bank()) is Outcome.PAID


def test_an_unknown_result_is_never_retried(
    make_invoice: MakeInvoice, ledger: SqliteLedger
) -> None:
    invoice, bank = make_invoice(), Bank()
    assert _pay(invoice, ledger, Bank(TimeoutError())) is Outcome.PENDING_REVIEW
    assert _pay(invoice, ledger, bank) is Outcome.PENDING_REVIEW
    assert bank.calls == []
    assert PriorState.PAYMENT_UNKNOWN in _states(invoice, ledger)


def test_a_ledger_failure_after_paying_is_not_reported_as_failed(
    make_invoice: MakeInvoice, ledger: SqliteLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(run_id: str, status: PaymentStatus, actor: str, reason: str) -> None:
        raise sqlite3.OperationalError

    monkeypatch.setattr(ledger, "finish_payment", broken)
    invoice = make_invoice()
    assert _pay(invoice, ledger, Bank()) is Outcome.PENDING_REVIEW
    assert PriorState.PAYMENT_UNKNOWN in _states(invoice, ledger)


def test_refuses_anything_not_cleanly_approved(
    make_invoice: MakeInvoice, ledger: SqliteLedger
) -> None:
    bank = Bank()
    for decision in (Decision.ESCALATE, Decision.REJECT):
        with pytest.raises(PaymentRefusedError):
            _pay(make_invoice(), ledger, bank, decision=decision)
    for severity in (Severity.HOLD, Severity.BLOCK):
        finding = Finding(code="X", severity=severity, message="m")
        report = ValidationReport(findings=(finding,), computed_total=Decimal(500))
        with pytest.raises(PaymentRefusedError):
            _pay(make_invoice(), ledger, bank, report=report)
    for changes in ({"vendor_name": None}, {"invoice_number": None}, {"total": None}, {"total": 0}):
        with pytest.raises(PaymentRefusedError):
            _pay(make_invoice(**changes), ledger, bank)
    assert bank.calls == []
