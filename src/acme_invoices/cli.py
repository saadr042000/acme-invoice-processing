"""Command line interface."""

import argparse
import json
import logging
import shlex
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from acme_invoices.adapters.mock_bank import MockBank
from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger
from acme_invoices.composition import build_services
from acme_invoices.config import Settings, load_settings
from acme_invoices.domain.errors import ReviewError, SetupError
from acme_invoices.domain.models import Decision, Need, Outcome, RunResult
from acme_invoices.orchestrator import Pipeline
from acme_invoices.reviews import ReviewDesk
from acme_invoices.spending import Spending

LEDGER = Path("ledger.db")
SHORT_ID = 8  # characters of a run ID, enough to tell waiting invoices apart


def main(argv: Sequence[str] | None = None) -> int:
    """Return 0 for any business outcome, 1 for a failure and 2 for a setup problem."""
    parser = argparse.ArgumentParser(
        description="Process invoices, or decide on the ones that wait for a person."
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--invoice_path", type=Path, help="process a file or a folder")
    action.add_argument("--reviews", action="store_true", help="list the waiting invoices")
    action.add_argument("--approve", metavar="ID", help="approve and pay a waiting invoice")
    action.add_argument("--reject", metavar="ID", help="reject a waiting invoice")
    action.add_argument("--confirm_paid", metavar="ID", help="the bank says it was paid")
    action.add_argument("--confirm_not_paid", metavar="ID", help="the bank says it was not paid")
    parser.add_argument("--reviewer", default="", help="your name, recorded with your decision")
    parser.add_argument("--reason", default="", help="why, recorded with your decision")
    parser.add_argument(
        "--details", action="store_true", help="show every stage when processing a folder"
    )
    parser.add_argument("--inventory_db", type=Path, default=Path("inventory.db"))
    parser.add_argument("--ledger_db", type=Path, default=LEDGER)
    parser.add_argument("--log_file", type=Path, default=Path("logs/pipeline.jsonl"))
    args = parser.parse_args(argv)
    return _review(args) if args.invoice_path is None else _process(args)


def _process(args: argparse.Namespace) -> int:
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
        _stop_logging(handler)
    if len(results) > 1:
        _show_summary(results)
    if settings.provider == "claude":
        print(f"Estimated model cost: ${spending.spent:.4f} (limit ${spending.limit})")
    if waiting := sum(result.outcome is Outcome.PENDING_REVIEW for result in results):
        print(f"\nWaiting for a person: {waiting}. To see them:\n{_command(args, '--reviews')}")
    return 1 if any(result.outcome is Outcome.FAILED for result in results) else 0


def _review(args: argparse.Namespace) -> int:
    """Return 0 if the request was carried out, and 1 if not."""
    desk = ReviewDesk(SqliteLedger(args.ledger_db), MockBank())
    if args.reviews:
        _show_waiting(desk, args)
        return 0
    handler = _configure_logging(args.log_file)
    who = (args.reviewer, args.reason)
    try:
        if args.approve is not None:
            outcome, message = desk.approve(args.approve, *who)
            print(f"Result: {outcome}\nReason: {message}")
            if outcome is not Outcome.PAID:
                print("Nothing is closed: the invoice is still waiting. To see it:")
                print(_command(args, "--reviews"))
                return 1
        elif args.reject is not None:
            desk.reject(args.reject, *who)
            print("Result: REJECTED")
        elif args.confirm_paid is not None:
            desk.confirm_payment(args.confirm_paid, *who, paid=True)
            print("Result: PAID")
        else:
            desk.confirm_payment(args.confirm_not_paid, *who, paid=False)
            print("Not paid. The invoice is waiting again: approve or reject it.")
    except ReviewError as error:
        print(f"Not done: {error}", file=sys.stderr)
        return 1
    finally:
        _stop_logging(handler)
    return 0


def _command(args: argparse.Namespace, action: str) -> str:
    """A command to copy, using the same ledger as this run."""
    ledger = "" if args.ledger_db == LEDGER else f" --ledger_db={shlex.quote(str(args.ledger_db))}"
    return f"python main.py {action}{ledger}"


def _show_waiting(desk: ReviewDesk, args: argparse.Namespace) -> None:
    invoices = desk.waiting()
    if not invoices:
        print("No invoices are waiting for a person.")
        return
    for waiting in invoices:
        print(
            f"\n{waiting.run_id[:SHORT_ID]}  {waiting.source_name}  {waiting.recorded_at:%d %b %Y}"
        )
        if waiting.case and (invoice := waiting.case.invoice):
            print(
                f"  Invoice   {invoice.invoice_number}, {invoice.vendor_name}, "
                f"{invoice.total} {invoice.currency}"
            )
        for finding in waiting.case.report.findings if waiting.case and waiting.case.report else ():
            print(f"  {finding.severity:<8}  {finding.code}: {finding.message}")
        print(f"  Reason    {waiting.reason}")
        if waiting.need is Need.PAYMENT_CHECK:
            print("  To do     Check with the bank, then use --confirm_paid or --confirm_not_paid")
        elif obstacle := desk.obstacle(waiting):
            print(f"  To do     Use --reject. It cannot be approved: {obstacle}")
        else:
            print("  To do     Use --approve or --reject")
    print(f"\nWaiting: {len(invoices)}")
    if first := next((w for w in invoices if w.need is Need.DECISION), None):
        example = f'--reject {first.run_id[:SHORT_ID]} --reviewer "Your name" --reason "Why"'
        print(f"To decide, for example:\n{_command(args, example)}")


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


def _stop_logging(handler: logging.Handler) -> None:
    logging.getLogger("acme_invoices").removeHandler(handler)
    handler.close()
