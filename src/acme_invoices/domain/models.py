"""Typed, immutable records passed between stages."""

import hashlib
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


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
    category: str | None = None


class VendorStatus(StrEnum):
    ACTIVE = "ACTIVE"
    BLOCKED = "BLOCKED"


class Vendor(Record):
    """An entry in Acme's own vendor list. None means that nothing is agreed."""

    name: str
    status: VendorStatus
    currency: str | None
    payment_terms: str | None
    categories: tuple[str, ...]


class AgreedPrice(Record):
    unit_price: Decimal
    currency: str


def cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), ROUND_HALF_UP)


class ExchangeRate(Record):
    currency: str
    usd: Decimal = Field(gt=0)  # value of one unit
    as_of: date | None = None

    def to_usd(self, amount: Decimal) -> Decimal:
        return amount if self.currency == "USD" else cents(amount * self.usd)


USD = ExchangeRate(currency="USD", usd=Decimal(1))


class Correction(Record):
    """A scanning error repaired while reading, such as the letter O for a zero."""

    field: str
    original: CleanText
    corrected: CleanText


def item_key(name: str) -> str:
    """Ignore only case, spaces and hyphens. Similar names are not the same item."""
    return re.sub(r"[\s-]", "", name).casefold()


def vendor_key(name: str) -> str:
    return re.sub(r"[\W_]", "", name).casefold()


class ExtractedInvoice(Record):
    source_name: str
    source_sha256: str
    source_text: str = Field(default="", repr=False)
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
        vendor = vendor_key(self.vendor_name or "")
        number = self.invoice_number or ""
        return (vendor, number) if vendor and number else None

    @property
    def is_usd(self) -> bool:
        return self.currency.upper() == "USD"

    @property
    def computed_total(self) -> Decimal | None:
        """What the total should be, or None if there are no lines to add up."""
        if not self.lines:
            return None
        return self.computed_subtotal + (self.tax or 0) + (self.shipping or 0)

    @property
    def computed_subtotal(self) -> Decimal:
        return sum((line.quantity * line.unit_price for line in self.lines), Decimal(0))

    @property
    def due_date_from_terms(self) -> date | None:
        """The due date given by terms such as "Net 30". Other wording is not understood."""
        match = re.fullmatch(r"net (\d{1,3})(?: days)?", (self.payment_terms or "").lower())
        if match is None or self.invoice_date is None:
            return None
        return self.invoice_date + timedelta(days=int(match[1]))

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
    message: CleanText
    source: Literal["rule", "agent"] = "rule"


class ValidationReport(Record):
    findings: tuple[Finding, ...]
    computed_total: Decimal | None  # in the invoice's currency
    # None if the currency is not supported, or if saved by an older version.
    rate: ExchangeRate | None = None

    @property
    def worst(self) -> Severity | None:
        order = list(Severity)
        return max((f.severity for f in self.findings), key=order.index, default=None)


class ApprovalCase(Record):
    """Everything the approval agents may see."""

    invoice: ExtractedInvoice
    report: ValidationReport
    allowed: Decision  # the most lenient decision the rules permit
    needs_checklist: bool = False


class ChecklistItem(StrEnum):
    """What must hold before an agent may approve an invoice over the scrutiny limit."""

    VENDOR = "VENDOR"
    AMOUNT = "AMOUNT"
    ITEMS = "ITEMS"
    TERMS = "TERMS"
    PRESSURE = "PRESSURE"


class ChecklistAnswer(Record):
    item: ChecklistItem
    passed: bool
    evidence: CleanText


class ApprovalDraft(Record):
    decision: Decision
    reasoning: CleanText
    cited_findings: tuple[str, ...] = ()
    checklist: tuple[ChecklistAnswer, ...] = ()


class CritiqueRound(Record):
    draft: ApprovalDraft
    objections: tuple[CleanText, ...]


class ApprovalDecision(Record):
    decision: Decision
    reasoning: str
    cited_findings: tuple[str, ...]
    critique_rounds: tuple[CritiqueRound, ...]
    checklist: tuple[ChecklistAnswer, ...] = ()
    decided_by: str
    model: str  # which language model took part, or "offline"
    policy_version: str

    @property
    def by_person(self) -> bool:
        return self.decided_by.startswith("human:")


class PaymentStatus(StrEnum):
    PENDING = "PENDING"  # in progress, or interrupted by a crash
    UNKNOWN = "UNKNOWN"  # the bank gave no clear answer
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class VendorHistory(Record):
    paid: int
    rejected: int
    in_review: int


class PriorState(StrEnum):
    PAID = "PAID"
    IN_REVIEW = "IN_REVIEW"
    PAYMENT_UNKNOWN = "PAYMENT_UNKNOWN"


class PaidAmount(Record):
    usd: Decimal
    amount: Decimal  # the same amount in the currency of the invoice
    currency: str


class PriorInvoice(Record):
    fingerprint: str
    state: PriorState
    paid: PaidAmount | None = None  # only if the state is PAID


class Payment(Record):
    """A payment to make for one run."""

    run_id: str
    key: tuple[str, str]  # vendor and invoice number
    fingerprint: str
    amount: PaidAmount


class RunResult(Record):
    run_id: str
    source_name: str
    outcome: Outcome
    reason: str
    invoice: ExtractedInvoice | None = None
    report: ValidationReport | None = None
    decision: ApprovalDecision | None = None
    seconds: float | None = None  # how long the pipeline took

    @property
    def total_usd(self) -> Decimal | None:
        """The invoice total in USD, or None if it is missing or cannot be converted."""
        if self.invoice is None or self.invoice.total is None:
            return None
        rate = USD if self.invoice.is_usd else self.report.rate if self.report else None
        return rate.to_usd(self.invoice.total) if rate else None


class Need(StrEnum):
    """What a waiting invoice needs from a person."""

    DECISION = "DECISION"
    PAYMENT_CHECK = "PAYMENT_CHECK"  # a payment was started, and its result is not known


class WaitingInvoice(Record):
    run_id: str
    recorded_at: datetime
    source_name: str
    reason: str
    need: Need
    case: RunResult | None  # None if it was saved by an older version


class RunRecord(Record):
    """A saved run with its latest outcome, which a person may have changed since."""

    run_id: str
    recorded_at: datetime
    source_name: str
    outcome: Outcome
    reason: str
    seconds: float | None
    by_person: bool  # a person took part in the outcome
    paid_usd: Decimal  # what this run paid, which is less than the total for a revision
    case: RunResult | None  # as the pipeline left it, or None if saved by an older version


class Event(Record):
    at: datetime
    event: str
    actor: str
    reason: str
