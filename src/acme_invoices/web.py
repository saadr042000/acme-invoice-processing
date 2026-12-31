"""The web page: process invoices, decide on waiting ones, and see the results.

It only displays and collects. Every rule lives in the pipeline and the review desk, so the page
cannot do anything that the command line would refuse. Invoice text is shown with st.text, or
escaped, so that an invoice cannot add links, images or formatting to the page.
"""

import argparse
import re
import sys
import tempfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import streamlit as st

from acme_invoices.adapters.mock_bank import MockBank
from acme_invoices.adapters.readers import SUPPORTED
from acme_invoices.adapters.sqlite import SqliteInventory, SqliteLedger
from acme_invoices.composition import build_services
from acme_invoices.config import Settings, load_settings
from acme_invoices.domain.errors import ReviewError, SetupError
from acme_invoices.domain.models import (
    ExtractedInvoice,
    Need,
    Outcome,
    RunResult,
    Severity,
    WaitingInvoice,
)
from acme_invoices.observability import start_logging
from acme_invoices.orchestrator import Pipeline
from acme_invoices.reporting import summarize
from acme_invoices.reviews import ReviewDesk
from acme_invoices.spending import Spending

SAMPLES = Path("data/invoices")
PROCESS, REVIEW, RESULTS = "Process", "Review", "Results"

# Each state has a label and an icon, so that it never depends on color alone.
OUTCOMES = {
    Outcome.PAID: ("Paid", ":material/check_circle:", "green"),
    Outcome.REJECTED: ("Rejected", ":material/block:", "red"),
    Outcome.PENDING_REVIEW: ("Waiting for a person", ":material/pending:", "orange"),
    Outcome.FAILED: ("Failed", ":material/error:", "gray"),
}
SEVERITIES = {
    Severity.BLOCK: "Block (cannot be paid)",
    Severity.HOLD: "Hold (a person must decide)",
    Severity.NOTE: "Note",
}


def main() -> None:
    st.set_page_config(
        page_title="Acme invoices", page_icon=":material/receipt_long:", layout="wide"
    )
    args = _arguments()
    try:
        settings = load_settings()
        inventory = SqliteInventory(args.inventory_db)
    except SetupError as error:
        st.error(_plain(f"Setup problem: {error}"))
        return
    ledger = SqliteLedger(args.ledger_db)
    _log_to(args.log_file.resolve())

    st.title("Invoice processing")
    settings = _sidebar(settings, args.ledger_db)
    desk = ReviewDesk(ledger, MockBank(), inventory)
    waiting = desk.waiting()
    page = st.segmented_control(
        "Page",
        [PROCESS, REVIEW, RESULTS],
        default=PROCESS,
        required=True,
        format_func=lambda name: f"{name} ({len(waiting)})" if name == REVIEW else name,
        key="page",
        label_visibility="collapsed",
    )
    if page == REVIEW:
        _review_page(desk, waiting)
    elif page == RESULTS:
        _results_page(ledger)
    else:
        _process_page(settings, inventory, ledger)


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m streamlit run app.py --")
    parser.add_argument("--inventory_db", type=Path, default=Path("inventory.db"))
    parser.add_argument("--ledger_db", type=Path, default=Path("ledger.db"))
    parser.add_argument("--log_file", type=Path, default=Path("logs/pipeline.jsonl"))
    return parser.parse_args(sys.argv[1:])


@st.cache_resource
def _log_to(path: Path) -> None:
    """Start logging once, not on every refresh of the page."""
    start_logging(path)


def _sidebar(settings: Settings, ledger_db: Path) -> Settings:
    with st.sidebar:
        if settings.provider == "claude":
            if st.toggle("Use Claude", value=True, key="use_claude"):
                st.caption(
                    f"Model: {settings.model}. Invoice text is sent to Anthropic. "
                    f"Each batch can cost up to \\${settings.max_spend}."
                )
            else:
                settings = replace(settings, provider="offline")
        if settings.provider == "offline":
            st.caption("Offline mode: fixed rules, no language model and no cost.")
        st.caption(f"Ledger: {_plain(ledger_db.name)}")
    return settings


# Process


def _process_page(settings: Settings, inventory: SqliteInventory, ledger: SqliteLedger) -> None:
    samples = sorted(p for p in SAMPLES.glob("*") if p.suffix.lower() in SUPPORTED)
    source = "Upload"
    if samples:
        source = st.radio("Invoices", ["Upload", "Use the samples"], horizontal=True, key="source")
    if source == "Upload":
        uploads = st.file_uploader(
            "Invoice files",
            type=[suffix.lstrip(".") for suffix in sorted(SUPPORTED)],
            accept_multiple_files=True,
            key="uploads",
        )
        files = [(file.name, file.getvalue()) for file in uploads]
    else:
        every = st.checkbox(f"All {len(samples)} samples", key="all_samples")
        names = [path.name for path in samples]
        chosen = st.multiselect("Samples", names, key="samples", disabled=every)
        wanted = names if every else chosen
        files = [(path.name, path.read_bytes()) for path in samples if path.name in wanted]

    label = "Process 1 invoice" if len(files) == 1 else f"Process {len(files) or ''} invoices"
    if st.button(label.replace("  ", " "), type="primary", disabled=not files, key="process"):
        _process(files, settings, inventory, ledger)
        st.rerun()  # so that the number of waiting invoices is up to date

    results: list[RunResult] = st.session_state.get("results", [])
    if message := st.session_state.get("problem"):
        st.error(_plain(message))
    if not results:
        return
    st.subheader("This batch")
    counts = [
        f"{OUTCOMES[outcome][1]} {OUTCOMES[outcome][0]}: {count}"
        for outcome in Outcome
        if (count := sum(result.outcome is outcome for result in results))
    ]
    st.markdown(" &emsp; ".join(counts))
    if (cost := st.session_state.get("cost")) is not None:
        st.caption(f"Estimated model cost: \\${cost:.4f}")
    for result in results:
        label, icon, _ = OUTCOMES[result.outcome]
        title = f"{label}: {_plain(result.source_name)}, {_plain(_amount(result.invoice))}"
        with st.expander(title, icon=icon, expanded=len(results) == 1):
            _show_case(result, result.outcome, result.reason)


def _process(
    files: list[tuple[str, bytes]],
    settings: Settings,
    inventory: SqliteInventory,
    ledger: SqliteLedger,
) -> None:
    results: list[RunResult] = []
    st.session_state.update(results=results, problem=None, cost=None)
    spending = Spending(settings.max_spend)
    try:
        pipeline = Pipeline(build_services(settings, inventory, ledger, spending))
    except SetupError as error:
        st.session_state.problem = f"Setup problem: {error}"
        return
    progress = st.progress(0.0)
    for number, (name, content) in enumerate(files):
        progress.progress(
            number / len(files), text=_plain(f"{number + 1} of {len(files)}: {_file_name(name)}")
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / _file_name(name)
            path.write_bytes(content)
            results.append(pipeline.process(path))
    if settings.provider == "claude":
        st.session_state.cost = spending.spent


def _file_name(name: str) -> str:
    """Keep only a short, plain name, so that an upload cannot choose where it is written."""
    base = re.split(r"[/\\]", name)[-1]
    return re.sub(r"[^\w .()-]", "_", base)[-80:].lstrip(". ") or "invoice"


# Review


def _review_page(desk: ReviewDesk, waiting: tuple[WaitingInvoice, ...]) -> None:
    if notice := st.session_state.pop("notice", None):
        kind, text = notice
        (st.success if kind == "done" else st.warning)(_plain(text))
    if not waiting:
        st.info("No invoices are waiting for a person.")
        return
    # Streamlit forgets a field that is not on screen, so the name is also kept separately.
    st.session_state.setdefault("reviewer", st.session_state.get("saved_reviewer", ""))
    reviewer = st.text_input(
        "Your name",
        key="reviewer",
        placeholder="Needed before you can decide. Recorded with every decision.",
        width=480,
    )
    st.session_state.saved_reviewer = reviewer
    for invoice in waiting:
        with st.container(border=True):
            _review_card(desk, invoice, reviewer)


def _review_card(desk: ReviewDesk, waiting: WaitingInvoice, reviewer: str) -> None:
    invoice = waiting.case.invoice if waiting.case else None
    vendor = (invoice.vendor_name if invoice else None) or waiting.source_name
    st.subheader(f"{_plain(vendor)}, {_plain(_amount(invoice))}", anchor=False)
    st.caption(_plain(f"{_number_of(waiting)}, {waiting.source_name}"))
    st.text(waiting.reason)
    checking = waiting.need is Need.PAYMENT_CHECK
    obstacle = None if checking else desk.obstacle(waiting)
    quote = None if checking or obstacle else desk.quote(waiting)
    if checking:
        st.warning("A payment was started and its result is unknown. Check with the bank first.")
    elif obstacle:
        st.warning(_plain(f"This cannot be approved yet: {obstacle}."))
    elif quote:
        # The reason often explains the amount already.
        detail = "" if quote.explanation in waiting.reason else quote.explanation
        st.info(_plain(f"Approving pays {quote.due_usd:,.2f} USD. {detail}"))
    if waiting.case:
        with st.expander("Invoice, findings and the agents' reasoning"):
            _show_case(waiting.case, Outcome.PENDING_REVIEW)

    confirming = st.session_state.get("confirming")
    if quote and confirming and confirming["run_id"] == waiting.run_id:
        _confirm(desk, waiting, reviewer, confirming["reason"], confirming["due"], quote.due_usd)
        return

    with st.form(f"review-{waiting.run_id}", border=False):
        reason = st.text_input(
            "Reason", key=f"reason-{waiting.run_id}", placeholder="Recorded with your decision"
        )
        ready = bool(reviewer.strip())
        with st.container(horizontal=True):
            yes = st.form_submit_button(
                "The bank paid it" if checking else "Approve",
                key=f"yes-{waiting.run_id}",
                type="primary",
                disabled=not ready or obstacle is not None,
            )
            no = st.form_submit_button(
                "The bank did not pay it" if checking else "Reject",
                key=f"no-{waiting.run_id}",
                disabled=not ready,
            )
    if yes and quote:
        if not reason.strip():
            st.error("Give a reason first.")
            return
        st.session_state.confirming = {
            "run_id": waiting.run_id,
            "reason": reason,
            "due": quote.due_usd,
        }
        st.rerun()
    elif yes or no:
        _carry_out(desk, waiting, reviewer, reason, yes=yes)


def _confirm(
    desk: ReviewDesk,
    waiting: WaitingInvoice,
    reviewer: str,
    reason: str,
    shown: Decimal,
    due: Decimal,
) -> None:
    """Ask once more before money moves, since a payment cannot be undone here."""
    invoice = waiting.case.invoice if waiting.case else None
    vendor = (invoice.vendor_name if invoice else None) or "the vendor"
    if due != shown:  # another version was paid since the reviewer pressed Approve
        st.warning(_plain(f"The amount has changed from {shown:,.2f} to {due:,.2f} USD."))
    if due:
        st.markdown(f"**Pay {_plain(f'{due:,.2f} USD to {vendor}')}?** This cannot be undone.")
    else:
        st.markdown("**Approve without a payment?** Nothing is due. This cannot be undone.")
    st.text(f"Reason: {reason}")
    with st.container(horizontal=True):
        # First, where Approve was, so that a double click cannot pay by accident.
        back = st.button("Go back", key=f"back-{waiting.run_id}")
        pay = st.button(
            f"Pay {due:,.2f} USD" if due else "Approve without a payment",
            key=f"pay-{waiting.run_id}",
            type="primary",
            disabled=not reviewer.strip(),
        )
    if pay or back:
        st.session_state.confirming = None
    if pay:
        _carry_out(desk, waiting, reviewer, reason, yes=True)
    elif back:
        st.rerun()


def _carry_out(
    desk: ReviewDesk, waiting: WaitingInvoice, reviewer: str, reason: str, *, yes: bool
) -> None:
    try:
        st.session_state.notice = _decide(desk, waiting, reviewer, reason, yes=yes)
    except ReviewError as error:
        st.error(_plain(str(error)))
    else:
        st.rerun()


def _decide(
    desk: ReviewDesk, waiting: WaitingInvoice, reviewer: str, reason: str, *, yes: bool
) -> tuple[str, str]:
    """Carry out the decision. Return how it went and a message."""
    who, name = (waiting.run_id, reviewer, reason), _number_of(waiting)
    if waiting.need is Need.PAYMENT_CHECK:
        desk.confirm_payment(*who, paid=yes)
        result = "is recorded as paid" if yes else "was not paid and is waiting for a decision"
        return "done", f"{name} {result}."
    if not yes:
        desk.reject(*who)
        return "done", f"{name} was rejected."
    quote = desk.quote(waiting)
    outcome, message = desk.approve(*who)
    if outcome is Outcome.PAID:
        paid = (
            f"{quote.due_usd:,.2f} USD was paid" if quote and quote.due_usd else "Nothing was due"
        )
        return "done", f"{name} was approved. {paid}."
    return "problem", f"{name} was not paid and is still waiting. {message}"


def _number_of(waiting: WaitingInvoice) -> str:
    invoice = waiting.case.invoice if waiting.case else None
    return (invoice.invoice_number if invoice else None) or waiting.source_name


# Results


def _results_page(ledger: SqliteLedger) -> None:
    runs = ledger.runs()
    if not runs:
        st.info("Nothing has been processed yet.")
        return
    summary = summarize(runs)
    share = f"{summary.without_person / summary.handled:.0%}" if summary.handled else "-"
    seconds = summary.typical_seconds
    time = "-" if seconds is None else f"{seconds:.1f} s" if seconds >= 0.1 else "< 0.1 s"
    with st.container(horizontal=True):  # tiles wrap on a narrow screen
        for label, value, explanation in (
            (
                "Paid",
                f"${summary.paid:,.2f}",
                "All money sent, in USD. For a revised invoice, only the difference.",
            ),
            (
                "Rejected",
                f"${summary.rejected:,.2f}",
                "The totals of rejected invoices in USD, each counted once. Duplicates and "
                "invoices that were paid later are left out. This is not a claim of money saved.",
            ),
            ("Duplicates stopped", summary.duplicates, "Files sent again after payment or review."),
            (
                "Finished without a person",
                share,
                f"{summary.without_person} of {summary.handled} runs, not counting failures.",
            ),
            (
                "Typical time",
                time,
                "The median processing time of one invoice, without waiting for a person.",
            ),
        ):
            st.metric(label, value, help=explanation, border=True, width="content")
    if summary.without_details:
        st.caption(
            f"{summary.without_details} runs were saved by an older version, "
            "so their rejected amounts are not included."
        )

    outcomes = st.pills(
        "Show",
        list(Outcome),
        selection_mode="multi",
        format_func=lambda outcome: f"{OUTCOMES[outcome][0]} ({summary.counts[outcome]})",
        key="outcomes",
    )
    shown = [run for run in runs if not outcomes or run.outcome in outcomes]
    selected = st.dataframe(
        [
            {
                "Invoice": run.case.invoice.invoice_number
                if run.case and run.case.invoice
                else None,
                "Result": OUTCOMES[run.outcome][0],
                "Vendor": run.case.invoice.vendor_name if run.case and run.case.invoice else None,
                "Total": _number(run.case.invoice.total if run.case and run.case.invoice else None),
                "Currency": run.case.invoice.currency if run.case and run.case.invoice else None,
                "Paid (USD)": _number(run.paid_usd if run.outcome is Outcome.PAID else None),
                "Reason": run.reason,
                "File": run.source_name,
                "Processed": run.recorded_at.astimezone().strftime("%d %b %Y %H:%M"),
            }
            for run in shown
        ],
        hide_index=True,
        placeholder="",
        column_config={
            name: st.column_config.NumberColumn(format="accounting")
            for name in ("Total", "Paid (USD)")
        },
        on_select="rerun",
        selection_mode="single-row",
        key=f"runs-{'-'.join(sorted(outcomes))}",  # a filter change clears the selection
    )
    rows = selected["selection"]["rows"]
    if not rows or rows[0] >= len(shown):
        st.caption("Select a row to see every stage and the full history.")
        return
    run = shown[rows[0]]
    with st.container(border=True):
        st.subheader(_plain(run.source_name), anchor=False)
        if run.case:
            _show_case(run.case, run.outcome, run.reason)
        else:
            st.text(run.reason)
        st.markdown("**History**")
        st.dataframe(
            [
                {
                    "Time": event.at.astimezone().strftime("%d %b %Y %H:%M:%S"),
                    "Event": event.event.replace("_", " ").capitalize(),
                    "By": event.actor,
                    "Reason": event.reason,
                }
                for event in ledger.events(run.run_id)
            ],
            hide_index=True,
        )


# Shared


def _show_case(case: RunResult, outcome: Outcome, reason: str | None = None) -> None:
    """Show each stage. The outcome is passed in, since a person may have changed it."""
    label, icon, color = OUTCOMES[outcome]
    st.badge(label, icon=icon, color=color)  # type: ignore[arg-type]
    if reason:
        st.text(reason)
    if invoice := case.invoice:
        st.markdown("**1. Ingestion**")
        st.text(
            f"Invoice {invoice.invoice_number or 'without a number'} from "
            f"{invoice.vendor_name or 'an unnamed vendor'}, {_amount(invoice)}, "
            f"due {invoice.due_date or invoice.due_date_raw or 'date missing'}"
        )
        st.dataframe(
            [
                {
                    "Item": line.item,
                    "Quantity": _number(line.quantity),
                    "Unit price": _number(line.unit_price),
                }
                for line in invoice.lines
            ],
            hide_index=True,
            width="content",
        )
    if case.report:
        st.markdown("**2. Validation**")
        if not case.report.findings:
            st.text("No problems found.")
        for finding in case.report.findings:
            source = ", found by the agent" if finding.source == "agent" else ""
            st.text(f"{SEVERITIES[finding.severity]}{source}: {finding.message}")
    if decision := case.decision:
        st.markdown("**3. Approval**")
        st.text(f"The VP agent's decision: {decision.decision.lower()}. {decision.reasoning}")
        for number, critique in enumerate(decision.critique_rounds, start=1):
            for objection in critique.objections:
                st.text(f"Critic, round {number}: {objection}")
        for answer in decision.checklist:
            mark = "Pass" if answer.passed else "Fail"
            st.text(f"Checklist, {answer.item.lower()}: {mark}. {answer.evidence}")
        st.markdown("**4. Payment**")
        # A waiting invoice may have an unknown payment result, so it is not called unpaid.
        endings = {Outcome.PAID: "Paid.", Outcome.PENDING_REVIEW: "Not completed."}
        st.text(endings.get(outcome, "Not paid."))


def _amount(invoice: ExtractedInvoice | None) -> str:
    if invoice is None or invoice.total is None:
        return "no total"
    return f"{invoice.total:,.2f} {invoice.currency}"


def _number(value: Decimal | None) -> float | None:
    """For display only. Money is never calculated with floating point."""
    return None if value is None else float(value)


def _plain(text: str) -> str:
    """Escape Markdown, for places that cannot show plain text."""
    return re.sub(r"([\\`*_{}\[\]()#+.!|<>~$:&-])", r"\\\1", " ".join(text.split()))
