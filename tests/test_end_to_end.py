"""Run the command line program as a user would."""

import json
import sqlite3
from pathlib import Path

import pytest

from acme_invoices.adapters.sqlite import SqliteInventory, create_inventory
from acme_invoices.cli import main

INVOICES = Path(__file__).parents[1] / "data" / "invoices"


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    for name in (
        "LLM_PROVIDER",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_MODEL",
        "MAX_SPEND_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    create_inventory(tmp_path / "inventory.db")
    return tmp_path


def _run(path: Path) -> int:
    return main([f"--invoice_path={path}"])


def _runs() -> list[tuple[str, str]]:
    db = sqlite3.connect("ledger.db")
    rows = db.execute("SELECT outcome, findings FROM runs ORDER BY rowid").fetchall()
    db.close()
    return [(outcome, ",".join(f["code"] for f in json.loads(found))) for outcome, found in rows]


def test_pays_a_clean_invoice_once(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(INVOICES / "invoice_1001.txt") == 0
    output = capsys.readouterr().out
    assert "4 Payment     Paid 5000.00 to Widgets Inc." in output
    assert "Result: PAID" in output

    assert _run(INVOICES / "invoice_1001.txt") == 0
    assert "4 Payment     not attempted" in capsys.readouterr().out
    assert _runs() == [("PAID", ""), ("REJECTED", "DUPLICATE")]


LARGE = """Vendor: Precision Parts Ltd.
Invoice Number: INV-9001
Date: 2026-01-01
Due Date: 2026-01-31
Items:
  WidgetA  qty: 15  unit price: $250.00
  WidgetB  qty: 10  unit price: $500.00
  GadgetX  qty: 5  unit price: $750.00

Total Amount: $12,500.00
Payment Terms: Net 30
"""


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        (("", ""), "PAID"),
        (("Net 30", "Immediate"), "PENDING_REVIEW"),  # the terms cannot be confirmed
        (("Net 30", "Net 30\nNotes: Pay immediately!"), "PENDING_REVIEW"),
        (("250.00", "300.00"), "REJECTED"),  # the total no longer adds up
    ],
)
def test_large_invoices_get_extra_scrutiny(
    change: tuple[str, str], outcome: str, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = workspace / "large.txt"
    path.write_text(LARGE.replace(*change) if change[0] else LARGE)
    assert _run(path) == 0
    assert _runs()[0][0] == outcome
    assert "PRESSURE: " in capsys.readouterr().out


POUNDS = """Vendor: Precision Parts Ltd.
Invoice Number: INV-9002
Date: 2026-01-01
Due Date: 2026-01-31
Items:
  WidgetA  qty: 2  unit price: £192.00

Shipping: £7,616.00
Total Amount: £8,000.00
Payment Terms: Net 30
"""


def test_pounds_are_converted_before_the_scrutiny_limit_is_checked(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (workspace / "pounds.txt").write_text(POUNDS)
    assert _run(workspace / "pounds.txt") == 0
    assert _runs() == [("PENDING_REVIEW", "VENDOR_CURRENCY,FOREIGN_CURRENCY")]
    output = capsys.readouterr().out
    assert "8,000.00 GBP is 10,400.00 USD" in output
    assert "PRESSURE: " in output  # the checklist for invoices over 10,000 USD


def test_an_invoice_in_two_currencies_is_refused(workspace: Path) -> None:
    (workspace / "mixed.txt").write_text(POUNDS.replace("Shipping: £", "Shipping: $"))
    assert _run(workspace / "mixed.txt") == 1
    assert _runs() == [("FAILED", "")]


def test_rejects_a_suspicious_invoice(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(INVOICES / "invoice_1003.txt") == 0
    assert "Paid" not in capsys.readouterr().out
    assert _runs() == [
        (
            "REJECTED",
            "VENDOR_BLOCKED,OUT_OF_STOCK,NO_CATALOGUE_PRICE,UNCLEAR_DUE_DATE,PRESSURE_TO_PAY",
        )
    ]


def test_processes_a_folder_and_pays_each_invoice_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run(INVOICES) == 0
    output = capsys.readouterr().out
    assert "Total paid: 26,325.00 USD" in output
    assert "1 Ingestion" not in output  # details are optional for a folder
    assert "Summary of 20 files" in output

    results = dict(zip(sorted(p.name for p in INVOICES.iterdir()), _runs(), strict=True))
    assert results["invoice_1004_revised.json"] == ("PENDING_REVIEW", "REVISION")
    assert results["invoice_1012.pdf"] == (
        "PENDING_REVIEW",
        "UNKNOWN_VENDOR,NEAR_LIMIT,SCAN_CORRECTED,CHANGED_IDENTITY",
    )
    assert results["invoice_1012.txt"][0] == "REJECTED"
    assert results["invoice_1011.txt"] == ("REJECTED", "DUPLICATE")
    assert results["invoice_1013.pdf"][0] == "REJECTED"


def test_details_show_every_stage_for_a_folder(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([f"--invoice_path={INVOICES}", "--details"]) == 0
    assert capsys.readouterr().out.count("1 Ingestion") == 20


def test_one_bad_file_does_not_stop_a_folder(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = workspace / "inbox"
    folder.mkdir()
    (folder / ".hidden").write_text("ignored")
    (folder / "a.docx").write_text("unsupported")
    (folder / "b.txt").write_bytes((INVOICES / "invoice_1001.txt").read_bytes())
    assert _run(folder) == 1
    assert [outcome for outcome, _ in _runs()] == ["FAILED", "PAID"]


def test_logs_are_json_without_invoice_text(workspace: Path) -> None:
    _run(INVOICES / "invoice_1003.txt")
    text = (workspace / "logs" / "pipeline.jsonl").read_text()
    events = [json.loads(row) for row in text.splitlines()]
    assert [event["event"] for event in events] == [
        "ingestion",
        "validation",
        "approval",
        "finished",
    ]
    assert len({event["run_id"] for event in events}) == 1
    assert "Fraudster" not in text


def test_an_unexpected_error_is_recorded_and_not_leaked(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(self: SqliteInventory, item: str) -> None:
        if not item:
            return
        raise RuntimeError("secret detail")

    monkeypatch.setattr(SqliteInventory, "find", broken)
    assert _run(INVOICES / "invoice_1001.txt") == 1
    assert _runs() == [("FAILED", "")]
    log = (workspace / "logs" / "pipeline.jsonl").read_text()
    assert "RuntimeError" in log
    assert "secret detail" not in log + capsys.readouterr().out


def test_setup_problems(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "other")
    assert _run(INVOICES / "invoice_1001.txt") == 2
    monkeypatch.delenv("LLM_PROVIDER")
    (workspace / "empty").mkdir()
    assert _run(workspace / "empty") == 2
    (workspace / "inventory.db").unlink()
    assert _run(INVOICES / "invoice_1001.txt") == 2
    assert "scripts/init_db.py" in capsys.readouterr().err
