"""Business limits and approval rules. Agents may be stricter, never more lenient."""

from dataclasses import dataclass
from decimal import Decimal

from acme_invoices.domain.models import (
    ChecklistAnswer,
    ChecklistItem,
    Decision,
    Severity,
    ValidationReport,
)


@dataclass(frozen=True)
class Policy:
    version: str = "4"  # change this whenever a limit or rule changes
    scrutiny_limit: Decimal = Decimal("10000")
    near_limit_from: Decimal = Decimal("9000")
    convertible: tuple[str, ...] = ("EUR", "GBP")  # other currencies are rejected
    price_note_above: Decimal = Decimal("0.10")  # difference from catalogue, either way
    price_hold_above: Decimal = Decimal("0.25")  # overcharge only
    due_date_tolerance_days: int = 3
    max_revisions: int = 2


def stricter_of(first: Decision, second: Decision) -> Decision:
    return max(first, second, key=list(Decision).index)


def checklist_passed(answers: tuple[ChecklistAnswer, ...]) -> bool:
    """Every item answered once, passed, and backed by evidence."""
    answered = sorted(answer.item for answer in answers)
    return answered == sorted(ChecklistItem) and all(
        answer.passed and answer.evidence for answer in answers
    )


def over_scrutiny_limit(
    report: ValidationReport, stated_total: Decimal | None, policy: Policy
) -> bool:
    """Compare in USD. Without a rate the invoice is blocked, so its own currency will do."""
    convert = report.rate.to_usd if report.rate else Decimal
    amounts = [convert(a) for a in (stated_total, report.computed_total) if a is not None]
    return bool(amounts) and max(amounts) > policy.scrutiny_limit


def allowed_decision(
    report: ValidationReport,
    stated_total: Decimal | None,
    policy: Policy,
    *,
    checklist_done: bool,
) -> Decision:
    """Return the most lenient decision permitted for these findings and this amount."""
    if report.worst is Severity.BLOCK:
        return Decision.REJECT
    if report.worst is Severity.HOLD:
        return Decision.ESCALATE
    if stated_total is None:
        return Decision.ESCALATE
    if over_scrutiny_limit(report, stated_total, policy) and (
        report.worst is Severity.NOTE or not checklist_done
    ):
        return Decision.ESCALATE
    return Decision.APPROVE
