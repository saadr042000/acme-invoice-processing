"""Stage 4: pay an approved invoice once. No agent takes part."""

import contextlib
import logging

from acme_invoices.domain.errors import PaymentRefusedError
from acme_invoices.domain.models import (
    USD,
    ApprovalDecision,
    Decision,
    ExtractedInvoice,
    Outcome,
    PaidAmount,
    Payment,
    PaymentStatus,
    PriorState,
    Severity,
    ValidationReport,
)
from acme_invoices.domain.settlement import quote
from acme_invoices.observability import log_event
from acme_invoices.ports import Ledger, PaymentGateway

logger = logging.getLogger(__name__)


def pay(
    run_id: str,
    invoice: ExtractedInvoice,
    report: ValidationReport,
    decision: ApprovalDecision,
    ledger: Ledger,
    gateway: PaymentGateway,
) -> tuple[Outcome, str]:
    """Recheck the approval, then pay what is still due. Return the outcome and its reason.

    The run must already be recorded, so that a crash here leaves something for a person to find.
    """
    key = invoice.key
    if decision.decision is not Decision.APPROVE:
        raise PaymentRefusedError("The invoice is not approved.")
    if report.worst is Severity.BLOCK:
        raise PaymentRefusedError("The invoice breaks a rule that nobody can override.")
    if report.worst is Severity.HOLD and not decision.by_person:
        raise PaymentRefusedError("The invoice has findings that a person must clear.")
    if key is None or not invoice.vendor_name or invoice.total is None or invoice.total <= 0:
        raise PaymentRefusedError("The invoice lacks a valid vendor, number or amount.")
    rate = USD if invoice.is_usd else report.rate
    history = ledger.history(key)
    due = quote(invoice, rate, history)
    if rate is None or due is None:
        raise PaymentRefusedError(f"There is no exchange rate for {invoice.currency}.")
    if any(prior.state is PriorState.PAYMENT_UNKNOWN for prior in history):
        return (
            Outcome.PENDING_REVIEW,
            "Another payment for this invoice number is unresolved. Settle it first.",
        )
    if due.earlier_payments and not decision.by_person:
        return (
            Outcome.PENDING_REVIEW,
            f"Another version was paid in the meantime. {due.explanation}",
        )

    actor = decision.decided_by
    reason = " ".join(part for part in (decision.reasoning, due.explanation) if part)
    payment = Payment(
        run_id=run_id,
        key=key,
        fingerprint=invoice.fingerprint,
        amount=PaidAmount(usd=due.due_usd, amount=due.due, currency=rate.currency),
    )
    if not ledger.begin_payment(payment, due.earlier_payments, actor, reason):
        return (
            Outcome.PENDING_REVIEW,
            "Someone else has just handled this invoice or another version of it. Look again.",
        )
    try:
        # If earlier payments cover everything, the run is closed without asking the bank.
        succeeded = due.due_usd == 0 or gateway.pay(invoice.vendor_name, due.due_usd)
        status = PaymentStatus.SUCCEEDED if succeeded else PaymentStatus.FAILED
        ledger.finish_payment(run_id, status, actor, reason)
    except Exception as error:  # the money may have moved, so never assume failure or retry
        log_event(logger, "payment_unknown", level=logging.ERROR, error=type(error).__name__)
        with contextlib.suppress(Exception):  # if this fails too, it stays PENDING, also unresolved
            ledger.finish_payment(run_id, PaymentStatus.UNKNOWN, "system", "No clear answer.")
        return Outcome.PENDING_REVIEW, "The payment result is unknown. Check with the bank."
    if not succeeded:
        return Outcome.FAILED, "The bank declined the payment."
    return Outcome.PAID, reason
