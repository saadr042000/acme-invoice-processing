"""Business limits and approval rules. Agents may be stricter, never more lenient."""

from dataclasses import dataclass
from decimal import Decimal

from acme_invoices.domain.models import Decision, Severity, ValidationReport


@dataclass(frozen=True)
class Policy:
    version: str = "2"  # change this whenever a limit or rule changes
    scrutiny_limit: Decimal = Decimal("10000")
    near_limit_from: Decimal = Decimal("9000")
    price_note_above: Decimal = Decimal("0.10")  # difference from catalogue, either way
    price_hold_above: Decimal = Decimal("0.25")  # overcharge only
    due_date_tolerance_days: int = 3
    max_revisions: int = 2


def stricter_of(first: Decision, second: Decision) -> Decision:
    return max(first, second, key=list(Decision).index)


def allowed_decision(
    report: ValidationReport,
    stated_total: Decimal | None,
    policy: Policy,
    *,
    checklist_passed: bool = False,
) -> Decision:
    """Return the most lenient decision permitted for these findings and this amount."""
    if report.worst is Severity.BLOCK:
        return Decision.REJECT
    if report.worst is Severity.HOLD:
        return Decision.ESCALATE
    amounts = [amount for amount in (stated_total, report.computed_total) if amount is not None]
    if not amounts:
        return Decision.ESCALATE
    if max(amounts) > policy.scrutiny_limit and (
        report.worst is Severity.NOTE or not checklist_passed
    ):
        return Decision.ESCALATE
    return Decision.APPROVE
