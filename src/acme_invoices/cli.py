"""Command line interface."""

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger
from acme_invoices.composition import build_services
from acme_invoices.config import Settings, load_settings
from acme_invoices.domain.errors import SetupError
from acme_invoices.domain.models import Decision, Outcome, RunResult
from acme_invoices.orchestrator import Pipeline
from acme_invoices.spending import Spending


def main(argv: Sequence[str] | None = None) -> int:
    """Return 0 for any business outcome, 1 for a failure and 2 for a setup problem."""
    parser = argparse.ArgumentParser(
        description="Process an invoice, or every invoice in a folder."
    )
    parser.add_argument("--invoice_path", type=Path, required=True, help="a file or a folder")
    parser.add_argument(
        "--details", action="store_true", help="show every stage when processing a folder"
    )
    parser.add_argument("--inventory_db", type=Path, default=Path("inventory.db"))
    parser.add_argument("--ledger_db", type=Path, default=Path("ledger.db"))
    parser.add_argument("--log_file", type=Path, default=Path("logs/pipeline.jsonl"))
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
        paths = _invoice_files(args.invoice_path)
        inventory = SqliteInventory(args.inventory_db)
        spending = Spending(settings.max_spend)
        ledger = SqliteLedger(args.ledger_db)
        pipeline = Pipeline(build_services(settings, inventory, ledger, spending))
    except SetupError as error:
        print(f"Setup problem: {error}", file=sys.stderr)
        return 2

    handler = _configure_logging(args.log_file)
    try:
        print(_mode(settings))
        results = []
        for path in paths:
            results.append(pipeline.process(path))
            if len(paths) == 1 or args.details:
                _show(results[-1])
    finally:
        logging.getLogger("acme_invoices").removeHandler(handler)
        handler.close()
    if len(results) > 1:
        _show_summary(results)
    if settings.provider == "claude":
        print(f"Estimated model cost: ${spending.spent:.4f} (limit ${spending.limit})")
    return 1 if any(result.outcome is Outcome.FAILED for result in results) else 0


def _mode(settings: Settings) -> str:
    if settings.provider == "claude":
        return f"Mode: Claude ({settings.model}). Invoice text is sent to Anthropic."
    return "Mode: offline (fixed rules, no language model)"


def _invoice_files(path: Path) -> list[Path]:
    """List a folder's files in name order, so that results are repeatable."""
    if not path.is_dir():
        return [path]
    files = sorted(p for p in path.iterdir() if p.is_file() and not p.name.startswith("."))
    if not files:
        raise SetupError("The folder contains no files.")
    return files


def _show(result: RunResult) -> None:
    print(f"\nInvoice file  {result.source_name}")
    if invoice := result.invoice:
        print(
            f"1 Ingestion   {invoice.invoice_number or 'no number'}, "
            f"{invoice.vendor_name or 'no vendor'}, {len(invoice.lines)} line(s), "
            f"total {invoice.total} {invoice.currency}"
        )
    if result.report:
        print(f"2 Validation  problems found: {len(result.report.findings)}")
        for finding in result.report.findings:
            print(f"                {finding.severity:<5} {finding.code}: {finding.message}")
    if result.decision:
        rounds = result.decision.critique_rounds
        print(f"3 Approval    {result.decision.decision} after {len(rounds)} review round(s)")
        for number, critique in enumerate(rounds, start=1):
            for objection in critique.objections:
                print(f"                round {number} objection: {objection}")
        for answer in result.decision.checklist:
            mark = "pass" if answer.passed else "FAIL"
            print(f"                {mark}  {answer.item}: {answer.evidence}")
        print(f"4 Payment     {_payment(result)}")
    print(f"\nResult: {result.outcome}\nReason: {result.reason}\nRun ID: {result.run_id}")


def _payment(result: RunResult) -> str:
    if result.outcome is Outcome.PAID and result.invoice:
        return f"Paid {result.invoice.total} to {result.invoice.vendor_name}"
    approved = result.decision is not None and result.decision.decision is Decision.APPROVE
    return "not completed" if approved else "not attempted"


def _show_summary(results: list[RunResult]) -> None:
    width = max(len(result.source_name) for result in results)
    print(f"\nSummary of {len(results)} files\n")
    print(f"{'File':<{width}}  {'Result':<14}  {'Amount':>14}  Reason")
    for result in results:
        invoice = result.invoice
        has_total = invoice is not None and invoice.total is not None
        amount = f"{invoice.total:,.2f} {invoice.currency}" if invoice and has_total else "-"
        print(f"{result.source_name:<{width}}  {result.outcome:<14}  {amount:>14}  {result.reason}")
    print()
    for outcome in Outcome:
        print(f"{outcome:<14}  {sum(result.outcome is outcome for result in results):>3}")
    # Only USD invoices can be paid, so the amounts can be added up.
    paid = [r.invoice.total for r in results if r.outcome is Outcome.PAID and r.invoice]
    print(f"\nTotal paid: {sum((total for total in paid if total), Decimal(0)):,.2f} USD")


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
                "level": record.levelname,
                "run_id": getattr(record, "run_id", None),
                "event": record.getMessage(),
                **getattr(record, "data", {}),
            }
        )


def _configure_logging(path: Path) -> logging.Handler:
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(_JsonFormatter())
    logger = logging.getLogger("acme_invoices")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    return handler
