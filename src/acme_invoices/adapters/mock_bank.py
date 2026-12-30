"""The mock payment API supplied with the brief."""

from decimal import Decimal


def mock_payment(vendor: str, amount: Decimal) -> dict[str, str]:
    print(f"Paid {amount} to {vendor}")
    return {"status": "success"}


class MockBank:
    def pay(self, vendor: str, amount: Decimal) -> bool:
        return mock_payment(vendor, amount)["status"] == "success"
