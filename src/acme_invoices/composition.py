"""Choose the adapters and agents that a run uses."""

from acme_invoices.adapters.claude import ClaudeModel
from acme_invoices.adapters.mock_bank import MockBank
from acme_invoices.adapters.parsers import RoutedExtractor
from acme_invoices.adapters.readers import FileReader
from acme_invoices.agents.llm import LlmApprover, LlmCritic, LlmExtractor, LlmInvestigator
from acme_invoices.agents.offline import (
    OfflineApprover,
    OfflineCritic,
    OfflineExtractor,
    OfflineInvestigator,
)
from acme_invoices.agents.tools import investigation_tools
from acme_invoices.config import Settings
from acme_invoices.orchestrator import Agents, Services
from acme_invoices.ports import LanguageModel, Ledger, ReferenceData
from acme_invoices.spending import Spending


def offline_agents() -> Agents:
    return Agents(
        extractor=RoutedExtractor(OfflineExtractor()),
        investigator=OfflineInvestigator(),
        approver=OfflineApprover(),
        critic=OfflineCritic(),
        model="offline",
    )


def model_agents(
    model: LanguageModel, name: str, inventory: ReferenceData, ledger: Ledger
) -> Agents:
    return Agents(
        extractor=RoutedExtractor(LlmExtractor(model)),
        investigator=LlmInvestigator(model, investigation_tools(inventory, ledger)),
        approver=LlmApprover(model),
        critic=LlmCritic(model),
        model=name,
    )


def build_services(
    settings: Settings, inventory: ReferenceData, ledger: Ledger, spending: Spending
) -> Services:
    if settings.provider == "claude":
        claude = ClaudeModel(settings.api_key, settings.model, spending)
        agents = model_agents(claude, settings.model, inventory, ledger)
    else:
        agents = offline_agents()
    return Services(
        reader=FileReader(), agents=agents, inventory=inventory, ledger=ledger, gateway=MockBank()
    )
