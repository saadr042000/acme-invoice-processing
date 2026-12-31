"""Agent roles played by fixed rules. No language model is involved."""

import re

from pydantic import ValidationError

from acme_invoices.agents.checks import basic_objections
from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.extraction import RawInvoice, RawLine, UnclearValueError, to_invoice
from acme_invoices.domain.models import (
    ApprovalCase,
    ApprovalDraft,
    ChecklistAnswer,
    ChecklistItem,
    CritiqueRound,
    Decision,
    Document,
    ExtractedInvoice,
    Finding,
    Severity,
    ValidationReport,
)
from acme_invoices.domain.policy import checklist_passed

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
    r"(?:unit price: |@ )?(?P<price>-?[$€£]\S+)(?: ea| each)?",
    re.IGNORECASE,
)
_TABLE_LINE = re.compile(
    rf"(?P<item>\S.*?) {_QTY} (?P<price>-?[$€£]\S+) (?P<amount>-?[$€£]\S+)(?: (?P<note>\S.*))?",
    re.IGNORECASE,
)
_MAX_LINE_LENGTH = 500


class OfflineExtractor:
    """Read common text layouts with patterns. Refuse anything unclear or contradictory."""

    def extract(self, document: Document) -> ExtractedInvoice:
        raw = read_layout(document)
        try:
            return to_invoice(document, raw)
        except UnclearValueError as error:
            raise IngestionError("Offline mode cannot read an amount on this invoice.") from error
        except ValidationError as error:
            raise IngestionError("The document contains impossible values.") from error


def read_layout(document: Document) -> RawInvoice:
    rows = [" ".join(row.split()) for row in document.text.splitlines()]
    if any(len(row) > _MAX_LINE_LENGTH for row in rows):
        raise IngestionError("The document has an unreasonably long line.")
    reading = _Reading()
    for row in rows:
        reading.add(row)
    if not reading.lines:
        raise IngestionError("Offline mode cannot read this layout: no line items found.")
    return reading.invoice()


class _Reading:
    """What has been understood so far, reading from top to bottom."""

    def __init__(self) -> None:
        self.fields: dict[str, str] = {}
        self.lines: list[RawLine] = []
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
        self.lines.append(
            RawLine(
                item=item,
                quantity=parts["qty"],
                unit_price=parts["price"],
                amount=parts.get("amount"),
                note=note,
            )
        )

    def invoice(self) -> RawInvoice:
        get = self.fields.get
        sender = get("from", "")
        return RawInvoice(
            invoice_number=get("number"),
            # "From:" names the vendor on a letterhead, but the sender in an email.
            vendor_name=get("vendor") or (None if "@" in sender else sender or None),
            vendor_note=self.vendor_note,
            invoice_date=get("date"),
            due_date=get("due"),
            currency=get("currency"),
            lines=tuple(self.lines),
            subtotal=get("subtotal"),
            tax=get("tax"),
            shipping=get("shipping"),
            total=get("total"),
            payment_terms=get("terms"),
            notes=get("notes"),
        )


_PRESSURE = re.compile(
    r"\burgent\b|\bpay (?:immediately|now)\b|avoid (?:a )?penalt|final notice|legal action", re.I
)
_REDIRECTION = re.compile(
    r"\b(?:new|changed|updated) (?:bank|account|payment) (?:account|details)|gift card", re.I
)


class OfflineInvestigator:
    """Look for warning phrases. A language model would also notice subtler signs."""

    def investigate(
        self, invoice: ExtractedInvoice, report: ValidationReport
    ) -> tuple[Finding, ...]:
        concerns = []
        text = " ".join(invoice.source_text.split())
        if match := _PRESSURE.search(text):
            concerns.append(
                ("PRESSURE_TO_PAY", Severity.HOLD, f'The invoice pushes for payment: "{match[0]}".')
            )
        if match := _REDIRECTION.search(text):
            concerns.append(
                ("PAYMENT_REDIRECTION", Severity.HOLD, f'Payment may be redirected: "{match[0]}".')
            )
        if re.search(r"\bformerly\b", invoice.vendor_note or "", re.I):
            concerns.append(
                (
                    "CHANGED_IDENTITY",
                    Severity.NOTE,
                    f"The vendor's name changed {invoice.vendor_note}.",
                )
            )
        return tuple(
            Finding(code=code, severity=severity, message=message, source="agent")
            for code, severity, message in concerns
        )


class OfflineApprover:
    """Follow the rules, but send an invoice to a person when unusual points add up."""

    def draft(self, case: ApprovalCase, rounds: tuple[CritiqueRound, ...]) -> ApprovalDraft:
        order = list(Severity)
        findings = sorted(
            case.report.findings, key=lambda finding: order.index(finding.severity), reverse=True
        )
        details = " ".join(finding.message for finding in findings)
        decision = case.allowed
        if decision is not Decision.APPROVE:
            reasoning = details or "No problems found, but a person must review this invoice."
        elif case.needs_checklist and not checklist_passed(_checklist(case)):
            decision = Decision.ESCALATE
            reasoning = "The scrutiny checklist for large invoices is not complete."
        elif not findings:
            reasoning = "All checks passed: items are in stock and the total is correct."
            if case.needs_checklist:
                reasoning += " The scrutiny checklist for large invoices is complete."
        elif len({finding.code for finding in findings}) == 1:
            reasoning = f"Approved with one minor point: {details}"
        else:
            decision = Decision.ESCALATE
            reasoning = f"Several unusual points together need a person's review: {details}"
        return ApprovalDraft(
            decision=decision,
            reasoning=reasoning,
            cited_findings=tuple(finding.code for finding in findings),
            checklist=_checklist(case) if case.needs_checklist else (),
        )


def _checklist(case: ApprovalCase) -> tuple[ChecklistAnswer, ...]:
    """Answer from the findings. These answers matter only when there are none."""
    invoice, clean = case.invoice, not case.report.findings
    answers = {
        ChecklistItem.VENDOR: (clean, f"{invoice.vendor_name} is on the vendor list."),
        ChecklistItem.AMOUNT: (clean, f"Recomputed total is {case.report.computed_total}."),
        ChecklistItem.ITEMS: (clean, "Every item is known and within stock."),
        ChecklistItem.TERMS: (
            clean and invoice.due_date_from_terms is not None,
            f"Due {invoice.due_date}, terms {invoice.payment_terms}.",
        ),
        ChecklistItem.PRESSURE: (clean, "No warning phrases were found."),
    }
    return tuple(
        ChecklistAnswer(item=item, passed=passed, evidence=evidence)
        for item, (passed, evidence) in answers.items()
    )


class OfflineCritic:
    """Apply only the objections that need no judgement."""

    def review(self, case: ApprovalCase, draft: ApprovalDraft) -> tuple[str, ...]:
        return basic_objections(case, draft)
