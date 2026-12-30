"""Command line interface."""

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from acme_invoices.adapters.mock_bank import MockBank
from acme_invoices.adapters.readers import TextReader
from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger
from acme_invoices.agents.offline import OfflineApprover, OfflineCritic, OfflineExtractor
from acme_invoices.domain.errors import SetupError
from acme_invoices.domain.models import Outcome, RunResult
from acme_invoices.orchestrator import Pipeline, Services


def main(argv: Sequence[str] | None = None) -> int:
    """Return 0 for any business outcome, 1 for a failure and 2 for a setup problem."""
    parser = argparse.ArgumentParser(description="Process an invoice.")
    parser.add_argument("--invoice_path", type=Path, required=True)
    parser.add_argument("--inventory_db", type=Path, default=Path("inventory.db"))
    parser.add_argument("--ledger_db", type=Path, default=Path("ledger.db"))
    parser.add_argument("--log_file", type=Path, default=Path("logs/pipeline.jsonl"))
    args = parser.parse_args(argv)

    try:
        if os.environ.get("LLM_PROVIDER", "offline").lower() != "offline":
            raise SetupError("Only offline mode is built so far. Set LLM_PROVIDER=offline.")
        inventory = SqliteInventory(args.inventory_db)
    except SetupError as error:
        print(f"Setup problem: {error}", file=sys.stderr)
        return 2

    handler = _configure_logging(args.log_file)
    try:
        print("Mode: offline (fixed rules, no language model)")
        pipeline = Pipeline(
            Services(
                reader=TextReader(),
                extractor=OfflineExtractor(),
                approver=OfflineApprover(),
                critic=OfflineCritic(),
                inventory=inventory,
                ledger=SqliteLedger(args.ledger_db),
                gateway=MockBank(),
            )
        )
        result = pipeline.process(args.invoice_path)
    finally:
        logging.getLogger("acme_invoices").removeHandler(handler)
        handler.close()
    _show(result)
    return 1 if result.outcome is Outcome.FAILED else 0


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
        rounds = len(result.decision.critique_rounds)
        print(f"3 Approval    {result.decision.decision} after {rounds} review round(s)")
    print(f"\nResult: {result.outcome}\nReason: {result.reason}\nRun ID: {result.run_id}")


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
