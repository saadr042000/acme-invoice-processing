from decimal import Decimal

import pytest
from conftest import MakeInvoice

from acme_invoices.agents.offline import OfflineApprover, OfflineCritic
from acme_invoices.domain.models import (
    ApprovalCase,
    ApprovalDecision,
    ApprovalDraft,
    ChecklistAnswer,
    ChecklistItem,
    CritiqueRound,
    Decision,
    ExtractedInvoice,
    Finding,
    Severity,
    ValidationReport,
)
from acme_invoices.domain.policy import Policy, allowed_decision
from acme_invoices.stages.approval import approve


def _report(*severities: Severity, total: str = "500") -> ValidationReport:
    findings = tuple(
        Finding(code=f"F{i}", severity=s, message="m") for i, s in enumerate(severities)
    )
    return ValidationReport(findings=findings, computed_total=Decimal(total))


@pytest.mark.parametrize(
    ("severities", "total", "checklist", "expected"),
    [
        ((), "10000", False, Decision.APPROVE),
        ((), "10000.01", False, Decision.ESCALATE),
        ((), "10000.01", True, Decision.APPROVE),
        ((Severity.NOTE,), "10000", False, Decision.APPROVE),
        ((Severity.NOTE,), "10000.01", True, Decision.ESCALATE),
        ((Severity.HOLD, Severity.NOTE), "500", False, Decision.ESCALATE),
        ((Severity.NOTE, Severity.BLOCK, Severity.HOLD), "20000", True, Decision.REJECT),
    ],
)
def test_approval_limits(
    severities: tuple[Severity, ...], total: str, checklist: bool, expected: Decision
) -> None:
    result = allowed_decision(
        _report(*severities, total=total), Decimal(total), Policy(), checklist_done=checklist
    )
    assert result is expected


class FixedApprover:
    """Always gives the same answer, like a model that has been misled."""

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        self.objections: list[tuple[str, ...]] = []

    def draft(self, case: ApprovalCase, rounds: tuple[CritiqueRound, ...]) -> ApprovalDraft:
        self.objections.append(rounds[-1].objections if rounds else ())
        return ApprovalDraft(decision=self.decision, reasoning="Trust me.")


class SilentCritic:
    def review(self, case: ApprovalCase, draft: ApprovalDraft) -> tuple[str, ...]:
        return ()


class StubbornCritic:
    def review(self, case: ApprovalCase, draft: ApprovalDraft) -> tuple[str, ...]:
        return ("Not convinced.",)


def test_misled_agents_cannot_approve_a_blocked_invoice(make_invoice: MakeInvoice) -> None:
    for critic in (SilentCritic(), StubbornCritic(), OfflineCritic()):
        decision = approve(
            make_invoice(),
            _report(Severity.BLOCK),
            FixedApprover(Decision.APPROVE),
            critic,
            Policy(),
            "test",
        )
        assert decision.decision is Decision.REJECT
        assert "Approval rules changed" in decision.reasoning


def test_an_agent_may_be_stricter_than_the_rules(make_invoice: MakeInvoice) -> None:
    decision = approve(
        make_invoice(), _report(), FixedApprover(Decision.REJECT), SilentCritic(), Policy(), "test"
    )
    assert decision.decision is Decision.REJECT


def test_lasting_disagreement_goes_to_a_person(make_invoice: MakeInvoice) -> None:
    approver = FixedApprover(Decision.APPROVE)
    decision = approve(make_invoice(), _report(), approver, StubbornCritic(), Policy(), "test")
    assert decision.decision is Decision.ESCALATE
    assert approver.objections == [(), ("Not convinced.",), ("Not convinced.",)]


@pytest.mark.parametrize("severity", list(Severity))
def test_offline_agents_explain_every_finding(
    severity: Severity, make_invoice: MakeInvoice
) -> None:
    invoice: ExtractedInvoice = make_invoice()
    decision: ApprovalDecision = approve(
        invoice, _report(severity), OfflineApprover(), OfflineCritic(), Policy(), "test"
    )
    assert decision.cited_findings == ("F0",)
    assert len(decision.critique_rounds) == 1


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        (("PRICE_DIFFERS",), Decision.APPROVE),
        (("PRICE_DIFFERS", "PRICE_DIFFERS"), Decision.APPROVE),  # one kind of problem
        (("PRICE_DIFFERS", "NEAR_LIMIT"), Decision.ESCALATE),
    ],
)
def test_offline_approver_escalates_when_unusual_points_combine(
    codes: tuple[str, ...], expected: Decision, make_invoice: MakeInvoice
) -> None:
    findings = tuple(Finding(code=c, severity=Severity.NOTE, message=c) for c in codes)
    report = ValidationReport(findings=findings, computed_total=Decimal(500))
    decision = approve(make_invoice(), report, OfflineApprover(), OfflineCritic(), Policy(), "test")
    assert decision.decision is expected
    assert all(code in decision.reasoning for code in codes)


def _answers(*failed: ChecklistItem) -> tuple[ChecklistAnswer, ...]:
    return tuple(
        ChecklistAnswer(item=item, passed=item not in failed, evidence="seen")
        for item in ChecklistItem
    )


class ChecklistApprover:
    def __init__(self, answers: tuple[ChecklistAnswer, ...]) -> None:
        self.answers = answers

    def draft(self, case: ApprovalCase, rounds: tuple[CritiqueRound, ...]) -> ApprovalDraft:
        return ApprovalDraft(decision=Decision.APPROVE, reasoning="Fine.", checklist=self.answers)


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        (_answers(), Decision.APPROVE),
        (_answers(ChecklistItem.TERMS), Decision.ESCALATE),
        (_answers()[1:], Decision.ESCALATE),
        ((*_answers(), _answers()[0]), Decision.ESCALATE),
        ((), Decision.ESCALATE),
    ],
)
def test_large_invoices_need_a_complete_checklist(
    answers: tuple[ChecklistAnswer, ...], expected: Decision, make_invoice: MakeInvoice
) -> None:
    decision = approve(
        make_invoice(total=20000),
        _report(total="20000"),
        ChecklistApprover(answers),
        SilentCritic(),  # the limit holds even if the critic misses the problem
        Policy(),
        "test",
    )
    assert decision.decision is expected
