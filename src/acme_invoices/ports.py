"""Interfaces the stages depend on. Agents and adapters implement them."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol, TypeVar

from pydantic import BaseModel

from acme_invoices.domain.models import (
    AgreedPrice,
    ApprovalCase,
    ApprovalDraft,
    CatalogueItem,
    CritiqueRound,
    Document,
    Event,
    ExchangeRate,
    ExtractedInvoice,
    Finding,
    Payment,
    PaymentStatus,
    PriorInvoice,
    RunRecord,
    RunResult,
    ValidationReport,
    Vendor,
    VendorHistory,
    WaitingInvoice,
)

Reply = TypeVar("Reply", bound=BaseModel)


class DocumentReader(Protocol):
    def read(self, path: Path) -> Document: ...


class Extractor(Protocol):
    def extract(self, document: Document) -> ExtractedInvoice: ...


class Investigator(Protocol):
    def investigate(
        self, invoice: ExtractedInvoice, report: ValidationReport
    ) -> tuple[Finding, ...]:
        """Return concerns that the rules missed."""
        ...


class Approver(Protocol):
    def draft(self, case: ApprovalCase, rounds: tuple[CritiqueRound, ...]) -> ApprovalDraft:
        """Draft a decision, taking earlier drafts and their objections into account."""
        ...


class Critic(Protocol):
    def review(self, case: ApprovalCase, draft: ApprovalDraft) -> tuple[str, ...]:
        """Return objections, or nothing if the draft holds up."""
        ...


class Inventory(Protocol):
    def find(self, item: str) -> CatalogueItem | None:
        """Return the item, or None if it is unknown."""
        ...

    def similar(self, item: str) -> tuple[str, ...]:
        """Return item names that look alike. They are suggestions, not matches."""
        ...


class Vendors(Protocol):
    def vendor(self, name: str) -> Vendor | None:
        """Return the vendor, or None if it is not on Acme's list."""
        ...

    def similar_vendors(self, name: str) -> tuple[str, ...]:
        """Return vendor names that look alike. They are suggestions, not matches."""
        ...

    def agreed_price(self, vendor: str, item: str) -> AgreedPrice | None:
        """Return the price agreed with this vendor, or None if there is none."""
        ...


class ExchangeRates(Protocol):
    def rate(self, currency: str) -> ExchangeRate | None:
        """Return the USD value of a currency, or None if it is not known."""
        ...


class ReferenceData(Inventory, Vendors, ExchangeRates, Protocol):
    """Everything that an invoice is checked against."""


class Ledger(Protocol):
    def history(self, key: tuple[str, str]) -> tuple[PriorInvoice, ...]: ...

    def vendor_history(self, vendor: str) -> VendorHistory: ...

    def record_run(self, result: RunResult) -> None:
        """Save a run. A run that is waiting for review can be saved again with its outcome."""
        ...

    def begin_payment(
        self, payment: Payment, earlier_payments: int, actor: str, reason: str
    ) -> bool:
        """Claim the payment for a recorded, waiting run.

        Return False if the run is closed, if a payment for the same invoice number is unresolved,
        or if the number of earlier payments has changed, since the amount would then be wrong.
        """
        ...

    def finish_payment(self, run_id: str, status: PaymentStatus, actor: str, reason: str) -> None:
        """Save the bank's answer. Success also closes the run as paid."""
        ...

    def waiting(self) -> tuple[WaitingInvoice, ...]: ...

    def runs(self) -> tuple[RunRecord, ...]:
        """Every saved run, newest first."""
        ...

    def events(self, run_id: str) -> tuple[Event, ...]:
        """What happened to a run, oldest first."""
        ...

    def reject(self, run_id: str, actor: str, reason: str) -> bool:
        """Close a waiting run. Return False if it is closed or has an unresolved payment."""
        ...

    def settle_payment(self, run_id: str, *, paid: bool, actor: str, reason: str) -> bool:
        """Save what a person found at the bank. Return False if it may still be in progress."""
        ...


class PaymentGateway(Protocol):
    def pay(self, vendor: str, amount: Decimal) -> bool:
        """Return whether the payment succeeded. Raise if the result is unknown."""
        ...


@dataclass(frozen=True)
class Tool:
    """A read-only lookup that a language model may use. It takes one short text."""

    name: str
    description: str
    argument: str
    run: Callable[[str], object]


class LanguageModel(Protocol):
    def ask(
        self,
        role: str,
        instructions: str,
        data: dict[str, object],
        reply_type: type[Reply],
        tools: Sequence[Tool] = (),
    ) -> Reply:
        """Answer in the given form. Raise ModelError if that is not possible."""
        ...
