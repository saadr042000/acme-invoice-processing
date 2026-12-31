"""Agent roles played by fixed rules. No language model is involved."""

import re
from datetime import date
from decimal import Decimal

from pydantic import ValidationError

from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.models import (
    ApprovalCase,
    ApprovalDraft,
    Correction,
    Decision,
    Document,
    ExtractedInvoice,
    LineItem,
    Severity,
)
from acme_invoices.domain.parsing import parse_date, parse_number
from acme_invoices.domain.policy import stricter_of

_LABELS = {
    "number": r"invoice (?:number|no|#)|inv (?:no|#)|invoice",
    "vendor": r"vendor|vndr",
    "from": r"from",
    "date": r"(?:invoice )?date|dt",
    "due": r"due (?:date|dt)|due",
    "subtotal": r"subtotal",
    "tax": r"(?:sales )?tax(?: \([\d.]+%\))?",
    "shipping": r"shipping",
    "total": r"total amount|grand total|total|amt",
    "terms": r"payment terms|pymnt terms|terms",
    "currency": r"currency",
    "notes": r"notes?",
    "items": r"items ordered|items|itms",
    "other": r"bill to|to|subject",
}
_LABEL = re.compile(
    r"(?<!\S)(?:"
    + "|".join(f"(?P<{name}>{pattern})" for name, pattern in _LABELS.items())
    + r")\.?:(?=\s|$)",
    re.IGNORECASE,
)
_AFTER_ITEMS = {"subtotal", "tax", "shipping", "total", "terms", "notes"}
_TITLE = re.compile(r"invoice #\s*(\S+)", re.IGNORECASE)
_TABLE_HEADER = re.compile(r"(?:item|description) qty\b.*", re.IGNORECASE)

# Quantities and amounts may contain the letter O in place of a zero.
_QTY = r"(?P<qty>-?[\dO]*\d[\dO]*)"
_LINE = re.compile(
    rf"(?:- )?(?P<item>\S.*?) (?:qty:? ?|x){_QTY} "
    r"(?:unit price: |@ )?(?P<price>-?\$\S+)(?: ea| each)?",
    re.IGNORECASE,
)
_TABLE_LINE = re.compile(
    rf"(?P<item>\S.*?) {_QTY} (?P<price>-?\$\S+) (?P<amount>-?\$\S+)(?: (?P<note>\S.*))?",
    re.IGNORECASE,
)
_MAX_LINE_LENGTH = 500


class OfflineExtractor:
    """Read common text layouts with patterns. Refuse anything unclear or contradictory."""

    def extract(self, document: Document) -> ExtractedInvoice:
        rows = [" ".join(row.split()) for row in document.text.splitlines()]
        if any(len(row) > _MAX_LINE_LENGTH for row in rows):
            raise IngestionError("The document has an unreasonably long line.")
        reading = _Reading()
        for row in rows:
            reading.add(row)
        if not reading.lines:
            raise IngestionError("Offline mode cannot read this layout: no line items found.")
        try:
            return reading.invoice(document)
        except ValidationError as error:
            raise IngestionError("The document contains impossible values.") from error


class _Reading:
    """What has been understood so far, reading from top to bottom."""

    def __init__(self) -> None:
        self.fields: dict[str, str] = {}
        self.lines: list[LineItem] = []
        self.corrections: list[Correction] = []
        self.vendor_note: str | None = None
        self._in_items = False
        self._open_field: str | None = None  # the field that a following line may continue

    def add(self, row: str) -> None:
        if self._in_items and not self._ends_items(row):
            self._add_item(row)
        elif labels := list(_LABEL.finditer(row)):
            self._add_labels(row, labels)
        elif title := _TITLE.fullmatch(row):
            self._set("number", title[1])
        elif _TABLE_HEADER.fullmatch(row):
            self._in_items = True
        elif not row:
            self._open_field = None
        elif self._open_field == "notes":
            self.fields["notes"] += f" {row}"
        elif self._open_field in ("vendor", "from") and row.startswith("("):
            self.vendor_note = row

    def _ends_items(self, row: str) -> bool:
        label = _LABEL.match(row)
        return label is not None and label.lastgroup in _AFTER_ITEMS

    def _add_labels(self, row: str, labels: list[re.Match[str]]) -> None:
        self._in_items = False
        for position, label in enumerate(labels):
            name = label.lastgroup or ""
            is_last = position == len(labels) - 1
            end = len(row) if is_last or name == "notes" else labels[position + 1].start()
            value = row[label.end() : end].strip()
            self._open_field = name
            if name == "items":
                self._in_items = True
            elif name != "other" and value:
                self._set(name, value)
            if name == "notes":  # the rest of the line is free text, whatever it says
                break

    def _set(self, name: str, value: str) -> None:
        if self.fields.setdefault(name, value) != value:
            raise IngestionError("The document gives two different values for one field.")

    def _add_item(self, row: str) -> None:
        if not row.strip("- "):  # blank, or a dashed rule
            return
        match = _TABLE_LINE.fullmatch(row) or _LINE.fullmatch(row)
        if match is None:
            raise IngestionError("Offline mode cannot read this layout: unclear item line.")
        parts = match.groupdict()
        item, note = parts["item"], parts.get("note")
        if labelled := re.fullmatch(r"(.+?) \((.+)\)", item):
            item, note = labelled[1], note or labelled[2]
        field = f"line {len(self.lines) + 1}"
        amount = parts.get("amount")
        try:
            self.lines.append(
                LineItem(
                    item=item,
                    quantity=self._number(f"{field} quantity", parts["qty"]),
                    unit_price=self._number(f"{field} price", parts["price"]),
                    amount=self._number(f"{field} amount", amount) if amount else None,
                    note=note,
                )
            )
        except ValidationError as error:
            raise IngestionError("The document contains impossible values.") from error

    def _number(self, field: str, text: str) -> Decimal:
        repaired = re.sub("O", "0", text, flags=re.IGNORECASE)
        try:
            number = parse_number(repaired)
        except ValueError as error:
            raise IngestionError("Offline mode cannot read an amount on this invoice.") from error
        self._note_repair(field, text, repaired)
        return number

    def _amount(self, name: str) -> Decimal | None:
        value = self.fields.get(name)
        return None if value is None else self._number(name, value)

    def _date(self, name: str) -> date | None:
        text = self.fields.get(name, "")
        repaired = re.sub(r"(?<=\d)O|O(?=\d)", "0", text, flags=re.IGNORECASE)
        parsed = parse_date(repaired)
        if parsed:
            self._note_repair(name, text, repaired)
        return parsed

    def _note_repair(self, field: str, original: str, corrected: str) -> None:
        if original != corrected:
            self.corrections.append(Correction(field=field, original=original, corrected=corrected))

    def invoice(self, document: Document) -> ExtractedInvoice:
        sender = self.fields.get("from", "")
        dates = {name: self._date(name) for name in ("date", "due")}
        amounts = {name: self._amount(name) for name in ("subtotal", "tax", "shipping", "total")}
        return ExtractedInvoice(
            source_name=document.name,
            source_sha256=document.sha256,
            invoice_number=self.fields.get("number"),
            # "From:" names the vendor on a letterhead, but the sender in an email.
            vendor_name=self.fields.get("vendor") or (None if "@" in sender else sender or None),
            vendor_note=self.vendor_note,
            invoice_date=dates["date"],
            due_date=dates["due"],
            due_date_raw=self.fields.get("due"),
            currency=self.fields.get("currency", "USD"),
            lines=tuple(self.lines),
            subtotal=amounts["subtotal"],
            tax=amounts["tax"],
            shipping=amounts["shipping"],
            total=amounts["total"],
            payment_terms=self.fields.get("terms"),
            notes=self.fields.get("notes"),
            corrections=tuple(self.corrections),
        )


class OfflineApprover:
    """Follow the rules, but send an invoice to a person when unusual points add up."""

    def draft(self, case: ApprovalCase, objections: tuple[str, ...]) -> ApprovalDraft:
        order = list(Severity)
        findings = sorted(
            case.report.findings, key=lambda finding: order.index(finding.severity), reverse=True
        )
        details = " ".join(finding.message for finding in findings)
        decision = case.allowed
        if decision is not Decision.APPROVE:
            reasoning = details or "No problems found, but the amount needs a person's review."
        elif not findings:
            reasoning = "All checks passed: items are in stock and the total is correct."
        elif len({finding.code for finding in findings}) == 1:
            reasoning = f"Approved with one minor point: {details}"
        else:
            decision = Decision.ESCALATE
            reasoning = f"Several unusual points together need a person's review: {details}"
        return ApprovalDraft(
            decision=decision,
            reasoning=reasoning,
            cited_findings=tuple(finding.code for finding in findings),
        )


class OfflineCritic:
    """Check that a draft covers every finding and stays within the rules."""

    def review(self, case: ApprovalCase, draft: ApprovalDraft) -> tuple[str, ...]:
        codes = {finding.code for finding in case.report.findings}
        cited = set(draft.cited_findings)
        objections = [f"Finding not addressed: {code}." for code in sorted(codes - cited)]
        objections += [f"No such finding: {code}." for code in sorted(cited - codes)]
        if stricter_of(draft.decision, case.allowed) is not draft.decision:
            objections.append(f"The rules allow at most {case.allowed}.")
        if not draft.reasoning.strip():
            objections.append("No reasoning given.")
        return tuple(objections)
