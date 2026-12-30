"""Agent roles played by fixed rules. No language model is involved."""

import re
from datetime import date
from decimal import Decimal

from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.models import (
    ApprovalCase,
    ApprovalDraft,
    Decision,
    Document,
    ExtractedInvoice,
    LineItem,
)
from acme_invoices.domain.policy import stricter_of

_MONEY = r"\$?(-?\d[\d,]*(?:\.\d+)?)"
_LINE = re.compile(
    rf"\s*(?P<item>\S.*?)\s+qty:\s*(?P<qty>-?\d+)\s+unit price:\s*{_MONEY}\s*", re.IGNORECASE
)


class OfflineExtractor:
    """Read the plain "Label: value" layout. Refuse anything it cannot read in full."""

    def extract(self, document: Document) -> ExtractedInvoice:
        text = document.text
        lines = self._lines(text)
        due_raw = self._field(text, "Due Date")
        return ExtractedInvoice(
            source_name=document.name,
            source_sha256=document.sha256,
            invoice_number=self._field(text, "Invoice Number"),
            vendor_name=self._field(text, "Vendor"),
            invoice_date=_date(self._field(text, "Date")),
            due_date=_date(due_raw),
            due_date_raw=due_raw,
            currency=self._field(text, "Currency") or "USD",
            lines=lines,
            subtotal=self._money(text, "Subtotal"),
            tax=self._money(text, r"Tax(?: \([\d.]+%\))?"),
            shipping=self._money(text, "Shipping"),
            total=self._money(text, "Total Amount"),
            payment_terms=self._field(text, "Payment Terms"),
            notes=self._field(text, "Notes"),
        )

    def _lines(self, text: str) -> tuple[LineItem, ...]:
        section = re.search(r"^Items:[ \t]*\n(.*?)(?:\n[ \t]*\n|\Z)", text, re.M | re.S)
        rows = [row for row in section[1].splitlines() if row.strip()] if section else []
        if not rows:
            raise IngestionError("Offline mode cannot read this layout: no item list found.")
        items = []
        for row in rows:
            match = _LINE.fullmatch(row)
            if match is None:
                raise IngestionError("Offline mode cannot read this layout: unclear item line.")
            items.append(
                LineItem(
                    item=match["item"],
                    quantity=Decimal(match["qty"]),
                    unit_price=Decimal(match[3].replace(",", "")),
                )
            )
        return tuple(items)

    def _field(self, text: str, label: str) -> str | None:
        match = re.search(rf"^{label}:[ \t]*(.*)$", text, re.M | re.I)
        return (match[1].strip() or None) if match else None

    def _money(self, text: str, label: str) -> Decimal | None:
        value = self._field(text, label)
        if value is None:
            return None
        match = re.fullmatch(_MONEY, value)
        if match is None:
            raise IngestionError("Offline mode cannot read an amount on this invoice.")
        return Decimal(match[1].replace(",", ""))


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


class OfflineApprover:
    """Take the most lenient decision the rules allow, and explain it."""

    def draft(self, case: ApprovalCase, objections: tuple[str, ...]) -> ApprovalDraft:
        findings = case.report.findings
        if findings:
            reasoning = " ".join(finding.message for finding in findings)
        elif case.allowed is Decision.APPROVE:
            reasoning = "All checks passed: items are in stock and the total is correct."
        else:
            reasoning = "No problems found, but the amount needs a person's review."
        return ApprovalDraft(
            decision=case.allowed,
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
