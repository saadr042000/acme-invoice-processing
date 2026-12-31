"""A limit on what one run may spend on a language model."""

from dataclasses import dataclass
from decimal import Decimal

from acme_invoices.domain.errors import ModelError

_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Price:
    """US dollars for a million tokens."""

    input: Decimal
    output: Decimal

    def cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        return (self.input * input_tokens + self.output * output_tokens) / _MILLION


@dataclass
class Spending:
    limit: Decimal
    spent: Decimal = Decimal(0)

    def check(self, highest_cost: Decimal) -> None:
        """Refuse a request that could pass the limit, before any money is spent on it."""
        if self.spent + highest_cost > self.limit:
            raise ModelError(
                f"The ${self.limit} spending limit for this run is too low to continue "
                f"(${self.spent:.2f} used). Raise MAX_SPEND_USD to allow more."
            )

    def add(self, cost: Decimal) -> None:
        self.spent += cost
