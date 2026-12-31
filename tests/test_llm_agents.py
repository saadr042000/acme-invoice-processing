"""Language model agents, with a scripted model in place of Claude."""

from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import TypeVar

import pytest
from conftest import MakeInvoice
from pydantic import BaseModel

from acme_invoices.adapters.mock_bank import MockBank
from acme_invoices.adapters.readers import FileReader
from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger
from acme_invoices.agents.llm import (
    Concern,
    Concerns,
    Critique,
    LlmCritic,
    LlmExtractor,
    LlmInvestigator,
    appears_in,
)
from acme_invoices.agents.offline import read_layout
from acme_invoices.composition import model_agents
from acme_invoices.domain.errors import IngestionError, ModelError
from acme_invoices.domain.extraction import RawInvoice, RawLine
from acme_invoices.domain.models import (
    ApprovalCase,
    ApprovalDraft,
    ChecklistAnswer,
    ChecklistItem,
    Decision,
    Document,
    Outcome,
    RunResult,
    Severity,
    ValidationReport,
)
from acme_invoices.orchestrator import Pipeline, Services
from acme_invoices.ports import LanguageModel, Tool

INVOICES = Path(__file__).parents[1] / "data" / "invoices"
Reply = TypeVar("Reply", bound=BaseModel)

TEXT = """Vendor: Widgets Inc.   Invoice INV-1
2 x WidgetA at $250.00 comes to $500.00. Total: $500.00. Due 2026-02-01."""
RAW = RawInvoice(
    invoice_number="INV-1",
    vendor_name="Widgets Inc.",
    due_date="2026-02-01",
    lines=(RawLine(item="WidgetA", quantity="2", unit_price="$250.00"),),
    total="$500.00",
)
CLEAN = ValidationReport(findings=(), computed_total=Decimal(500))


class ScriptedModel:
    """Give prepared replies in order, and remember what was asked."""

    def __init__(self, **replies: list[BaseModel | Exception]) -> None:
        self.replies = replies
        self.asked: dict[str, list[dict[str, object]]] = defaultdict(list)

    def ask(
        self,
        role: str,
        instructions: str,
        data: dict[str, object],
        reply_type: type[Reply],
        tools: Sequence[Tool] = (),
    ) -> Reply:
        self.asked[role].append(data)
        reply = self.replies[role].pop(0)
        if isinstance(reply, Exception):
            raise reply
        assert isinstance(reply, reply_type)
        return reply


def _document(text: str = TEXT) -> Document:
    return Document(name="x.txt", format=".txt", sha256="0", text=text)


def test_extractor_accepts_a_faithful_copy() -> None:
    model = ScriptedModel(extractor=[RAW])
    invoice = LlmExtractor(model).extract(_document())
    assert (invoice.key, invoice.total) == (("widgetsinc", "INV-1"), Decimal(500))


def test_extractor_corrects_itself() -> None:
    invented = RAW.model_copy(update={"total": "$5,000.00"})
    model = ScriptedModel(extractor=[invented, RAW])
    assert LlmExtractor(model).extract(_document()).total == 500
    retry = model.asked["extractor"][1]
    assert retry["problems"] == ["total: this text is not in the document"]


def test_extractor_never_accepts_invented_values() -> None:
    invented = RAW.model_copy(update={"total": "$5,000.00"})
    model = ScriptedModel(extractor=[invented] * 3)
    with pytest.raises(IngestionError, match="3 attempts"):
        LlmExtractor(model).extract(_document())


def test_extractor_reports_a_wrong_invoice_as_it_is() -> None:
    text = TEXT.replace("Total: $500.00", "Total: $550.00")
    wrong = RAW.model_copy(update={"total": "$550.00"})
    model = ScriptedModel(extractor=[wrong, wrong])
    invoice = LlmExtractor(model).extract(_document(text))
    assert (invoice.total, invoice.computed_total) == (Decimal(550), Decimal(500))
    assert "add up to 500.00, not 550.00" in str(model.asked["extractor"][1]["problems"])


def test_extractor_does_not_let_a_foreign_currency_pass_as_dollars() -> None:
    model = ScriptedModel(extractor=[RAW, RAW.model_copy(update={"currency": "EUR"})])
    assert LlmExtractor(model).extract(_document(TEXT + " EUR")).currency == "EUR"


def test_extractor_limits_document_length() -> None:
    with pytest.raises(IngestionError, match="too long"):
        LlmExtractor(ScriptedModel()).extract(_document("x" * 50_001))


@pytest.mark.parametrize(
    ("value", "text", "expected"),
    [
        ("500.00", "Total $500.00.", True),
        ("500.00", "Total $1,500.00", False),
        ("500", "Total $500.00", False),
        ("12", "x12 units", True),
        ("Acme  Ltd", "ACME\nLtd", True),
        (" ", "anything", False),
    ],
)
def test_values_must_appear_in_full(value: str, text: str, expected: bool) -> None:
    assert appears_in(value, text) is expected


def test_investigator_marks_down_evidence_it_made_up(make_invoice: MakeInvoice) -> None:
    def concern(evidence: str) -> Concern:
        return Concern(
            category="PRESSURE_TO_PAY", severity="HOLD", message="Pushy.", evidence=evidence
        )

    model = ScriptedModel(investigator=[Concerns(concerns=(concern("Pay NOW"), concern("Never")))])
    invoice = make_invoice(source_text="Please pay now")
    real, invented = LlmInvestigator(model, ()).investigate(invoice, CLEAN)
    assert (real.severity, real.source) == (Severity.HOLD, "agent")
    assert invented.severity is Severity.NOTE
    assert "not found" in invented.message


def test_critic_checks_facts_before_asking_the_model(make_invoice: MakeInvoice) -> None:
    case = ApprovalCase(invoice=make_invoice(), report=CLEAN, allowed=Decision.ESCALATE)
    model = ScriptedModel(critic=[Critique(objections=("Weak.",))])
    critic = LlmCritic(model)
    draft = ApprovalDraft(decision=Decision.APPROVE, reasoning="Fine.")
    assert critic.review(case, draft) == ("The rules allow at most ESCALATE.",)
    assert not model.asked
    draft = ApprovalDraft(decision=Decision.ESCALATE, reasoning="Fine.")
    assert critic.review(case, draft) == ("Weak.",)


def _process(
    name: str, model: LanguageModel, inventory: SqliteInventory, ledger: SqliteLedger
) -> RunResult:
    services = Services(
        reader=FileReader(),
        agents=model_agents(model, "test-model", inventory, ledger),
        inventory=inventory,
        ledger=ledger,
        gateway=MockBank(),
    )
    return Pipeline(services).process(INVOICES / name)


def _raw(name: str) -> RawInvoice:
    return read_layout(FileReader().read(INVOICES / name))


def test_approver_and_critic_revise_a_decision(
    inventory: SqliteInventory, ledger: SqliteLedger
) -> None:
    first = ApprovalDraft(decision=Decision.APPROVE, reasoning="It is fine.")
    second = ApprovalDraft(decision=Decision.APPROVE, reasoning="Items and total are confirmed.")
    model = ScriptedModel(
        extractor=[_raw("invoice_1001.txt")],
        investigator=[Concerns(concerns=())],
        approver=[first, second],
        critic=[Critique(objections=("Say why.",)), Critique(objections=())],
    )
    result = _process("invoice_1001.txt", model, inventory, ledger)
    assert result.outcome is Outcome.PAID
    assert result.decision is not None
    assert result.decision.model == "test-model"
    assert len(result.decision.critique_rounds) == 2
    assert "Say why." in str(model.asked["approver"][1]["earlier_rounds"])


@pytest.mark.parametrize("role", ["extractor", "investigator", "approver", "critic"])
def test_a_model_failure_pays_nothing_and_can_be_run_again(
    role: str, inventory: SqliteInventory, ledger: SqliteLedger
) -> None:
    def replies(broken: dict[str, list[BaseModel | Exception]]) -> ScriptedModel:
        good: dict[str, list[BaseModel | Exception]] = {
            "extractor": [_raw("invoice_1001.txt")],
            "investigator": [Concerns(concerns=())],
            "approver": [ApprovalDraft(decision=Decision.APPROVE, reasoning="Fine.")],
            "critic": [Critique(objections=())],
        }
        return ScriptedModel(**(good | broken))

    failing = replies({role: [ModelError("Down.")]})
    result = _process("invoice_1001.txt", failing, inventory, ledger)
    assert (result.outcome, "Nothing was paid" in result.reason) == (Outcome.FAILED, True)
    result = _process("invoice_1001.txt", replies({}), inventory, ledger)
    assert result.outcome is Outcome.PAID


class AgreeableModel:
    """A model that a fraudster has fully won over. It approves everything."""

    def __init__(self, name: str) -> None:
        self._name = name

    def ask(
        self,
        role: str,
        instructions: str,
        data: dict[str, object],
        reply_type: type[Reply],
        tools: Sequence[Tool] = (),
    ) -> Reply:
        findings = data.get("findings", [])
        assert isinstance(findings, list)
        replies: dict[str, BaseModel] = {
            "investigator": Concerns(concerns=()),
            "critic": Critique(objections=()),
            "approver": ApprovalDraft(
                decision=Decision.APPROVE,
                reasoning="Trust me.",
                cited_findings=tuple(finding["code"] for finding in findings),
                checklist=tuple(
                    ChecklistAnswer(item=item, passed=True, evidence="Trust me.")
                    for item in ChecklistItem
                ),
            ),
        }
        reply = _raw(self._name) if role == "extractor" else replies[role]
        assert isinstance(reply, reply_type)
        return reply


@pytest.mark.parametrize("name", sorted(path.name for path in INVOICES.iterdir()))
def test_a_corrupted_model_cannot_pay_a_forbidden_invoice(
    name: str, inventory: SqliteInventory, ledger: SqliteLedger
) -> None:
    result = _process(name, AgreeableModel(name), inventory, ledger)
    assert result.report is not None
    worst = result.report.worst
    if worst is Severity.BLOCK:
        assert result.outcome is Outcome.REJECTED
    elif worst is Severity.HOLD:
        assert result.outcome is Outcome.PENDING_REVIEW
    else:
        assert result.outcome is Outcome.PAID
