# Acme invoice processing

A multi-agent prototype that reads an invoice, validates it against inventory, decides whether to approve it, and
makes a mock payment. Built for the [Galatiq case](https://github.com/galatiq-ai/galatiq-case-invoices).

**Status:** step 2 of 6. All four stages run end to end in offline mode, and all 20 sample files (PDF, TXT, JSON, CSV
and XML) can be read. Offline mode uses fixed rules, not a language model. Checks for unusual prices, terms and
amounts are not built yet, so INV-1012 is currently paid when it should go to a person.
See the [design](docs/design.md) for the full plan.

## Setup

Requires Python 3.11 or later.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python scripts/init_db.py
```

## Run

```bash
python main.py --invoice_path=data/invoices/invoice_1001.txt   # one file
python main.py --invoice_path=data/invoices                    # a folder, with a summary
```

Running the same invoice again is rejected as a duplicate. To start over, delete `ledger.db`. JSON logs are written to
`logs/pipeline.jsonl`. The exit code is 0 for any business result, 1 for a failure and 2 for a setup problem.

## Development

Run the checks:

```bash
ruff check . && ruff format --check . && mypy && pytest
```

## Contents

- `docs/design.md`: requirements, stage contracts, architecture and build order
- `data/invoices/`: sample invoices, unchanged from the brief
- `data/expected_outcomes.json`: the result each sample should produce
