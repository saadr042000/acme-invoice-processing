"""Stage 4: pay an approved invoice once. No agent takes part."""

import contextlib
import logging

from acme_invoices.domain.errors import PaymentRefusedError
from acme_invoices.domain.models import (
    ApprovalDecision,
    Decision,
    ExtractedInvoice,
    Outcome,
    PaymentStatus,
    Severity,
    ValidationReport,
)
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
    """Recheck the approval, then pay. Return the outcome and the reason for it.

    The run must already be recorded, so that a crash here leaves something for a person to find.
    """
    key, amount = invoice.key, invoice.total
    if decision.decision is not Decision.APPROVE:
        raise PaymentRefusedError("The invoice is not approved.")
    if report.worst is Severity.BLOCK:
        raise PaymentRefusedError("The invoice breaks a rule that nobody can override.")
    if report.worst is Severity.HOLD and not decision.by_person:
        raise PaymentRefusedError("The invoice has findings that a person must clear.")
    if key is None or invoice.vendor_name is None or amount is None or amount <= 0:
        raise PaymentRefusedError("The invoice lacks a valid vendor, number or amount.")
    if not invoice.is_usd:
        raise PaymentRefusedError(
            f"Only USD can be paid, and this invoice is in {invoice.currency}."
        )

    actor, reason = decision.decided_by, decision.reasoning
    if not ledger.begin_payment(run_id, key, amount, invoice.fingerprint, actor, reason):
        return (
            Outcome.PENDING_REVIEW,
            "This invoice number was already paid, or its payment is unresolved. "
            "Reject this copy, or settle the other payment first.",
        )
    try:
        succeeded = gateway.pay(invoice.vendor_name, amount)
        status = PaymentStatus.SUCCEEDED if succeeded else PaymentStatus.FAILED
        ledger.finish_payment(run_id, status, actor, reason)
    except Exception as error:  # the money may have moved, so never assume failure or retry
        log_event(logger, "payment_unknown", level=logging.ERROR, error=type(error).__name__)
        with contextlib.suppress(Exception):  # if this fails too, it stays PENDING, also unresolved
            ledger.finish_payment(run_id, PaymentStatus.UNKNOWN, "system", "No clear answer.")
        return Outcome.PENDING_REVIEW, "The payment result is unknown. Check with the bank."
    if not succeeded:
        return Outcome.FAILED, "The bank declined the payment."
    return Outcome.PAID, decision.reasoning
