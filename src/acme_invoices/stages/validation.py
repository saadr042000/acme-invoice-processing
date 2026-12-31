"""Stage 2: flag problems. This stage decides nothing.

Each rule is a function that yields findings. Add one to RULES to extend the checks.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal

from acme_invoices.domain.models import (
    USD,
    ExchangeRate,
    ExtractedInvoice,
    Finding,
    PriorState,
    Severity,
    ValidationReport,
    VendorStatus,
    item_key,
    vendor_key,
)
from acme_invoices.domain.policy import Policy
from acme_invoices.domain.settlement import quote
from acme_invoices.ports import ExchangeRates, Investigator, Ledger, ReferenceData

TOLERANCE = Decimal("0.01")


@dataclass(frozen=True)
class Context:
    invoice: ExtractedInvoice
    inventory: ReferenceData
    ledger: Ledger
    policy: Policy
    rate: ExchangeRate | None  # None if the currency is not supported

    @property
    def total_usd(self) -> Decimal | None:
        total = self.invoice.total
        return None if total is None or self.rate is None else self.rate.to_usd(total)


Rule = Callable[[Context], Iterator[Finding]]


def _block(code: str, message: str) -> Finding:
    return Finding(code=code, severity=Severity.BLOCK, message=message)


def _hold(code: str, message: str) -> Finding:
    return Finding(code=code, severity=Severity.HOLD, message=message)


def _note(code: str, message: str) -> Finding:
    return Finding(code=code, severity=Severity.NOTE, message=message)


def required_fields(context: Context) -> Iterator[Finding]:
    invoice = context.invoice
    if not vendor_key(invoice.vendor_name or ""):
        yield _block("MISSING_VENDOR", "The vendor is missing.")
    if not invoice.invoice_number:
        yield _block("MISSING_INVOICE_NUMBER", "The invoice number is missing.")
    if invoice.total is None:
        yield _block("MISSING_TOTAL", "The total is missing.")
    if not invoice.lines:
        yield _block("MISSING_LINES", "There are no line items.")


def vendor(context: Context) -> Iterator[Finding]:
    """Compare the vendor with Acme's own list."""
    invoice = context.invoice
    name = invoice.vendor_name or ""
    if not vendor_key(name):
        return  # already flagged by another rule
    known = context.inventory.vendor(name)
    if known is None:
        similar = context.inventory.similar_vendors(name)
        hint = f" A similar name is {similar[0]}." if similar else ""
        yield _hold("UNKNOWN_VENDOR", f"{name} is not on the vendor list.{hint}")
        return
    if known.status is VendorStatus.BLOCKED:
        yield _block("VENDOR_BLOCKED", f"{name} is blocked on the vendor list.")
    if known.currency and known.currency != invoice.currency.upper():
        yield _note("VENDOR_CURRENCY", f"{name} bills in {known.currency}, not {invoice.currency}.")
    if known.payment_terms and invoice.payment_terms:
        agreed, stated = known.payment_terms, invoice.payment_terms
        if agreed.casefold() != " ".join(stated.split()).casefold():
            yield _note("VENDOR_TERMS", f"The terms are {stated}, but {agreed} was agreed.")


def item_categories(context: Context) -> Iterator[Finding]:
    """A vendor billing for something it does not normally supply may be a mistake."""
    known = context.inventory.vendor(context.invoice.vendor_name or "")
    if known is None or not known.categories:
        return
    for name in {item_key(line.item): line.item for line in context.invoice.lines}.values():
        found = context.inventory.find(name)
        if found and found.category and found.category not in known.categories:
            yield _note(
                "VENDOR_CATEGORY",
                f"{name} is in {found.category}, but {known.name} supplies "
                f"{', '.join(known.categories)}.",
            )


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
        found = context.inventory.find(name)
        if found is None:
            yield _block("UNKNOWN_ITEM", f"{name} is not in the inventory.")
        elif found.stock <= 0:
            yield _block("OUT_OF_STOCK", f"{name} has no stock.")
        elif quantity > found.stock:
            yield _block("OVER_STOCK", f"{name}: {quantity} billed, {found.stock} in stock.")


def prices(context: Context) -> Iterator[Finding]:
    """Compare with the price agreed with the vendor, or else with the catalogue, in USD."""
    invoice, rate, policy = context.invoice, context.rate, context.policy
    if rate is None:
        return  # already flagged by another rule
    billed = {(item_key(line.item), line.unit_price): line.item for line in invoice.lines}
    for (_, price), name in billed.items():
        found = context.inventory.find(name)
        if found is None or price <= 0:
            continue  # already flagged by another rule
        agreed = context.inventory.agreed_price(invoice.vendor_name or "", name)
        if agreed and agreed.currency == rate.currency:
            actual, expected, note_above = price, agreed.unit_price, Decimal(0)
            source = "agreed price"
        elif found.unit_price:
            actual, expected = rate.to_usd(price), found.unit_price
            note_above, source = policy.price_note_above, "catalogue price"
        else:
            yield _note("NO_CATALOGUE_PRICE", f"{name} has no catalogue price to compare with.")
            continue
        change = (actual - expected) / expected
        detail = f"{name} is billed at {actual:.2f}, {source} {expected:.2f}."
        if change > policy.price_hold_above:
            yield _hold("PRICE_TOO_HIGH", detail)
        elif abs(change) > note_above:
            yield _note("PRICE_DIFFERS", detail)


def arithmetic(context: Context) -> Iterator[Finding]:
    invoice = context.invoice
    for line in invoice.lines:
        if line.amount is not None and _differs(line.amount, line.quantity * line.unit_price):
            yield _block("LINE_MISMATCH", f"The amount for {line.item} does not add up.")
    items = invoice.computed_subtotal
    if invoice.subtotal is not None and _differs(invoice.subtotal, items):
        yield _block("SUBTOTAL_MISMATCH", f"Subtotal is {invoice.subtotal}, expected {items:.2f}.")
    expected = invoice.computed_total
    if invoice.total is not None and expected is not None and _differs(invoice.total, expected):
        yield _block("TOTAL_MISMATCH", f"Total is {invoice.total}, expected {expected:.2f}.")


def currency(context: Context) -> Iterator[Finding]:
    """A person confirms converted amounts, because the stored rate may be out of date."""
    invoice, rate = context.invoice, context.rate
    if invoice.is_usd:
        return
    if rate is None:
        supported = ", ".join(("USD", *context.policy.convertible))
        yield _block(
            "UNSUPPORTED_CURRENCY", f"{invoice.currency} cannot be paid, only {supported}."
        )
        return
    amount = quote(invoice, rate, ())
    detail = amount.explanation if amount else f"The currency is {invoice.currency}, not USD."
    yield _hold("FOREIGN_CURRENCY", detail)


def due_date(context: Context) -> Iterator[Finding]:
    invoice = context.invoice
    if invoice.due_date is None:
        detail = f'"{invoice.due_date_raw}"' if invoice.due_date_raw else "missing"
        yield _hold("UNCLEAR_DUE_DATE", f"The due date is unclear: {detail}.")


def payment_terms(context: Context) -> Iterator[Finding]:
    """Compare the due date with terms such as "Net 30". Other wording is not checked."""
    invoice = context.invoice
    expected = invoice.due_date_from_terms
    if expected is None or invoice.due_date is None:
        return
    if abs((invoice.due_date - expected).days) > context.policy.due_date_tolerance_days:
        yield _note(
            "TERMS_MISMATCH",
            f"The due date is {invoice.due_date}, but the terms give {expected}.",
        )


def near_limit(context: Context) -> Iterator[Finding]:
    """Amounts just under the scrutiny limit can be a way to avoid it."""
    total, policy = context.total_usd, context.policy
    if total is not None and policy.near_limit_from <= total <= policy.scrutiny_limit:
        yield _note(
            "NEAR_LIMIT", f"The total is at or just under the {policy.scrutiny_limit:,} limit."
        )


def scanning_errors(context: Context) -> Iterator[Finding]:
    if fields := [correction.field for correction in context.invoice.corrections]:
        yield _note("SCAN_CORRECTED", f"Scanning errors were repaired in: {', '.join(fields)}.")


def prior_invoices(context: Context) -> Iterator[Finding]:
    key = context.invoice.key
    history = context.ledger.history(key) if key else ()
    same = {prior.state for prior in history if prior.fingerprint == context.invoice.fingerprint}
    if any(prior.state is PriorState.PAYMENT_UNKNOWN for prior in history):
        yield _hold("PAYMENT_UNKNOWN", "An earlier payment was started and its result is unknown.")
    elif PriorState.PAID in same:
        yield _block("DUPLICATE", "This invoice has already been paid.")
    elif same:
        yield _block("DUPLICATE", "This invoice is already waiting for review.")
    elif history:
        due = quote(context.invoice, context.rate, history)
        if due and due.earlier_payments:
            detail = f"A different version of this invoice was paid. {due.explanation}"
        else:
            detail = "A different version of this invoice is also waiting for review."
        yield _hold("REVISION", detail)
    elif context.invoice.revision:
        yield _note("REVISION_ONLY", "This is a revision, but no original is on record.")


RULES: tuple[Rule, ...] = (
    required_fields,
    vendor,
    item_categories,
    positive_values,
    stock,
    prices,
    arithmetic,
    currency,
    due_date,
    payment_terms,
    near_limit,
    scanning_errors,
    prior_invoices,
)


def validate(
    invoice: ExtractedInvoice,
    inventory: ReferenceData,
    ledger: Ledger,
    policy: Policy,
    rules: tuple[Rule, ...] = RULES,
) -> ValidationReport:
    """Run every rule, so the report lists all problems and not only the first."""
    rate = conversion_rate(invoice, inventory, policy)
    context = Context(invoice, inventory, ledger, policy, rate)
    findings = tuple(finding for rule in rules for finding in rule(context))
    return ValidationReport(findings=findings, computed_total=invoice.computed_total, rate=rate)


def conversion_rate(
    invoice: ExtractedInvoice, rates: ExchangeRates, policy: Policy
) -> ExchangeRate | None:
    if invoice.is_usd:
        return USD
    currency = invoice.currency.upper()
    return rates.rate(currency) if currency in policy.convertible else None


def add_investigation(
    invoice: ExtractedInvoice, report: ValidationReport, investigator: Investigator
) -> ValidationReport:
    """Add the investigator's concerns. It cannot remove findings or block an invoice."""
    concerns = tuple(
        finding.model_copy(
            update={
                "source": "agent",
                "severity": Severity.HOLD
                if finding.severity is Severity.BLOCK
                else finding.severity,
            }
        )
        for finding in investigator.investigate(invoice, report)
    )
    return report.model_copy(update={"findings": report.findings + concerns})


def _differs(stated: Decimal, expected: Decimal) -> bool:
    return abs(stated - expected) > TOLERANCE
