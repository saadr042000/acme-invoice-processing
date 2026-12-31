"""Connect the four stages. The only module that uses LangGraph."""

import logging
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict, cast
from uuid import uuid4

from langgraph.graph import END, START, StateGraph

from acme_invoices.domain.errors import IngestionError, ModelError
from acme_invoices.domain.models import (
    ApprovalDecision,
    Decision,
    ExtractedInvoice,
    Outcome,
    RunResult,
    ValidationReport,
)
from acme_invoices.domain.policy import Policy
from acme_invoices.observability import log_event, run_id
from acme_invoices.ports import (
    Approver,
    Critic,
    DocumentReader,
    Extractor,
    Investigator,
    Ledger,
    PaymentGateway,
    ReferenceData,
)
from acme_invoices.stages.approval import approve
from acme_invoices.stages.ingestion import ingest
from acme_invoices.stages.payment import pay
from acme_invoices.stages.validation import add_investigation, validate

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Agents:
    extractor: Extractor
    investigator: Investigator
    approver: Approver
    critic: Critic
    model: str  # recorded with every decision


@dataclass(frozen=True)
class Services:
    reader: DocumentReader
    agents: Agents
    inventory: ReferenceData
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
        current = uuid4().hex
        token = run_id.set(current)
        try:
            return self._run(current, path)
        finally:
            run_id.reset(token)

    def _run(self, current: str, path: Path) -> RunResult:
        state: State = {"run_id": current, "path": path}
        started = time.monotonic()
        try:
            for snapshot in self._graph.stream(state, stream_mode="values"):
                state = cast(State, snapshot)
        except ModelError as error:
            # A technical failure, not a decision, so the invoice can simply be run again.
            log_event(logger, "model_failed", level=logging.ERROR)
            state["outcome"] = Outcome.FAILED
            state["reason"] = f"{error} Nothing was paid. Run the invoice again."
        except Exception as error:
            # Log where it failed, not the message, which could quote the invoice.
            frames = traceback.extract_tb(error.__traceback__)
            log_event(
                logger,
                "error",
                level=logging.ERROR,
                error=type(error).__name__,
                at=[f"{Path(f.filename).name}:{f.lineno}" for f in frames[-3:]],
            )
            state["outcome"] = Outcome.FAILED
            state["reason"] = "Internal error. See the log."
        result = _result(state, state["outcome"], state["reason"]).model_copy(
            update={"seconds": time.monotonic() - started}
        )
        self._services.ledger.record_run(result)
        log_event(logger, "finished", outcome=result.outcome)
        return result

    def _ingest(self, state: State) -> State:
        try:
            invoice = ingest(state["path"], self._services.reader, self._services.agents.extractor)
        except IngestionError as error:
            log_event(logger, "ingestion", status="failed")
            return {"outcome": Outcome.FAILED, "reason": str(error)}
        log_event(logger, "ingestion", status="ok", lines=len(invoice.lines))
        return {"invoice": invoice}

    def _validate(self, state: State) -> State:
        report = validate(
            state["invoice"],
            self._services.inventory,
            self._services.ledger,
            self._services.policy,
        )
        report = add_investigation(state["invoice"], report, self._services.agents.investigator)
        log_event(logger, "validation", findings=[f.code for f in report.findings])
        return {"report": report}

    def _approve(self, state: State) -> State:
        services = self._services
        decision = approve(
            state["invoice"],
            state["report"],
            services.agents.approver,
            services.agents.critic,
            services.policy,
            services.agents.model,
        )
        log_event(
            logger,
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
        # Saved as waiting first. If the program stops during payment, a person will see it.
        interrupted = "Payment was interrupted. Its result was not recorded."
        self._services.ledger.record_run(_result(state, Outcome.PENDING_REVIEW, interrupted))
        outcome, reason = pay(
            state["run_id"],
            state["invoice"],
            state["report"],
            state["decision"],
            self._services.ledger,
            self._services.gateway,
        )
        log_event(logger, "payment", outcome=outcome)
        return {"outcome": outcome, "reason": reason}


def _result(state: State, outcome: Outcome, reason: str) -> RunResult:
    return RunResult(
        run_id=state["run_id"],
        source_name=state["path"].name,
        outcome=outcome,
        reason=reason,
        invoice=state.get("invoice"),
        report=state.get("report"),
        decision=state.get("decision"),
    )


def _unless_finished(next_node: str) -> Callable[[State], str]:
    def route(state: State) -> str:
        return END if "outcome" in state else next_node

    return route
