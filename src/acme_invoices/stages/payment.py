"""Stage 4: pay an approved invoice once. No agent takes part."""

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
    """Recheck the approval, then pay. Return the outcome and the reason for it."""
    key, amount = invoice.key, invoice.total
    if decision.decision is not Decision.APPROVE:
        raise PaymentRefusedError("The invoice is not approved.")
    if report.worst in (Severity.BLOCK, Severity.HOLD):
        raise PaymentRefusedError("The invoice has unresolved findings.")
    if key is None or invoice.vendor_name is None or amount is None or amount <= 0:
        raise PaymentRefusedError("The invoice lacks a valid vendor, number or amount.")

    if not ledger.begin_payment(key, run_id, amount, invoice.fingerprint):
        return Outcome.PENDING_REVIEW, "A payment for this invoice already exists."
    try:
        succeeded = gateway.pay(invoice.vendor_name, amount)
        ledger.finish_payment(key, PaymentStatus.SUCCEEDED if succeeded else PaymentStatus.FAILED)
    except Exception as error:  # the money may have moved, so never assume failure or retry
        log_event(logger, "payment_unknown", level=logging.ERROR, error=type(error).__name__)
        return Outcome.PENDING_REVIEW, "The payment result is unknown. Check with the bank."
    if not succeeded:
        return Outcome.FAILED, "The bank declined the payment."
    return Outcome.PAID, decision.reasoning
