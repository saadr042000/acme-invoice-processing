"""Objections that need no judgement. Every critic applies them."""

from acme_invoices.domain.models import ApprovalCase, ApprovalDraft, Decision
from acme_invoices.domain.policy import checklist_passed, stricter_of


def basic_objections(case: ApprovalCase, draft: ApprovalDraft) -> tuple[str, ...]:
    codes = {finding.code for finding in case.report.findings}
    cited = set(draft.cited_findings)
    objections = [f"Finding not addressed: {code}." for code in sorted(codes - cited)]
    objections += [f"No such finding: {code}." for code in sorted(cited - codes)]
    if stricter_of(draft.decision, case.allowed) is not draft.decision:
        objections.append(f"The rules allow at most {case.allowed}.")
    if not draft.reasoning:
        objections.append("No reasoning given.")
    if (
        case.needs_checklist
        and draft.decision is Decision.APPROVE
        and not checklist_passed(draft.checklist)
    ):
        objections.append("Approval needs every checklist item passed, once each, with evidence.")
    return tuple(objections)
