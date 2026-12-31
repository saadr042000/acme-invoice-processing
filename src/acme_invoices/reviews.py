"""Let a person finish an invoice that the pipeline left waiting.

The ledger keeps the full case, so approving continues at the payment stage. Nothing is read or
judged again, and no language model is needed.
"""

import logging

from acme_invoices.domain.errors import ReviewError
from acme_invoices.domain.models import (
    ApprovalDecision,
    Decision,
    ExtractedInvoice,
    Need,
    Outcome,
    PriorState,
    ValidationReport,
    WaitingInvoice,
)
from acme_invoices.observability import log_event, run_id
from acme_invoices.ports import Ledger, PaymentGateway
from acme_invoices.stages.payment import pay

logger = logging.getLogger(__name__)

MIN_ID_LENGTH = 6
MAX_TEXT = 1000


class ReviewDesk:
    def __init__(self, ledger: Ledger, gateway: PaymentGateway) -> None:
        self._ledger = ledger
        self._gateway = gateway

    def waiting(self) -> tuple[WaitingInvoice, ...]:
        return self._ledger.waiting()

    def obstacle(self, waiting: WaitingInvoice) -> str | None:
        """Why approving would be refused, for display. Payment makes its own checks."""
        if waiting.case is None or waiting.case.invoice is None:
            return "it was saved by an older version"
        invoice = waiting.case.invoice
        if not invoice.is_usd:
            return f"only USD can be paid, not {invoice.currency}"
        states = {prior.state for prior in self._ledger.history(invoice.key)} if invoice.key else ()
        if PriorState.PAID in states:
            return "this invoice number was already paid"
        if PriorState.PAYMENT_UNKNOWN in states:
            return "another payment for this invoice number is unresolved"
        return None

    def approve(self, review_id: str, reviewer: str, reason: str) -> tuple[Outcome, str]:
        """Pay the invoice in the reviewer's name. If that fails, it stays in the queue."""
        actor, reason = _person(reviewer), _text(reason, "reason")
        waiting = self._find(review_id, Need.DECISION)
        invoice, report, agent_decision = _case(waiting)
        decision = agent_decision.model_copy(
            update={"decision": Decision.APPROVE, "reasoning": reason, "decided_by": actor}
        )
        token = run_id.set(waiting.run_id)
        try:
            outcome, message = pay(
                waiting.run_id, invoice, report, decision, self._ledger, self._gateway
            )
            log_event(logger, "review", decision=Decision.APPROVE, outcome=outcome)
        finally:
            run_id.reset(token)
        return outcome, message

    def reject(self, review_id: str, reviewer: str, reason: str) -> None:
        actor, reason = _person(reviewer), _text(reason, "reason")
        waiting = self._find(review_id, Need.DECISION)
        if not self._ledger.reject(waiting.run_id, actor, reason):
            raise ReviewError("Someone else has just handled this invoice.")
        self._log(waiting, Decision.REJECT)

    def confirm_payment(self, review_id: str, reviewer: str, reason: str, *, paid: bool) -> None:
        """Record what the bank says about an interrupted payment.

        If it was not paid, the invoice stays in the queue and can be approved again.
        """
        actor, reason = _person(reviewer), _text(reason, "reason")
        waiting = self._find(review_id, Need.PAYMENT_CHECK)
        if not self._ledger.settle_payment(waiting.run_id, paid=paid, actor=actor, reason=reason):
            raise ReviewError("This payment may still be in progress. Try again in 5 minutes.")
        self._log(waiting, "PAID" if paid else "NOT_PAID")

    def _find(self, review_id: str, need: Need) -> WaitingInvoice:
        if len(review_id) < MIN_ID_LENGTH:
            raise ReviewError(f"Give at least {MIN_ID_LENGTH} characters of the review ID.")
        matches = [w for w in self._ledger.waiting() if w.run_id.startswith(review_id.lower())]
        if len(matches) != 1:
            problem = "More than one invoice" if matches else "Nothing"
            raise ReviewError(f"{problem} is waiting under that ID.")
        if matches[0].need is not need:
            raise ReviewError(
                "Its payment result is unknown. Check with the bank, then confirm paid or not paid."
                if need is Need.DECISION
                else "This invoice has no unknown payment. Approve or reject it."
            )
        return matches[0]

    def _log(self, waiting: WaitingInvoice, decision: str) -> None:
        token = run_id.set(waiting.run_id)
        log_event(logger, "review", decision=decision)
        run_id.reset(token)


def _case(
    waiting: WaitingInvoice,
) -> tuple[ExtractedInvoice, ValidationReport, ApprovalDecision]:
    case = waiting.case
    if case is None or case.invoice is None or case.report is None or case.decision is None:
        raise ReviewError(
            "This invoice was saved by an older version. Reject it, then process its file again."
        )
    return case.invoice, case.report, case.decision


def _person(name: str) -> str:
    return f"human:{_text(name, 'reviewer')}"


def _text(value: str, name: str) -> str:
    cleaned = "".join(char for char in value if char.isprintable()).strip()
    if not cleaned or len(cleaned) > MAX_TEXT:
        raise ReviewError(f"Give a {name} of 1 to {MAX_TEXT} characters.")
    return cleaned
