from decimal import Decimal
from pathlib import Path

import pytest

from acme_invoices.config import DEFAULT_MODEL, Settings, load_settings
from acme_invoices.domain.errors import SetupError


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "CLAUDE_MODEL", "MAX_SPEND_USD"):
        monkeypatch.delenv(name, raising=False)


def _load(tmp_path: Path, text: str) -> Settings:
    path = tmp_path / ".env"
    path.write_text(text)
    return load_settings(path)


def test_offline_without_a_key(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "missing").provider == "offline"


def test_a_key_selects_claude_and_stays_hidden(tmp_path: Path) -> None:
    settings = _load(tmp_path, "ANTHROPIC_API_KEY=very-secret\nMAX_SPEND_USD=0.25")
    assert (settings.provider, settings.model) == ("claude", DEFAULT_MODEL)
    assert settings.max_spend == Decimal("0.25")
    assert "very-secret" not in repr(settings)


def test_the_environment_wins_over_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "offline")
    assert _load(tmp_path, "ANTHROPIC_API_KEY=k\nLLM_PROVIDER=claude").provider == "offline"


@pytest.mark.parametrize(
    "text",
    [
        "LLM_PROVIDER=other",
        "CLAUDE_MODEL=unknown",
        "MAX_SPEND_USD=lots",
        "MAX_SPEND_USD=0",
        "MAX_SPEND_USD=NaN",
        "MAX_SPEND_USD=Infinity",
    ],
)
def test_refuses_unusable_settings(text: str, tmp_path: Path) -> None:
    with pytest.raises(SetupError):
        _load(tmp_path, text)
