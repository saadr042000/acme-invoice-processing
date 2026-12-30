"""Keep the acceptance table in step with the sample invoices."""

import json
from pathlib import Path

DATA = Path(__file__).parents[1] / "data"
OUTCOMES = {"PAID", "REJECTED", "PENDING_REVIEW"}


def test_every_sample_invoice_has_a_valid_expected_outcome() -> None:
    expected: dict[str, list[str]] = json.loads(
        (DATA / "expected_outcomes.json").read_text(encoding="utf-8")
    )
    samples = {path.name for path in (DATA / "invoices").iterdir()}

    assert expected.keys() == samples
    # The first value is the offline result; any others are acceptable with a live model.
    assert all(allowed and set(allowed) <= OUTCOMES for allowed in expected.values())
