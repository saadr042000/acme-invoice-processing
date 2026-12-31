"""Figures for the summary page. Every figure comes from saved runs; nothing is estimated."""

from decimal import Decimal
from statistics import median

from acme_invoices.domain.models import ExtractedInvoice, Outcome, Record, RunRecord


class Summary(Record):
    counts: dict[Outcome, int]
    paid: Decimal  # in USD, like the amounts below
    rejected: Decimal  # each invoice once, without duplicates or invoices that were paid
    duplicates: int
    without_person: int  # finished by the agents and rules alone
    handled: int  # everything except technical failures
    typical_seconds: float | None
    without_details: int  # saved by an older version, so the amounts are not known


def summarize(runs: tuple[RunRecord, ...]) -> Summary:
    paid: list[ExtractedInvoice] = []
    rejected: list[ExtractedInvoice] = []
    duplicates = 0
    for run in runs:
        case = run.case
        if case is None or case.invoice is None:
            continue
        duplicate = case.report and any(f.code == "DUPLICATE" for f in case.report.findings)
        if duplicate:
            duplicates += 1
        elif not case.invoice.is_usd:
            continue
        elif run.outcome is Outcome.PAID:
            paid.append(case.invoice)
        elif run.outcome is Outcome.REJECTED:
            rejected.append(case.invoice)
    paid_identities = {_identity(invoice) for invoice in paid}
    stopped = {
        _identity(invoice): invoice.total or Decimal(0)
        for invoice in rejected
        if _identity(invoice) not in paid_identities
    }
    seconds = [run.seconds for run in runs if run.seconds is not None]
    finished = (Outcome.PAID, Outcome.REJECTED)
    return Summary(
        counts={outcome: sum(run.outcome is outcome for run in runs) for outcome in Outcome},
        paid=sum((invoice.total or Decimal(0) for invoice in paid), Decimal(0)),
        rejected=sum((max(total, Decimal(0)) for total in stopped.values()), Decimal(0)),
        duplicates=duplicates,
        without_person=sum(run.outcome in finished and not run.by_person for run in runs),
        handled=sum(run.outcome is not Outcome.FAILED for run in runs),
        typical_seconds=median(seconds) if seconds else None,
        without_details=sum(run.case is None for run in runs),
    )


def _identity(invoice: ExtractedInvoice) -> tuple[object, str]:
    return invoice.key, invoice.fingerprint
