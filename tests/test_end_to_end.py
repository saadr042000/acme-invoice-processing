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
    assert "Paid 5000.00 to Widgets Inc." in output
    assert "Result: PAID" in output

    assert _run(INVOICES / "invoice_1001.txt") == 0
    assert "Paid" not in capsys.readouterr().out
    assert _runs() == [("PAID", ""), ("REJECTED", "DUPLICATE")]


def test_rejects_a_suspicious_invoice(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(INVOICES / "invoice_1003.txt") == 0
    assert "Paid" not in capsys.readouterr().out
    assert _runs() == [("REJECTED", "OUT_OF_STOCK,UNCLEAR_DUE_DATE")]


def test_never_pays_an_invoice_it_cannot_read_yet(capsys: pytest.CaptureFixture[str]) -> None:
    readable = {"invoice_1001.txt", "invoice_1003.txt"}
    for path in INVOICES.iterdir():
        if path.name not in readable:
            assert _run(path) == 1, path.name
    assert "Paid" not in capsys.readouterr().out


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
    def broken(self: SqliteInventory, item: str) -> int:
        if not item:
            return 0
        raise RuntimeError("secret detail")

    monkeypatch.setattr(SqliteInventory, "stock_of", broken)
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
    (workspace / "inventory.db").unlink()
    assert _run(INVOICES / "invoice_1001.txt") == 2
    assert "scripts/init_db.py" in capsys.readouterr().err
