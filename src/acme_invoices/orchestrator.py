"""Connect the four stages. The only module that uses LangGraph."""

import logging
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from langgraph.graph import END, START, StateGraph

from acme_invoices.domain.errors import IngestionError
from acme_invoices.domain.models import (
    ApprovalDecision,
    Decision,
    ExtractedInvoice,
    Outcome,
    RunResult,
    ValidationReport,
)
from acme_invoices.domain.policy import Policy
from acme_invoices.ports import (
    Approver,
    Critic,
    DocumentReader,
    Extractor,
    Inventory,
    Ledger,
    PaymentGateway,
)
from acme_invoices.stages.approval import approve
from acme_invoices.stages.ingestion import ingest
from acme_invoices.stages.payment import pay
from acme_invoices.stages.validation import validate

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Services:
    reader: DocumentReader
    extractor: Extractor
    approver: Approver
    critic: Critic
    inventory: Inventory
    ledger: Ledger
    gateway: PaymentGateway
    policy: Policy = field(default_factory=Policy)


class State(TypedDict, total=False):
    run_id: str
    path: Path
    invoice: ExtractedInvoice
    report: ValidationReport
    decision: ApprovalDecision
    outcome: Outcome
    reason: str


class Pipeline:
    def __init__(self, services: Services) -> None:
        self._services = services
        graph = StateGraph(State)
        graph.add_node("ingestion", self._ingest)
        graph.add_node("validation", self._validate)
        graph.add_node("approval", self._approve)
        graph.add_node("payment", self._pay)
        graph.add_edge(START, "ingestion")
        graph.add_conditional_edges("ingestion", _unless_finished("validation"))
        graph.add_edge("validation", "approval")
        graph.add_conditional_edges("approval", _unless_finished("payment"))
        graph.add_edge("payment", END)
        self._graph = graph.compile()

    def process(self, path: Path) -> RunResult:
        """Run one invoice. Unexpected errors become FAILED and are never a payment decision."""
        run_id = uuid4().hex
        state: State = {"run_id": run_id, "path": path}
        try:
            for snapshot in self._graph.stream(state, stream_mode="values"):
                state = cast(State, snapshot)
        except Exception as error:
            # Log where it failed, not the message, which could quote the invoice.
            frames = traceback.extract_tb(error.__traceback__)
            _log(
                run_id,
                "error",
                level=logging.ERROR,
                error=type(error).__name__,
                at=[f"{Path(f.filename).name}:{f.lineno}" for f in frames[-3:]],
            )
            state["outcome"] = Outcome.FAILED
            state["reason"] = "Internal error. See the log."
        result = RunResult(
            run_id=run_id,
            source_name=path.name,
            outcome=state["outcome"],
            reason=state["reason"],
            invoice=state.get("invoice"),
            report=state.get("report"),
            decision=state.get("decision"),
        )
        self._services.ledger.record_run(result)
        _log(run_id, "finished", outcome=result.outcome)
        return result

    def _ingest(self, state: State) -> State:
        try:
            invoice = ingest(state["path"], self._services.reader, self._services.extractor)
        except IngestionError as error:
            _log(state["run_id"], "ingestion", status="failed")
            return {"outcome": Outcome.FAILED, "reason": str(error)}
        _log(state["run_id"], "ingestion", status="ok", lines=len(invoice.lines))
        return {"invoice": invoice}

    def _validate(self, state: State) -> State:
        report = validate(
            state["invoice"],
            self._services.inventory,
            self._services.ledger,
            self._services.policy,
        )
        _log(state["run_id"], "validation", findings=[f.code for f in report.findings])
        return {"report": report}

    def _approve(self, state: State) -> State:
        services = self._services
        decision = approve(
            state["invoice"], state["report"], services.approver, services.critic, services.policy
        )
        _log(
            state["run_id"],
            "approval",
            decision=decision.decision,
            rounds=len(decision.critique_rounds),
        )
        if decision.decision is Decision.APPROVE:
            return {"decision": decision}
        rejected = decision.decision is Decision.REJECT
        return {
            "decision": decision,
            "outcome": Outcome.REJECTED if rejected else Outcome.PENDING_REVIEW,
            "reason": decision.reasoning,
        }

    def _pay(self, state: State) -> State:
        outcome, reason = pay(
            state["run_id"],
            state["invoice"],
            state["report"],
            state["decision"],
            self._services.ledger,
            self._services.gateway,
        )
        _log(state["run_id"], "payment", outcome=outcome)
        return {"outcome": outcome, "reason": reason}


def _unless_finished(next_node: str) -> Callable[[State], str]:
    def route(state: State) -> str:
        return END if "outcome" in state else next_node

    return route


def _log(run_id: str, event: str, *, level: int = logging.INFO, **data: object) -> None:
    """Log identifiers and codes only, never invoice text."""
    logger.log(level, event, extra={"run_id": run_id, "data": data})
