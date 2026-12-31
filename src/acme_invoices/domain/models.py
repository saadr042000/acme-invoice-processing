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


def _bounded(number: Decimal) -> Decimal:
    """Reject values no invoice contains, such as 1e999999, which are costly to handle."""
    exponent = number.as_tuple().exponent
    if not isinstance(exponent, int) or abs(number) >= 10**12 or not -6 <= exponent <= 12:
        raise ValueError("number out of range")
    return number


def _invoice_number(text: str) -> str:
    """Write "1002", "INV 1002" and "inv-1002" the same way."""
    match = re.fullmatch(r"(?:INV)?[\s#-]*(\d+)", text, re.IGNORECASE)
    return f"INV-{match[1]}" if match else text.upper()


CleanText = Annotated[str, AfterValidator(_printable)]
Number = Annotated[Decimal, AfterValidator(_bounded)]
InvoiceNumber = Annotated[CleanText, AfterValidator(_invoice_number)]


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
    format: str  # file extension, such as ".pdf"
    sha256: str
    text: str


class LineItem(Record):
    item: CleanText
    quantity: Number
    unit_price: Number
    amount: Number | None = None
    note: CleanText | None = None


class CatalogueItem(Record):
    stock: int
    unit_price: Decimal | None  # in USD


class Correction(Record):
    """A scanning error repaired while reading, such as the letter O for a zero."""

    field: str
    original: CleanText
    corrected: CleanText


def item_key(name: str) -> str:
    """Ignore only case, spaces and hyphens. Similar names are not the same item."""
    return re.sub(r"[\s-]", "", name).casefold()


class ExtractedInvoice(Record):
    source_name: str
    source_sha256: str
    invoice_number: InvoiceNumber | None = None
    revision: CleanText | None = None
    vendor_name: CleanText | None = None
    vendor_note: CleanText | None = None  # such as "(formerly ...)"
    invoice_date: date | None = None
    due_date: date | None = None
    due_date_raw: CleanText | None = None
    currency: CleanText = "USD"
    lines: tuple[LineItem, ...] = ()
    subtotal: Number | None = None
    tax: Number | None = None
    shipping: Number | None = None
    total: Number | None = None
    payment_terms: CleanText | None = None
    notes: CleanText | None = None
    corrections: tuple[Correction, ...] = ()

    @property
    def key(self) -> tuple[str, str] | None:
        """Vendor and invoice number in comparable form, or None if either is missing."""
        vendor = re.sub(r"[\W_]", "", self.vendor_name or "").casefold()
        number = self.invoice_number or ""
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
