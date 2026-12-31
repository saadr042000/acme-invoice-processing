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
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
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


def test_rejects_a_suspicious_invoice(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(INVOICES / "invoice_1003.txt") == 0
    assert "Paid" not in capsys.readouterr().out
    assert _runs() == [("REJECTED", "OUT_OF_STOCK,NO_CATALOGUE_PRICE,UNCLEAR_DUE_DATE")]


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
    assert results["invoice_1012.pdf"] == ("PENDING_REVIEW", "NEAR_LIMIT,SCAN_CORRECTED")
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
    monkeypatch.setenv("LLM_PROVIDER", "grok")
    assert _run(INVOICES / "invoice_1001.txt") == 2
    monkeypatch.delenv("LLM_PROVIDER")
    (workspace / "empty").mkdir()
    assert _run(workspace / "empty") == 2
    (workspace / "inventory.db").unlink()
    assert _run(INVOICES / "invoice_1001.txt") == 2
    assert "scripts/init_db.py" in capsys.readouterr().err
