# Acme invoice processing

A multi-agent prototype that reads an invoice, validates it against inventory, decides whether to approve it, and
makes a mock payment. Built for the [Galatiq case](https://github.com/galatiq-ai/galatiq-case-invoices).

**Status:** all six build steps are done. The four stages run end to end, and all 20 sample files (PDF, TXT, JSON, CSV and XML) can be
read. In offline mode, every sample produces its [expected result](data/expected_outcomes.json). With
Claude (`claude-sonnet-5-6`, the default model), all 20 reached an accepted result on 31 December 2026. A model's
answers can vary between runs.
See the [design](docs/design.md) for the full plan.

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

The checks never call Claude. To test the real agents on every sample, which costs money (`MAX_SPEND_USD` covers all the
tests together):

```bash
pytest -m live
```

## Contents

- `docs/design.md`: requirements, stage contracts, architecture and build order
- `data/invoices/`: sample invoices, unchanged from the brief
- `data/expected_outcomes.json`: the result each sample should produce
