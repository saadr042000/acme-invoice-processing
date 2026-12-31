"""Settings from environment variables, or from a .env file that Git ignores."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import dotenv_values

from acme_invoices.domain.errors import SetupError
from acme_invoices.spending import Price

# List prices in December 2026: https://platform.claude.com/docs/en/about-claude/pricing
PRICES = {
    "claude-opus-5-6": Price(Decimal(4), Decimal(20)),
    "claude-sonnet-5-6": Price(Decimal(2), Decimal(10)),
}
DEFAULT_MODEL = "claude-sonnet-5-6"
DEFAULT_MAX_SPEND = Decimal("1.00")


@dataclass(frozen=True)
class Settings:
    provider: str = "offline"
    api_key: str | None = field(default=None, repr=False)
    model: str = DEFAULT_MODEL
    max_spend: Decimal = DEFAULT_MAX_SPEND


def load_settings(env_file: Path = Path(".env")) -> Settings:
    values: Mapping[str, str | None] = {**dotenv_values(env_file), **os.environ}

    def get(name: str) -> str:
        return (values.get(name) or "").strip()

    api_key = get("ANTHROPIC_API_KEY") or None
    provider = get("LLM_PROVIDER").lower() or ("claude" if api_key else "offline")
    if provider not in ("claude", "offline"):
        raise SetupError("LLM_PROVIDER must be claude or offline.")
    model = get("CLAUDE_MODEL") or DEFAULT_MODEL
    if model not in PRICES:
        raise SetupError(f"CLAUDE_MODEL must be one of: {', '.join(PRICES)}.")
    return Settings(provider, api_key, model, _amount(get("MAX_SPEND_USD")))


def _amount(text: str) -> Decimal:
    try:
        amount = Decimal(text) if text else DEFAULT_MAX_SPEND
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite() or amount <= 0:
        raise SetupError("MAX_SPEND_USD must be an amount above zero, such as 1.00.")
    return amount
