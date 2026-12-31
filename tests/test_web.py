"""Use the web page as a person would, without a browser."""

import logging
import shutil
import sqlite3
import sys
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from acme_invoices.adapters.mock_bank import MockBank
from acme_invoices.adapters.sqlite import SqliteLedger, create_inventory
from acme_invoices.domain.models import Outcome
from acme_invoices.observability import stop_logging
from acme_invoices.reporting import summarize
from acme_invoices.web import _file_name, _plain

ROOT = Path(__file__).parents[1]
INVOICES = ROOT / "data" / "invoices"


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["app.py"])
    monkeypatch.setenv("LLM_PROVIDER", "offline")
    create_inventory(tmp_path / "inventory.db")
    shutil.copytree(INVOICES, tmp_path / "data" / "invoices")
    st.cache_resource.clear()
    yield tmp_path
    for handler in list(logging.getLogger("acme_invoices").handlers):
        stop_logging(handler)


def _open() -> AppTest:
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    assert not app.exception
    return app


def _process(app: AppTest, *names: str) -> None:
    app.radio(key="source").set_value("Use the samples").run()
    app.multiselect(key="samples").set_value(list(names)).run()
    app.button(key="process").click().run()
    assert not app.exception


def _process_again(app: AppTest, name: str) -> None:
    _go(app, "Process")
    _process(app, name)
    _go(app, "Review")


def _upload(app: AppTest, name: str, content: bytes) -> None:
    app.file_uploader(key="uploads").upload(name, content).run()
    app.button(key="process").click().run()
    assert not app.exception


def _go(app: AppTest, page: str) -> None:
    app.segmented_control(key="page").set_value(page).run()
    assert not app.exception


def _text(app: AppTest) -> str:
    parts = (app.text, app.markdown, app.caption, app.info, app.warning, app.success, app.error)
    return "\n".join(str(element.value) for group in parts for element in group)


def _decide(app: AppTest, button: str, reason: str = "Checked", name: str = "Dana") -> None:
    app.text_input(key="reviewer").set_value(name).run()
    (waiting,) = SqliteLedger(Path("ledger.db")).waiting()
    app.text_input(key=f"reason-{waiting.run_id}").set_value(reason)
    app.button(key=f"{button}-{waiting.run_id}").click().run()
    assert not app.exception


def test_processes_an_upload_and_shows_every_stage() -> None:
    app = _open()
    assert app.button(key="process").disabled
    _upload(app, "invoice_1001.txt", (INVOICES / "invoice_1001.txt").read_bytes())
    text = _text(app)
    for expected in ("Paid: 1", "INV-1001 from Widgets Inc.", "No problems found.", "VP agent"):
        assert expected in text


def test_all_samples_and_the_results_page() -> None:
    app = _open()
    app.radio(key="source").set_value("Use the samples").run()
    app.checkbox(key="all_samples").check().run()
    app.button(key="process").click().run()
    assert "Rejected: 11" in _text(app)
    _go(app, "Results")
    tiles = {tile.label: tile.value for tile in app.metric}
    assert tiles["Paid"] == "$26,325.00"
    assert tiles["Duplicates stopped"] == "2"
    assert tiles["Finished without a person"] == "85%"
    assert len(app.dataframe[0].value) == 20


def test_a_person_can_approve_and_the_queue_updates() -> None:
    app = _open()
    _process(app, "invoice_1012.pdf")
    _go(app, "Review")
    (waiting,) = SqliteLedger(Path("ledger.db")).waiting()
    assert app.button(key=f"yes-{waiting.run_id}").disabled  # no name was given
    _decide(app, "yes", reason="  ")
    assert "Give a reason" in _text(app)
    _decide(app, "yes")
    text = _text(app)
    assert "approved and paid" in text
    assert "No invoices are waiting" in text
    (run,) = SqliteLedger(Path("ledger.db")).runs()
    assert (run.outcome, run.by_person) == (Outcome.PAID, True)
    assert [event.actor for event in SqliteLedger(Path("ledger.db")).events(run.run_id)][-1] == (
        "human:Dana"
    )


def test_the_amount_to_pay_is_shown_before_approving() -> None:
    app = _open()
    _process(app, "invoice_1004.json")
    _process(app, "invoice_1004_revised.json")
    _go(app, "Review")
    assert _plain("Approving pays 4,050.00 USD.") in _text(app)
    _decide(app, "yes")
    assert "approved and paid" in _text(app)
    _process_again(app, "invoice_1014.xml")
    assert _plain("Approving pays 4,537.50 USD.") in _text(app)
    _decide(app, "yes")
    _go(app, "Results")
    assert {tile.label: tile.value for tile in app.metric}["Paid"] == "$10,477.50"


def test_an_invoice_without_its_details_can_only_be_rejected(workspace: Path) -> None:
    app = _open()
    _process(app, "invoice_1014.xml")
    db = sqlite3.connect(workspace / "ledger.db")
    db.execute("UPDATE runs SET case_file = NULL")
    db.commit()
    db.close()
    _go(app, "Review")
    app.text_input(key="reviewer").set_value("Dana").run()
    (waiting,) = SqliteLedger(Path("ledger.db")).waiting()
    assert app.button(key=f"yes-{waiting.run_id}").disabled
    _decide(app, "no")
    assert "was rejected" in _text(app)


def test_an_unknown_payment_is_confirmed_by_a_person(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(*_: object) -> bool:
        raise TimeoutError

    app = _open()
    with monkeypatch.context() as patch:
        patch.setattr(MockBank, "pay", timeout)
        _process(app, "invoice_1001.txt")
    _go(app, "Review")
    assert "Check with the bank first" in _text(app)
    _decide(app, "no")
    assert "waiting for a decision" in _text(app)
    _decide(app, "yes")
    assert "approved and paid" in _text(app)


def test_two_people_deciding_on_the_same_invoice(workspace: Path) -> None:
    first, second = _open(), _open()
    _process(first, "invoice_1012.pdf")
    for app in (first, second):
        _go(app, "Review")
        app.text_input(key="reviewer").set_value("Dana").run()
    (waiting,) = SqliteLedger(workspace / "ledger.db").waiting()
    SqliteLedger(workspace / "ledger.db").reject(waiting.run_id, "human:Lee", "No")
    second.text_input(key=f"reason-{waiting.run_id}").set_value("ok")
    second.button(key=f"yes-{waiting.run_id}").click().run()
    assert not second.exception
    assert "No invoices are waiting" in _text(second)
    assert SqliteLedger(workspace / "ledger.db").runs()[0].outcome is Outcome.REJECTED


HOSTILE = "![x](https://example.com/a.png) <b>[link](https://example.com)</b> :red[hi] $x$"


def test_invoice_text_cannot_format_the_page() -> None:
    content = (INVOICES / "invoice_1001.txt").read_text().replace("Widgets Inc.", HOSTILE)
    app = _open()
    _upload(app, "a.txt", content.replace("Due Date: 2026-02-01", "Due Date: soon").encode())
    pages = []
    for page in ("Process", "Review", "Results"):
        _go(app, page)
        pages += [str(m.value) for m in (*app.markdown, *app.subheader, *app.warning, *app.caption)]
        pages += [expander.label for expander in app.expander]
    shown = "\n".join(pages)
    assert "example" in shown or HOSTILE in _text(app)
    for active in ("![x](", "<b>", "[link](", ":red[", "$x$"):
        assert active not in shown


def test_plain_escapes_markdown() -> None:
    assert _plain("a\n[b](c)") == r"a \[b\]\(c\)"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("../../etc/passwd.txt", "passwd.txt"),
        ("C:\\files\\a.pdf", "a.pdf"),
        ("..", "invoice"),
        ("a\x00\n;b.txt", "a___b.txt"),
        ("x" * 300 + ".pdf", "x" * 76 + ".pdf"),
    ],
)
def test_uploads_cannot_choose_where_they_are_written(name: str, expected: str) -> None:
    assert _file_name(name) == expected


def test_setup_problems_are_explained(workspace: Path) -> None:
    (workspace / "inventory.db").unlink()
    assert "init" in _open().error[0].value


def test_the_page_opens_an_older_ledger(workspace: Path) -> None:
    ledger = SqliteLedger(workspace / "ledger.db")
    app = _open()
    _process(app, "invoice_1001.txt")
    db = sqlite3.connect(workspace / "ledger.db")
    db.execute("ALTER TABLE runs DROP COLUMN seconds")
    db.execute("UPDATE runs SET case_file = NULL")
    db.commit()
    db.close()
    _go(app, "Results")
    assert "older version" in _text(app)
    assert ledger.runs()[0].case is None


def test_rejected_totals_count_each_invoice_once() -> None:
    app = _open()
    _process(app, "invoice_1002.txt")
    _process(app, "invoice_1002.txt")
    summary = summarize(SqliteLedger(Path("ledger.db")).runs())
    assert summary.counts[Outcome.REJECTED] == 2
    assert summary.rejected == Decimal("15000.00")
    assert summary.typical_seconds is not None
