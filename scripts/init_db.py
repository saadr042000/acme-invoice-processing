"""Create or upgrade the mock inventory database. Safe to run more than once."""

import argparse
from pathlib import Path

from acme_invoices.adapters.sqlite import create_inventory


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, default=Path("inventory.db"))
    path: Path = parser.parse_args().path
    create_inventory(path)
    print(f"Inventory ready: {path}")


if __name__ == "__main__":
    main()
