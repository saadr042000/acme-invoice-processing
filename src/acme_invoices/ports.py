"""Interfaces the stages depend on. Agents and adapters implement them."""

from decimal import Decimal
from pathlib import Path
from typing import Protocol

from acme_invoices.domain.models import (
    ApprovalCase,
    ApprovalDraft,
    CatalogueItem,
    Document,
    ExtractedInvoice,
    PaymentStatus,
    PriorInvoice,
    RunResult,
)


class DocumentReader(Protocol):
    def read(self, path: Path) -> Document: ...


class Extractor(Protocol):
    def extract(self, document: Document) -> ExtractedInvoice: ...


class Approver(Protocol):
    def draft(self, case: ApprovalCase, objections: tuple[str, ...]) -> ApprovalDraft: ...


class Critic(Protocol):
    def review(self, case: ApprovalCase, draft: ApprovalDraft) -> tuple[str, ...]:
        """Return objections, or nothing if the draft holds up."""
        ...


class Inventory(Protocol):
    def find(self, item: str) -> CatalogueItem | None:
        """Return the item, or None if it is unknown."""
        ...


class Ledger(Protocol):
    def history(self, key: tuple[str, str]) -> tuple[PriorInvoice, ...]: ...

    def begin_payment(
        self, key: tuple[str, str], run_id: str, amount: Decimal, fingerprint: str
    ) -> bool:
        """Claim the payment. Return False if it was already made or started."""
        ...

    def finish_payment(self, key: tuple[str, str], status: PaymentStatus) -> None: ...

    def record_run(self, result: RunResult) -> None: ...


class PaymentGateway(Protocol):
    def pay(self, vendor: str, amount: Decimal) -> bool:
        """Return whether the payment succeeded. Raise if the result is unknown."""
        ...
