"""Turn text copied from a document into an invoice, repairing scanning errors."""

import re
from datetime import date
from decimal import Decimal

from pydantic import Field

from acme_invoices.domain.models import (
    Correction,
    Document,
    ExtractedInvoice,
    LineItem,
    Record,
)
from acme_invoices.domain.parsing import parse_date, parse_number

_CURRENCY_SYMBOLS = {"€": "EUR", "£": "GBP"}


class RawLine(Record):
    item: str = Field(description="Item name only, without any remark in brackets")
    quantity: str = Field(description="Quantity only, such as 12")
    unit_price: str = Field(description="Price of one unit, such as $250.00")
    amount: str | None = Field(default=None, description="Line total, if written")
    note: str | None = Field(default=None, description="Remark on this line, if any")


class RawInvoice(Record):
    """Values exactly as written in the document, or null when they are absent."""

    invoice_number: str | None = None
    revision: str | None = Field(default=None, description="Revision mark, such as R1")
    vendor_name: str | None = Field(default=None, description="Company that sent the invoice")
    vendor_note: str | None = Field(
        default=None, description='Remark beside the vendor name, such as "(formerly ...)"'
    )
    invoice_date: str | None = None
    due_date: str | None = None
    currency: str | None = Field(
        default=None, description="Three-letter code. The one field that need not be a copy"
    )
    lines: tuple[RawLine, ...] = ()
    subtotal: str | None = None
    tax: str | None = Field(default=None, description="Tax amount, not the percentage")
    shipping: str | None = None
    total: str | None = Field(default=None, description="Final amount to pay")
    payment_terms: str | None = Field(default=None, description="Such as Net 30")
    notes: str | None = Field(default=None, description="Free text notes to the customer")


class UnclearValueError(ValueError):
    def __init__(self, field: str) -> None:
        super().__init__(f"unclear value: {field}")
        self.field = field


def to_invoice(document: Document, raw: RawInvoice) -> ExtractedInvoice:
    """Raise UnclearValueError for an unreadable amount. Unclear dates are left empty."""
    corrections: list[Correction] = []
    currency = (raw.currency or "USD").strip().upper()
    symbols: set[str] = set()

    def record(field: str, original: str, corrected: str) -> None:
        if original != corrected:
            corrections.append(Correction(field=field, original=original, corrected=corrected))

    def number(field: str, text: str) -> Decimal:
        nonlocal currency
        repaired = re.sub("O", "0", text, flags=re.IGNORECASE)
        plain = repaired
        symbols.update(char for char in plain if char in "$€£")
        if len(symbols) > 1:  # one invoice in two currencies cannot be added up
            raise UnclearValueError(field)
        for symbol, code in _CURRENCY_SYMBOLS.items():
            if symbol in plain:
                currency, plain = code, plain.replace(symbol, "")
        try:
            value = parse_number(plain)
        except ValueError as error:
            raise UnclearValueError(field) from error
        record(field, text, repaired)
        return value

    def amount(field: str, text: str | None) -> Decimal | None:
        return number(field, text) if text else None

    def day(field: str, text: str | None) -> date | None:
        repaired = re.sub(r"(?<=\d)O|O(?=\d)", "0", text or "", flags=re.IGNORECASE)
        parsed = parse_date(repaired)
        if parsed:
            record(field, text or "", repaired)
        return parsed

    lines = tuple(
        LineItem(
            item=line.item,
            quantity=number(f"line {position} quantity", line.quantity),
            unit_price=number(f"line {position} price", line.unit_price),
            amount=amount(f"line {position} amount", line.amount),
            note=line.note,
        )
        for position, line in enumerate(raw.lines, start=1)
    )
    fields = {
        "invoice_date": day("date", raw.invoice_date),
        "due_date": day("due date", raw.due_date),
        "subtotal": amount("subtotal", raw.subtotal),
        "tax": amount("tax", raw.tax),
        "shipping": amount("shipping", raw.shipping),
        "total": amount("total", raw.total),
    }
    return ExtractedInvoice.model_validate(
        {
            "source_name": document.name,
            "source_sha256": document.sha256,
            "source_text": document.text,
            "invoice_number": raw.invoice_number,
            "revision": raw.revision,
            "vendor_name": raw.vendor_name,
            "vendor_note": raw.vendor_note,
            "due_date_raw": raw.due_date,
            "currency": currency,
            "lines": lines,
            "payment_terms": raw.payment_terms,
            "notes": raw.notes,
            "corrections": tuple(corrections),
            **fields,
        }
    )
