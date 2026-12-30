# Acme invoice processing

A multi-agent prototype that reads an invoice, validates it against inventory, decides whether to approve it, and
makes a mock payment. Built for the [Galatiq case](https://github.com/galatiq-ai/galatiq-case-invoices).

**Status:** design stage. The pipeline is not implemented yet. Start with the [design](docs/design.md).

## Development

Requires Python 3.11 or later.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Run the checks:

```bash
ruff check . && ruff format --check . && mypy && pytest
```

## Contents

- `docs/design.md`: requirements, stage contracts, architecture and build order
- `data/invoices/`: sample invoices, unchanged from the brief
- `data/expected_outcomes.json`: the result each sample should produce
