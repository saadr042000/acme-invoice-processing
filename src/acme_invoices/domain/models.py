"""Typed, immutable records passed between stages."""

import hashlib
import re
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict


def _printable(text: str) -> str:
    """Drop control characters so invoice text cannot affect a terminal or log."""
    return "".join(char for char in text if char.isprintable()).strip()


CleanText = Annotated[str, AfterValidator(_printable)]


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Severity(StrEnum):
    NOTE = "NOTE"
    HOLD = "HOLD"
    BLOCK = "BLOCK"


class Decision(StrEnum):
    APPROVE = "APPROVE"
    ESCALATE = "ESCALATE"
    REJECT = "REJECT"


class Outcome(StrEnum):
    PAID = "PAID"
    REJECTED = "REJECTED"
    PENDING_REVIEW = "PENDING_REVIEW"
    FAILED = "FAILED"


class Document(Record):
    name: str
    sha256: str
    text: str


class LineItem(Record):
    item: CleanText
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal | None = None


def item_key(name: str) -> str:
    """Ignore only case, spaces and hyphens. Similar names are not the same item."""
    return re.sub(r"[\s-]", "", name).casefold()


class ExtractedInvoice(Record):
    source_name: str
    source_sha256: str
    invoice_number: CleanText | None = None
    vendor_name: CleanText | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    due_date_raw: CleanText | None = None
    currency: CleanText = "USD"
    lines: tuple[LineItem, ...] = ()
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    shipping: Decimal | None = None
    total: Decimal | None = None
    payment_terms: CleanText | None = None
    notes: CleanText | None = None

    @property
    def key(self) -> tuple[str, str] | None:
        """Vendor and invoice number in comparable form, or None if either is missing."""
        vendor = re.sub(r"[\W_]", "", self.vendor_name or "").casefold()
        number = (self.invoice_number or "").upper()
        return (vendor, number) if vendor and number else None

    @property
    def fingerprint(self) -> str:
        """Identify the billed content, whatever file format it arrived in."""
        lines = sorted(
            (item_key(line.item), f"{line.quantity.normalize():f}", f"{line.unit_price:.2f}")
            for line in self.lines
        )
        total = None if self.total is None else f"{self.total:.2f}"
        return hashlib.sha256(repr((lines, self.currency, total)).encode()).hexdigest()


class Finding(Record):
    code: str
    severity: Severity
    message: str


class ValidationReport(Record):
    findings: tuple[Finding, ...]
    computed_total: Decimal | None

    @property
    def worst(self) -> Severity | None:
        order = list(Severity)
        return max((f.severity for f in self.findings), key=order.index, default=None)


class ApprovalCase(Record):
    """Everything the approval agents may see."""

    invoice: ExtractedInvoice
    report: ValidationReport
    allowed: Decision  # the most lenient decision the rules permit


class ApprovalDraft(Record):
    decision: Decision
    reasoning: str
    cited_findings: tuple[str, ...] = ()


class CritiqueRound(Record):
    draft: ApprovalDraft
    objections: tuple[str, ...]


class ApprovalDecision(Record):
    decision: Decision
    reasoning: str
    cited_findings: tuple[str, ...]
    critique_rounds: tuple[CritiqueRound, ...]
    decided_by: str
    policy_version: str


class PaymentStatus(StrEnum):
    PENDING = "PENDING"  # started, result unknown
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class PriorState(StrEnum):
    PAID = "PAID"
    IN_REVIEW = "IN_REVIEW"
    PAYMENT_UNKNOWN = "PAYMENT_UNKNOWN"


class PriorInvoice(Record):
    fingerprint: str
    state: PriorState


class RunResult(Record):
    run_id: str
    source_name: str
    outcome: Outcome
    reason: str
    invoice: ExtractedInvoice | None = None
    report: ValidationReport | None = None
    decision: ApprovalDecision | None = None
