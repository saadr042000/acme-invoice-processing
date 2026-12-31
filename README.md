# Acme invoice processing

Acme Corp loses $2M a year on manual invoice handling, with a 30% error rate and 5-day delays. This prototype
reads an invoice, checks it, decides on it with a written reason, and pays it once. People only see the ones that need
their judgement. Built for the [Galatiq case](https://github.com/galatiq-ai/galatiq-case-invoices).

## What it does for the business

| Acme's problem | What the system does | On the 20 sample invoices, with Claude |
|---|---|---|
| 5-day delays | Decides in one pass, with no email chain | All 20 in 2.5 minutes, about 7.5 seconds each |
| Staff time | Finishes clear cases alone, and explains the rest | 17 finished without a person, 3 waiting for one |
| 30% error rate | Recomputes every total and checks stock, prices, vendors and dates | Every problem that the brief lists was found |
| Fraud and double payment | Fixed rules that no agent can override, and one payment per invoice | 11 rejected, including a blocked vendor and 2 duplicates |
| Frustrated stakeholders | Records who decided what, and why | A full history for every invoice |

The model cost about $0.48 for all 20. These are results on sample data. They show what the prototype can do, not savings
for Acme, which would need a trial on real invoices.

## How it works

```mermaid
flowchart LR
    F[Invoice file] --> I["1 Ingestion<br/>Extractor agent"]
    I -->|re-reads if a check fails| I
    I --> V["2 Validation<br/>Rules + Investigator agent"]
    T[("Stock, vendors,<br/>past invoices")] -->|tools| V
    V --> A["3 Approval<br/>VP agent"]
    A <-->|objections, up to 2 revisions| C[Critic agent]
    A -->|approve| P["4 Payment<br/>No agent"]
    A -->|reject| R[Rejected, with reasons]
    A -->|unsure| H[A person decides]
    H -->|approve| P
    H -->|reject| R
```

**Agents advise, code decides.** The agents read, investigate, argue and explain. JSON, CSV and XML files
are read by code, since they need no interpretation. Fixed rules set the most lenient
decision they may make, so a persuasive invoice or a wrong answer cannot cause a forbidden payment. The
[design](docs/design.md) covers the reasons, trade-offs and assumptions.

## An example with Claude

INV-1012 is for $9,975, just under the $10,000 limit for extra scrutiny. It comes from "QuickShip Distributers (formerly
FastShip Ltd.)". This is what happened in a real run with `claude-sonnet-5-6`:

1. **The rules** found that QuickShip is not on Acme's vendor list, that the total is close to the limit, and that two
   scanning errors had been repaired, such as `$3,500.O0` with a letter O.
2. **The Investigator** used its tools `lookup_vendor` and `get_vendor_history`. It reported that FastShip is "an active
   vendor on Acme's list with no earlier invoices on record, so the rename should be confirmed".
3. **The VP agent** sent it to a person, and the Critic had no objections:

> A person should hold payment: QuickShip Distributers is not on the vendor list (UNKNOWN_VENDOR) and says it was formerly
> FastShip Ltd. (CHANGED_IDENTITY), so confirm the rename with FastShip using contact details already on file, not those on
> this invoice.

On a revised invoice whose original was already paid, it advised: "pay only the 4,050.00 USD difference". Without an API
key, the system runs in offline mode, which uses fixed rules and shows none of this reasoning.

### Self-correction

| Loop | What happens | Seen with Claude on the samples? |
|---|---|---|
| Extractor | Code checks that every value is in the document and that the total adds up. If not, the agent reads it again | Yes. INV-1013 (PDF) did not add up. The agent read it again, got the same values, and the invoice was rejected as $50 wrong instead of being "fixed" |
| VP agent and Critic | The Critic's objections go back to the VP agent, at most twice. If they still disagree, a person decides | Not needed: the Critic accepted every first draft we checked |

Tests with prepared model replies cover both loops, including a corrected reading, a revised decision and a lasting
disagreement. They are free to run after the setup below:

```bash
pytest -v -k "corrects_itself or revise_a_decision or lasting_disagreement"
```

## Setup

Requires Python 3.11 or later.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python scripts/init_db.py
```

The last command creates `inventory.db`: the brief's inventory table, plus vendors, agreed prices and exchange rates. Run
it again after an update. It adds what is missing and keeps your changes.

## Web page

```bash
python -m streamlit run app.py
```

Run it from the project folder. It opens in your browser and has three pages:

- **Process:** upload invoices or pick the samples, and see what each stage found.
- **Review:** approve or reject the invoices that wait for a person. The amount is confirmed before it is paid.
- **Results:** amounts paid and rejected, and the full history of every invoice.

![The Results page](docs/images/results.jpg)

Only this computer can open the page, because it has no user accounts. To use another ledger:
`python -m streamlit run app.py -- --ledger_db=demo.db`

## Command line

```bash
python main.py --invoice_path=data/invoices/invoice_1001.txt   # one file
python main.py --invoice_path=data/invoices                    # a folder, with a summary

# Add --details to see every stage for a folder.
```

Running the same invoice again is rejected as a duplicate. To start over, use a new ledger with `--ledger_db=demo.db`. JSON logs are written to
`logs/pipeline.jsonl`. The exit code is 0 for any business result, 1 for a failure and 2 for a setup problem.

### Invoices that wait for a person

```bash
python main.py --reviews                                                      # list them, with the reasons
python main.py --approve 9bc15ebb --reviewer "Dana" --reason "Confirmed"      # pay it
python main.py --reject 9bc15ebb --reviewer "Dana" --reason "Not our order"   # close it
```

Your name and reason are recorded. Every waiting invoice can be approved or rejected, and the list shows what approving
would pay:

- **A revised invoice** pays only the difference if another version was already paid.
- **Euros and pounds** are paid in USD, at the rate stored in `inventory.db`. The rates there are examples. Set real ones
  before real use. Other currencies are rejected.

An invoice that breaks a blocking rule, such as an unknown item, is rejected at once and never waits. Two cases must be
sorted out before approving: an unresolved payment for the same invoice number, and an invoice saved by an early version
of this program without its details.

If the program stops during a payment, the invoice appears in the same list as a payment to check with the bank. Record
the answer with `--confirm_paid` or `--confirm_not_paid`. The system never pays again by itself.

## Modes

| Mode | Agents | Needs |
|---|---|---|
| Offline (default) | Fixed rules, no language model | Nothing |
| Claude | Extractor, investigator, VP approver and critic | A Claude API account with credits, and internet access |

To use Claude, copy `.env.example` to `.env`, then either sign in and set `LLM_PROVIDER=claude`, or set
`ANTHROPIC_API_KEY`:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

Invoice text is then sent to Anthropic. Each run prints its estimated cost and stops before passing `MAX_SPEND_USD`
($1.00 by default). Both modes obey the same approval limits, so a wrong or manipulated answer cannot pay a forbidden
invoice.

The brief prefers Grok but accepts other models without a Grok key, and says to assume no internet. We use Claude, as the
one part that needs a connection. The [design](docs/design.md#language-model-and-no-internet) explains why.

## Development

Run the checks:

```bash
ruff check . && ruff format --check . && mypy && pytest
```

The checks never call Claude. In offline mode, every sample must give its
[expected result](data/expected_outcomes.json). With Claude, all 20 reached an accepted result on 31 December 2026, but a
model's answers can vary between runs.

To test the real agents on every sample, which costs money (`MAX_SPEND_USD` covers all the tests together):

```bash
pytest -m live
```

## Contents

- `docs/design.md`: requirements, stage contracts, architecture and build order
- `data/invoices/`: sample invoices, unchanged from the brief
- `data/expected_outcomes.json`: the result each sample should produce
