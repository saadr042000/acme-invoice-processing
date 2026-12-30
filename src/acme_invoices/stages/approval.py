"""Stage 3: the VP agent reviews every invoice, and a critic challenges it."""

from acme_invoices.domain.models import (
    ApprovalCase,
    ApprovalDecision,
    CritiqueRound,
    Decision,
    ExtractedInvoice,
    ValidationReport,
)
from acme_invoices.domain.policy import Policy, allowed_decision, stricter_of
from acme_invoices.ports import Approver, Critic


def approve(
    invoice: ExtractedInvoice,
    report: ValidationReport,
    approver: Approver,
    critic: Critic,
    policy: Policy,
) -> ApprovalDecision:
    case = ApprovalCase(
        invoice=invoice, report=report, allowed=allowed_decision(report, invoice.total, policy)
    )
    rounds: list[CritiqueRound] = []
    objections: tuple[str, ...] = ()
    for _ in range(1 + policy.max_revisions):
        draft = approver.draft(case, objections)
        objections = critic.review(case, draft)
        rounds.append(CritiqueRound(draft=draft, objections=objections))
        if not objections:
            break

    proposed, reasoning = draft.decision, draft.reasoning
    if objections:
        proposed = stricter_of(proposed, Decision.ESCALATE)
        reasoning += " The approver and critic did not agree."
    final = stricter_of(proposed, case.allowed)
    if final is not proposed:
        reasoning += f" Approval rules changed {proposed} to {final}."
    return ApprovalDecision(
        decision=final,
        reasoning=reasoning.strip(),
        cited_findings=draft.cited_findings,
        critique_rounds=tuple(rounds),
        decided_by="agent:approver",
        policy_version=policy.version,
    )
