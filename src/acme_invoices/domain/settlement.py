"""Work out what approving an invoice would pay, after conversion and earlier payments."""

from decimal import Decimal

from acme_invoices.domain.models import (
    ExchangeRate,
    ExtractedInvoice,
    PriorInvoice,
    PriorState,
    Record,
    cents,
)

ZERO = Decimal(0)


class Quote(Record):
    due: Decimal  # in the invoice's currency, never below zero
    due_usd: Decimal
    earlier_payments: int
    explanation: str  # empty for a first payment in USD


def quote(
    invoice: ExtractedInvoice, rate: ExchangeRate | None, history: tuple[PriorInvoice, ...]
) -> Quote | None:
    """Return the part of the total that is still unpaid, or None if it cannot be worked out.

    Another version of the same invoice may have been paid. Only the difference is due then.
    """
    total = invoice.total
    if total is None or total <= 0 or rate is None or rate.currency != invoice.currency.upper():
        return None
    payments = [prior.paid for prior in history if prior.state is PriorState.PAID and prior.paid]
    paid_usd = sum((payment.usd for payment in payments), ZERO)
    if all(payment.currency == rate.currency for payment in payments):
        # Subtract before converting, so that a new exchange rate does not change the difference.
        open_amount = total - sum((payment.amount for payment in payments), ZERO)
        open_usd = rate.to_usd(open_amount)
    else:
        open_usd = rate.to_usd(total) - paid_usd
        open_amount = cents(open_usd / rate.usd)

    parts = []
    if rate.currency != "USD":
        parts.append(
            f"{total:,.2f} {rate.currency} is {rate.to_usd(total):,.2f} USD "
            f"(1 {rate.currency} = {rate.usd} USD, rate of {rate.as_of})."
        )
    if payments:
        parts.append(f"{paid_usd:,.2f} USD was already paid for this invoice number.")
        if open_usd > 0:
            parts.append(f"The difference is {open_usd:,.2f} USD.")
        elif open_usd == 0:
            parts.append("Nothing more is due.")
        else:
            parts.append(
                f"That is {-open_usd:,.2f} USD more than this version, so nothing is due. "
                "Ask the vendor for a credit."
            )
    return Quote(
        due=max(open_amount, ZERO),
        due_usd=max(open_usd, ZERO),
        earlier_payments=len(payments),
        explanation=" ".join(parts),
    )
