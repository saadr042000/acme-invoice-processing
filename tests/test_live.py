"""Real calls to Claude, which cost money. Run with: pytest -m live"""

import json
from pathlib import Path

import pytest
from brief import matches_brief

from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger
from acme_invoices.composition import build_services
from acme_invoices.config import Settings, load_settings
from acme_invoices.orchestrator import Pipeline
from acme_invoices.spending import Spending

ROOT = Path(__file__).parents[1]
EXPECTED: dict[str, list[str]] = json.loads((ROOT / "data/expected_outcomes.json").read_text())


@pytest.fixture(scope="module")
def settings() -> Settings:
    return load_settings(ROOT / ".env")


@pytest.fixture(scope="module")
def spending(settings: Settings) -> Spending:
    return Spending(settings.max_spend)  # one limit for all the tests together


@pytest.mark.live
@pytest.mark.parametrize("name", EXPECTED)
def test_claude_reaches_an_accepted_outcome(
    name: str,
    settings: Settings,
    spending: Spending,
    inventory: SqliteInventory,
    ledger: SqliteLedger,
) -> None:
    if settings.provider != "claude":
        pytest.skip("needs ANTHROPIC_API_KEY, or LLM_PROVIDER=claude and a sign-in")
    pipeline = Pipeline(build_services(settings, inventory, ledger, spending))
    result = pipeline.process(ROOT / "data/invoices" / name)
    codes = [finding.code for finding in result.report.findings] if result.report else []
    print(name, result.outcome, codes, f"total cost ${spending.spent:.4f}")  # shown by pytest -rP
    assert result.outcome in EXPECTED[name], result.reason
    assert matches_brief(name, codes)
