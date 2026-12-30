"""Stage 2: flag problems. This stage decides nothing.

Each rule is a function that yields findings. Add one to RULES to extend the checks.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal

from acme_invoices.domain.models import (
    ExtractedInvoice,
    Finding,
    PriorState,
    Severity,
    ValidationReport,
    item_key,
)
from acme_invoices.ports import Inventory, Ledger

TOLERANCE = Decimal("0.01")


@dataclass(frozen=True)
class Context:
    invoice: ExtractedInvoice
    computed_total: Decimal | None
    inventory: Inventory
    ledger: Ledger


Rule = Callable[[Context], Iterator[Finding]]


def _block(code: str, message: str) -> Finding:
    return Finding(code=code, severity=Severity.BLOCK, message=message)


def _hold(code: str, message: str) -> Finding:
    return Finding(code=code, severity=Severity.HOLD, message=message)


def required_fields(context: Context) -> Iterator[Finding]:
    invoice = context.invoice
    if not invoice.vendor_name:
        yield _block("MISSING_VENDOR", "The vendor is missing.")
    if not invoice.invoice_number:
        yield _block("MISSING_INVOICE_NUMBER", "The invoice number is missing.")
    if invoice.total is None:
        yield _block("MISSING_TOTAL", "The total is missing.")
    if not invoice.lines:
        yield _block("MISSING_LINES", "There are no line items.")


def positive_values(context: Context) -> Iterator[Finding]:
    for line in context.invoice.lines:
        if line.quantity <= 0:
            yield _block("INVALID_QUANTITY", f"{line.item} has a quantity of {line.quantity}.")
        if line.unit_price <= 0:
            yield _block("INVALID_PRICE", f"{line.item} has a price of {line.unit_price}.")
    if context.invoice.total is not None and context.invoice.total <= 0:
        yield _block("INVALID_TOTAL", f"The total is {context.invoice.total}.")


def stock(context: Context) -> Iterator[Finding]:
    """Compare the summed quantity of each item, since an item can span several lines."""
    names: dict[str, str] = {}
    quantities: dict[str, Decimal] = {}
    for line in context.invoice.lines:
        key = item_key(line.item)
        names.setdefault(key, line.item)
        quantities[key] = quantities.get(key, Decimal(0)) + line.quantity
    for key, quantity in quantities.items():
        name = names[key]
        available = context.inventory.stock_of(name)
        if available is None:
            yield _block("UNKNOWN_ITEM", f"{name} is not in the inventory.")
        elif available <= 0:
            yield _block("OUT_OF_STOCK", f"{name} has no stock.")
        elif quantity > available:
            yield _block("OVER_STOCK", f"{name}: {quantity} billed, {available} in stock.")


def arithmetic(context: Context) -> Iterator[Finding]:
    invoice = context.invoice
    for line in invoice.lines:
        if line.amount is not None and _differs(line.amount, line.quantity * line.unit_price):
            yield _block("LINE_MISMATCH", f"The amount for {line.item} does not add up.")
    items = sum((line.quantity * line.unit_price for line in invoice.lines), Decimal(0))
    if invoice.subtotal is not None and _differs(invoice.subtotal, items):
        yield _block("SUBTOTAL_MISMATCH", f"Subtotal is {invoice.subtotal}, expected {items:.2f}.")
    expected = context.computed_total
    if invoice.total is not None and expected is not None and _differs(invoice.total, expected):
        yield _block("TOTAL_MISMATCH", f"Total is {invoice.total}, expected {expected:.2f}.")


def currency(context: Context) -> Iterator[Finding]:
    if context.invoice.currency.upper() != "USD":
        yield _hold("FOREIGN_CURRENCY", f"The currency is {context.invoice.currency}, not USD.")


def due_date(context: Context) -> Iterator[Finding]:
    invoice = context.invoice
    if invoice.due_date is None:
        detail = f'"{invoice.due_date_raw}"' if invoice.due_date_raw else "missing"
        yield _hold("UNCLEAR_DUE_DATE", f"The due date is unclear: {detail}.")


def prior_invoices(context: Context) -> Iterator[Finding]:
    key = context.invoice.key
    history = context.ledger.history(key) if key else ()
    if any(prior.state is PriorState.PAYMENT_UNKNOWN for prior in history):
        yield _hold("PAYMENT_UNKNOWN", "An earlier payment was started and its result is unknown.")
    elif any(prior.fingerprint == context.invoice.fingerprint for prior in history):
        yield _block("DUPLICATE", "This invoice has already been paid or is under review.")
    elif history:
        yield _hold("REVISION", "A different version of this invoice is already on record.")


RULES: tuple[Rule, ...] = (
    required_fields,
    positive_values,
    stock,
    arithmetic,
    currency,
    due_date,
    prior_invoices,
)


def validate(
    invoice: ExtractedInvoice,
    inventory: Inventory,
    ledger: Ledger,
    rules: tuple[Rule, ...] = RULES,
) -> ValidationReport:
    """Run every rule, so the report lists all problems and not only the first."""
    context = Context(invoice, _computed_total(invoice), inventory, ledger)
    findings = tuple(finding for rule in rules for finding in rule(context))
    return ValidationReport(findings=findings, computed_total=context.computed_total)


def _computed_total(invoice: ExtractedInvoice) -> Decimal | None:
    if not invoice.lines:
        return None
    items = sum((line.quantity * line.unit_price for line in invoice.lines), Decimal(0))
    return items + (invoice.tax or Decimal(0)) + (invoice.shipping or Decimal(0))


def _differs(stated: Decimal, expected: Decimal) -> bool:
    return abs(stated - expected) > TOLERANCE
