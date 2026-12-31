"""The mock payment API from the brief.

The brief's version prints a message. Here the command line shows it instead, so that it
appears under the right invoice.
"""

from decimal import Decimal


def mock_payment(vendor: str, amount: Decimal) -> dict[str, str]:
    return {"status": "success"}


class MockBank:
    def pay(self, vendor: str, amount: Decimal) -> bool:
        return mock_payment(vendor, amount)["status"] == "success"
